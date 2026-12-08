"""One Redis value and pending membership represent a single reader position."""
import json
import logging
from functools import partial
from uuid import uuid4

from redis.exceptions import RedisError

from repositories.progress_write_order import ACTIVITY, BARRIER, newer, number, reserve
from utils.redis_helper import make_key


logger = logging.getLogger('kiwiki')
PENDING = 'sync:progress:pending'
# A warm reader consumes its DB-reserved block without a per-page DB write.
PUBLISH = """
local epoch = tonumber(ARGV[3])
local sequence = tonumber(ARGV[4])
local activity = tonumber(ARGV[5])
local previous = tonumber(ARGV[6])
local completed = tonumber(ARGV[7])
local first = tonumber(ARGV[8])
local ceiling = tonumber(ARGV[9])
local server = redis.pcall('INFO', 'server')
local incarnation = type(server) == 'string' and string.match(server, 'run_id:([0-9a-f]+)')
local value = cjson.decode(ARGV[2])
local cached = redis.call('GET', KEYS[1])
if cached then
    local ok, old = pcall(cjson.decode, cached)
    if ok and old.queue_sequence then
        if old.queue_epoch > epoch then return 0 end
        if old.queue_epoch == epoch and old.queue_sequence >= sequence then
            sequence = old.queue_sequence
            activity = old.queue_activity
            previous = old.pages_read
            completed = old.is_completed
            -- A restored RDB may contain the same lease but an earlier value.
            if incarnation and old.queue_server == incarnation and
                    old.queue_ceiling and sequence < old.queue_ceiling then
                first = sequence + 1
                ceiling = old.queue_ceiling
            end
        end
    end
end
if first == 0 then return -1 end
if first <= sequence then return -1 end
value.queue_epoch = epoch
value.queue_sequence = first
value.queue_ceiling = ceiling
value.queue_server = incarnation or ''
value.queue_activity = activity + math.max(0, value.pages_read - previous)
value.is_completed = math.max(completed, value.is_completed)
redis.call('SET', KEYS[1], cjson.encode(value))
redis.call('SADD', KEYS[2], ARGV[1])
redis.call('SET', KEYS[3], ARGV[10], 'EX', 3600)
return 1
"""
ACK = """
if redis.call('GET', KEYS[1]) == ARGV[2] then
    redis.call('EXPIRE', KEYS[1], 900)
    return redis.call('SREM', KEYS[2], ARGV[1])
end
return 0
"""
# A member whose value is gone can never flush. PUBLISH sets the value before it adds
# the member, so a member without a value at this moment holds nothing to keep.
FORGET = """
if redis.call('EXISTS', KEYS[1]) == 0 then
    return redis.call('SREM', KEYS[2], ARGV[1])
end
return 0
"""


def cache_key(member):
    return make_key('user:progress:' + member)


def _history_key(kind, user):
    return make_key(f'progress:history-version:{kind}:{user}')


def history_version(client, kind, user):
    """A new identity is used when Redis restarts or an idle generation expires."""
    key = _history_key(kind, user)
    if client:
        try:
            server = client.info('server')['run_id']
            token = client.get(key)
            if token is None:
                client.set(key, uuid4().hex, nx=True, ex=3600)
                token = client.get(key)
            if isinstance(token, bytes):
                token = token.decode()
            return f'{server}:{token}' if token else None
        except (RedisError, OSError):
            pass
    return None


def publish(client, member, data, state):
    epoch = number(state.get('reserved_token'), BARRIER)
    kind, user, book = member.split(':')
    keys = (cache_key(member), make_key(PENDING), _history_key(kind, user))
    raw = json.dumps(data)
    stamp = uuid4().hex
    interval = (0, 0)
    while True:
        args = (member, raw, epoch, state.get('applied_version') or 0,
                number(state.get('applied_token'), ACTIVITY), state.get('pages_read') or 0,
                state.get('is_completed') or 0, *interval, stamp)
        if client.eval(PUBLISH, 3, *keys, *args) != -1:
            return
        allocated = reserve(kind, int(user), int(book), epoch)
        if allocated is None:
            return
        interval, state = allocated


def read(client, member):
    if client:
        try:
            raw = client.get(cache_key(member))
            if raw:
                return json.loads(raw)
        except (RedisError, OSError, ValueError, TypeError) as error:
            logger.warning('Could not read pending progress: %s', type(error).__name__)
    return None


def visible(pending, row):
    return pending if isinstance(pending, dict) and newer(pending, row) else {}


def _still_current(client, key, expected):
    stored = client.get(key)
    return stored == expected or stored == expected.encode()


def flush(client, repository, chunk_size):
    if not client:
        return 0
    pending_key = make_key(PENDING)
    members = client.smembers(pending_key)
    groups = {}
    for raw_member in members:
        member = raw_member.decode() if isinstance(raw_member, bytes) else raw_member
        parts = member.split(':')
        if len(parts) == 3 and parts[0] in ('general', 'adult', 'audiobook', 'video') and all(x.isdigit() for x in parts[1:]):
            groups.setdefault(parts[0], []).append(member)
    total = 0
    for kind, group in groups.items():
        group.sort()
        for start in range(0, len(group), chunk_size):
            chunk = group[start:start + chunk_size]
            wire = client.mget([cache_key(member) for member in chunk])
            pairs = []
            items = []
            vanished = []
            unreadable = []
            for member, raw in zip(chunk, wire):
                if not raw:
                    vanished.append(member)
                    continue
                try:
                    text = raw.decode() if isinstance(raw, bytes) else raw
                    value = json.loads(text)
                    _, user, book = member.split(':')
                    if 'queue_sequence' not in value:
                        value['_legacy_raw'] = text
                        value['_legacy_current'] = partial(_still_current, client, cache_key(member), text)
                    items.append({**value, 'user_id': int(user), 'book_id': int(book)})
                    pairs.append((member, text))
                except (TypeError, ValueError):
                    unreadable.append((member, raw))
            if vanished or unreadable:
                # Neither can ever be written. Left in the set, they were read on every flush.
                logger.warning('Dropped %s unreadable reader progress entries', len(vanished) + len(unreadable))
                with client.pipeline(transaction=False) as pipe:
                    for member in vanished:
                        pipe.eval(FORGET, 2, cache_key(member), pending_key, member)
                    for member, raw in unreadable:
                        pipe.eval(ACK, 2, cache_key(member), pending_key, member, raw)
                    pipe.execute()
            if items:
                # An unsuccessful transaction never acknowledges any member. Entries whose
                # book a category delete removed are dropped inside it, and entries whose
                # book moved are written to its new row, so neither blocks the chunk.
                try:
                    total += repository.batch_flush_progress_items(kind, items)
                except Exception:
                    logger.exception('Progress transaction deferred for %s entries', len(items))
                    continue
                with client.pipeline(transaction=False) as pipe:
                    for member, raw in pairs:
                        pipe.eval(ACK, 2, cache_key(member), pending_key, member, raw)
                    pipe.execute()
    return total
