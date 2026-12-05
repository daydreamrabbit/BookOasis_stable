"""Short-lived login attempt reservations, shared by web workers when Redis is available."""
from collections import OrderedDict
from functools import lru_cache
from hashlib import sha256
import hmac
import ipaddress
import logging
import math
import os
import secrets
import threading
import time
import unicodedata

import redis


WINDOW = 300
# One source can serve a household or a proxy. Give it a larger allowance than one login.
LIMITS = (30, 5)
MAX_LOCAL_BUCKETS = 4096


@lru_cache(maxsize=16)
def _trusted_networks(raw):
    networks = []
    invalid = False
    for entry in raw.split(','):
        entry = entry.strip()
        if not entry:
            continue
        try:
            # A bare IPv4 or IPv6 address denotes exactly one peer (/32 or /128).
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            invalid = True
    if invalid:
        logging.getLogger('bookoasis').warning('An invalid trusted proxy entry was ignored.')
    return tuple(networks)


def trusted_proxy_peer(peer, trusted):
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return False
    return any(address in network for network in _trusted_networks(str(trusted or '')))


def client_source(peer, forwarded, trusted):
    """Honor the nearest untrusted hop, walking from the actual TCP peer towards the client."""
    try:
        address = ipaddress.ip_address(peer)
    except ValueError:
        return 'unknown'
    if forwarded:
        networks = _trusted_networks(str(trusted or ''))
        for hop in reversed(forwarded.rsplit(',', 16)[-16:]):
            if not any(address in network for network in networks):
                break
            try:
                address = ipaddress.ip_address(hop.strip())
            except ValueError:
                break
    # Normalize equivalent client addresses only after checking proxy trust
    # against its explicitly configured address family.
    address = getattr(address, 'ipv4_mapped', None) or address
    if address.version == 6:
        return str(ipaddress.IPv6Network((int(address), 64), strict=False))
    return str(address)


# The sorted sets contain pending and failed reservations. Unique tokens make late
# completions harmless after expiry. Redis TIME supplies one clock to every worker.
_REDIS_UPDATE = """
local mode, token, window = ARGV[1], ARGV[2], tonumber(ARGV[3])
if mode == 'reserve' then
    local clock = redis.call('TIME')
    local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
    local wait = 0
    for i, key in ipairs(KEYS) do
        redis.call('ZREMRANGEBYSCORE', key, '-inf', now - window)
        if redis.call('ZCARD', key) >= tonumber(ARGV[3 + i]) then
            local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
            wait = math.max(wait, math.ceil(tonumber(oldest[2]) + window - now))
        end
    end
    if wait > 0 then return wait end
    for _, key in ipairs(KEYS) do
        redis.call('ZADD', key, now, token)
        redis.call('EXPIRE', key, window)
    end
else
    local own_pair = redis.call('ZSCORE', KEYS[2], token)
    for _, key in ipairs(KEYS) do
        local score = redis.call('ZSCORE', key, token)
        if score then
            if mode == 'failure' then redis.call('ZADD', key, score, 'f' .. token) end
            redis.call('ZREM', key, token)
        end
    end
    if mode == 'success' and own_pair then
        for _, member in ipairs(redis.call('ZRANGE', KEYS[2], 0, -1)) do
            if string.sub(member, 1, 1) == 'f' then redis.call('ZREM', KEYS[2], member) end
        end
    end
end
return 0
"""


class LoginThrottle:
    def __init__(self, client=None, clock=time.monotonic):
        self.client = client
        self.clock = clock
        self.retry_connection_at = 0
        self.buckets = OrderedDict()
        self.lock = threading.Lock()

    def _remote(self, action, keys, token):
        if self.client is not None and self.clock() >= self.retry_connection_at:
            try:
                return int(self.client.eval(_REDIS_UPDATE, len(keys), *keys, action, token, WINDOW, *LIMITS))
            except (redis.RedisError, OSError):
                self.retry_connection_at = self.clock() + 15
        return None

    def _local_reserve(self, keys, token):
        now = self.clock()
        cutoff = now - WINDOW
        with self.lock:
            # Ordered by latest insertion into each bucket, so idle sources do not accumulate.
            while self.buckets:
                first = next(iter(self.buckets))
                if max(self.buckets[first].values()) > cutoff:
                    break
                del self.buckets[first]
            wait = 0
            for key, limit in zip(keys, LIMITS):
                entries = self.buckets.get(key, {})
                for member in [m for m, stamp in entries.items() if stamp <= cutoff]:
                    del entries[member]
                if len(entries) >= limit:
                    wait = max(wait, math.ceil(min(entries.values()) - cutoff))
                if not entries:
                    self.buckets.pop(key, None)
            if wait:
                return wait
            if len(self.buckets) + sum(key not in self.buckets for key in keys) > MAX_LOCAL_BUCKETS:
                return max(1, math.ceil(max(next(iter(self.buckets.values())).values()) - cutoff))
            for key in keys:
                self.buckets.setdefault(key, {})[token] = now
                self.buckets.move_to_end(key)
        return 0

    def _local_finish(self, keys, token, action):
        with self.lock:
            for key in keys:
                entries = self.buckets.get(key)
                if not entries:
                    continue
                stamp = entries.pop(token, None)
                if stamp is not None and action == 'failure':
                    entries['f' + token] = stamp
                if key == keys[1] and action == 'success' and stamp is not None:
                    for member in [m for m in entries if m.startswith('f')]:
                        del entries[member]
                if not entries:
                    del self.buckets[key]

    def reserve(self, secret, source, username, *, namespace=''):
        if isinstance(secret, str):
            secret = secret.encode()
        account = unicodedata.normalize('NFKC', username).casefold()
        if namespace:
            source = namespace + '\0' + source
        keys = tuple('bookoasis:login:' + hmac.new(secret, value.encode(), sha256).hexdigest()
                     for value in ('source\0' + source, 'account\0' + source + '\0' + account))
        token = 'p' + secrets.token_hex(16)
        wait = self._remote('reserve', keys, token)
        if not wait:
            # Mirror accepted attempts so an outage does not start an empty local window.
            # A healthy Redis is authoritative after a successful login in another worker.
            local_wait = self._local_reserve(keys, token)
            if wait is None:
                wait = local_wait
        return (None, wait) if wait else ((keys, token), 0)

    def finish(self, ticket, action):
        keys, token = ticket
        self._local_finish(keys, token, action)
        self._remote(action, keys, token)


def _configured_client():
    # Login has a short timeout and a separate pool from background media operations.
    url = os.environ.get('REDIS_URL')
    if url:
        try:
            return redis.Redis.from_url(url, socket_connect_timeout=0.3, socket_timeout=0.3,
                                        max_connections=16)
        except (ValueError, redis.RedisError):
            pass
    return None


login_throttle = LoginThrottle(_configured_client())
