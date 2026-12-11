// metadata_settings_model.js - 통합 메타데이터 설정 값의 순수 변환 규칙 (DOM·fetch 없음)
//
// 서버 계약(GET/PATCH /api/settings/metadata?type=...)의 settings 30필드를 화면 상태로 읽고,
// 바뀐 값만 서버가 돌려준 표현 그대로 다시 쓰기 위한 함수만 둔다. 화면 코드는
// metadata_settings.js, 요청은 metadata_settings_api.js가 담당한다.

export const SETTINGS_TYPES = Object.freeze(['general', 'adult', 'audiobook', 'video']);

export const SOURCE_KEYS = Object.freeze([
  'series_db', 'ridi', 'naver', 'naver_webtoon', 'kyobo', 'yes24',
  'kakaopage', 'kakao_webtoon', 'munpia', 'novelpia',
]);

// 같은 서비스의 제공처는 한 묶음으로만 순서를 옮긴다. 묶음 안의 순서는 고정이다.
export const SOURCE_GROUPS = Object.freeze([
  Object.freeze({ id: 'naver', sources: Object.freeze(['naver', 'naver_webtoon']) }),
  Object.freeze({ id: 'kakao', sources: Object.freeze(['kakaopage', 'kakao_webtoon']) }),
]);

export const METADATA_FIELD_KEYS = Object.freeze([
  'summary', 'publication_status', 'books_lv', 'publication_start_date', 'publication_end_date',
  'title', 'localized_series', 'author', 'cover_artist', 'translator', 'publisher',
  'genre', 'tags', 'release_date', 'isbn', 'link',
]);

export const KIND_SETTING_KEYS = Object.freeze([
  'metadata_cover_kinds', 'metadata_overwrite_kinds', 'metadata_cover_overwrite_kinds',
]);

// 설정 묶음 30필드와 화면에서 다루는 방식.
export const SETTING_KINDS = Object.freeze({
  support_summary_html: 'bool',
  relation_graph_enabled: 'bool',
  relation_graph_mobile_enabled: 'bool',
  recommendation_graph_enabled: 'bool',
  relation_graph_motion_enabled: 'bool',
  series_auto_update_enabled: 'bool',
  metadata_auto_enabled: 'bool',
  metadata_auto_library_scope: 'text',
  metadata_collect_cover: 'bool',
  metadata_manual_overwrite: 'bool',
  metadata_overwrite: 'bool',
  metadata_cover_overwrite: 'bool',
  series_db_path: 'text',
  exclude_tags: 'text',
  exclude_genres: 'text',
  novelpia_author_search_url: 'text',
  metadata_search_remove_keywords: 'text',
  metadata_search_keep_keywords: 'text',
  metadata_deferred_minutes: 'int',
  metadata_sources: 'sources',
  metadata_fields: 'fields',
  metadata_cover_kinds: 'kinds',
  metadata_overwrite_kinds: 'kinds',
  metadata_cover_overwrite_kinds: 'kinds',
  metadata_genre_map: 'map',
  metadata_publisher_map: 'map',
  home_library_sections: 'sections',
  home_adult_library_sections: 'sections',
  metadata_fields_version: 'version',
  metadata_kind_defaults_version: 'version',
  yes24_api_key: 'secret',
});

export const SECRET_KEYS = Object.freeze(['yes24_api_key']);

// 서버가 일반 도서 설정에서만 읽는 항목(Series 데이터, 홈 화면 신규 도서). 다른 보관함에서는
// 따로 저장해도 쓰이지 않으므로 일반 도서 범위에서만 바꾼다.
// 예스24 키와 ComicInfo 소개 이미지 표시는 서버가 보관함별 값을 읽으므로 여기에 넣지 않는다.
export const SHARED_ONLY_KEYS = new Set([
  'series_db_path', 'series_auto_update_enabled',
  'home_library_sections', 'home_adult_library_sections',
]);

export function isScopeEditable(key, type) {
  return safeType(type) === 'general' || !SHARED_ONLY_KEYS.has(key);
}

// 일반 도서가 아닌 범위의 저장 요청에서 공통 전용 항목을 뺀다. 화면 잠금이 풀려도 값이 새지 않게 한다.
export function scopedSettings(settings, type) {
  return Object.fromEntries(Object.entries(settings || {}).filter(([key]) => isScopeEditable(key, type)));
}

const BOOL_DEFAULTS = Object.freeze({
  support_summary_html: true,
  relation_graph_enabled: true,
  relation_graph_mobile_enabled: true,
  recommendation_graph_enabled: true,
  relation_graph_motion_enabled: true,
  series_auto_update_enabled: true,
  metadata_auto_enabled: false,
  metadata_auto_library_scope: '',
  metadata_collect_cover: true,
  metadata_manual_overwrite: false,
  metadata_overwrite: false,
  metadata_cover_overwrite: false,
});

const KIND_PATTERN = /^[a-z][a-z0-9_-]{0,23}$/;

export function safeType(type) {
  return SETTINGS_TYPES.includes(type) ? type : 'general';
}

export function toBool(value, fallback = false) {
  if (value === undefined || value === null) return fallback;
  if (typeof value === 'boolean') return value;
  if (typeof value === 'number') return value !== 0;
  return ['1', 'true', 'yes', 'on'].includes(String(value).trim().toLowerCase());
}

export function toInt(value, fallback = 0) {
  const parsed = Number.parseInt(value, 10);
  return Number.isFinite(parsed) ? parsed : fallback;
}

export function boolSetting(key, settings = {}) {
  // 예전 설정은 메타데이터 덮어쓰기 하나로 표지 덮어쓰기까지 정했다.
  if (key === 'metadata_cover_overwrite' && (settings[key] === undefined || settings[key] === null)) {
    return toBool(settings.metadata_overwrite, false);
  }
  return toBool(settings[key], BOOL_DEFAULTS[key] ?? false);
}

export function parseTokens(value) {
  const items = Array.isArray(value) ? value : String(value ?? '').split(/[,;|\r\n]+/);
  return items.map(item => String(item ?? '').trim()).filter(Boolean);
}

export function normalizeText(value) {
  return String(value ?? '').replace(/\r\n?/g, '\n').trim();
}

// ── 제공처 순서 ─────────────────────────────────────────────

function groupOf(key) {
  return SOURCE_GROUPS.find(group => group.sources.includes(key));
}

export function normalizeSourceOrder(order) {
  let normalized = order.slice();
  for (const group of SOURCE_GROUPS) {
    const members = group.sources.filter(key => normalized.includes(key));
    if (!members.length) continue;
    const index = Math.min(...members.map(key => normalized.indexOf(key)));
    normalized = normalized.filter(key => !group.sources.includes(key));
    normalized.splice(index, 0, ...members);
  }
  return normalized;
}

// 저장값에는 사용 중인 제공처만 순서대로 들어 있다. 나머지는 기본 순서로 뒤에 붙인다.
export function parseSources(value) {
  const unset = value === undefined || value === null;
  const configured = [...new Set(parseTokens(value).map(item => item.toLowerCase())
    .filter(item => SOURCE_KEYS.includes(item)))];
  const order = normalizeSourceOrder([...new Set(configured.concat(SOURCE_KEYS))]);
  return { order, selected: new Set(unset ? SOURCE_KEYS : configured) };
}

export function serializeSources(order, selected) {
  return order.filter(key => selected.has(key)).join(',');
}

export function sourceUnits(order) {
  const seen = new Set();
  const units = [];
  for (const key of order) {
    const group = groupOf(key);
    if (!group) {
      units.push({ id: key, sources: [key] });
    } else if (!seen.has(group.id)) {
      seen.add(group.id);
      units.push({ id: group.id, sources: group.sources.filter(source => order.includes(source)) });
    }
  }
  return units;
}

// movedKey가 속한 묶음을 targetKey가 속한 묶음 자리로 옮긴 새 순서. 옮길 수 없으면 null.
export function moveSource(order, movedKey, targetKey) {
  if (!order.includes(movedKey) || !order.includes(targetKey) || movedKey === targetKey) return null;
  const movedGroup = groupOf(movedKey);
  const targetGroup = groupOf(targetKey);
  if (movedGroup && movedGroup === targetGroup) return null;
  const movedBlock = movedGroup ? movedGroup.sources.filter(key => order.includes(key)) : [movedKey];
  const targetBlock = targetGroup ? targetGroup.sources.filter(key => order.includes(key)) : [targetKey];
  const movedAt = Math.min(...movedBlock.map(key => order.indexOf(key)));
  const targetAt = Math.min(...targetBlock.map(key => order.indexOf(key)));
  const remaining = order.filter(key => !movedBlock.includes(key));
  const targetStart = Math.min(...targetBlock.map(key => remaining.indexOf(key)));
  remaining.splice(targetStart + (movedAt < targetAt ? targetBlock.length : 0), 0, ...movedBlock);
  return normalizeSourceOrder(remaining);
}

// 키보드용: key가 속한 묶음을 한 칸 위(-1)/아래(+1)로 옮긴다.
export function shiftSourceUnit(order, key, delta) {
  const units = sourceUnits(order);
  const index = units.findIndex(unit => unit.sources.includes(key));
  const target = units[index + delta];
  if (index < 0 || !target) return null;
  return moveSource(order, units[index].sources[0], target.sources[0]);
}

// ── 가져올 필드 ─────────────────────────────────────────────

// 서버가 다른 설정에서 계산해 붙이는 값. cover는 "표지 가져오기"가 켜져 있으면 서버가 더하므로
// 저장값에 남기면 표지 수집을 꺼도 계속 가져오게 된다.
const DERIVED_FIELDS = Object.freeze(['cover']);

// 번역가 선택란이 생기기 전(version < 1) 설정은 번역가를 가져오는 것으로 취급한다.
// 선택란이 없는 나머지 값은 extra로 보존해 저장할 때 그대로 돌려준다.
export function parseFields(value, version) {
  const tokens = parseTokens(value);
  // 서버와 같은 규칙: 아는 값이 하나도 없으면 "전부"로 본다.
  const known = tokens.some(token => METADATA_FIELD_KEYS.includes(token) || DERIVED_FIELDS.includes(token));
  const selected = new Set(known ? tokens.filter(token => METADATA_FIELD_KEYS.includes(token)) : METADATA_FIELD_KEYS);
  if (toInt(version, 0) < 1) selected.add('translator');
  const extra = [...new Set(tokens.filter(token => !METADATA_FIELD_KEYS.includes(token)
    && !DERIVED_FIELDS.includes(token)))];
  return { selected, extra };
}

export function canonFields(selected) {
  return METADATA_FIELD_KEYS.filter(key => selected.has(key)).join(',');
}

export function serializeFields(selected, extra = []) {
  return METADATA_FIELD_KEYS.filter(key => selected.has(key)).concat(extra).join(',');
}

// ── 자료 유형 ───────────────────────────────────────────────

// 키가 없으면(null) "모든 유형"이고, 빈 값은 "선택 없음"이다.
export function parseKinds(value) {
  if (value === undefined || value === null) return null;
  return [...new Set(parseTokens(value).map(item => item.toLowerCase()).filter(item => KIND_PATTERN.test(item)))];
}

export function kindsFromLibraries(data) {
  const byCode = new Map();
  const add = (code, name) => {
    const safe = String(code || '').trim().toLowerCase();
    if (KIND_PATTERN.test(safe) && !byCode.has(safe)) byCode.set(safe, { code: safe, name: String(name || safe).trim() || safe });
  };
  (Array.isArray(data?.kinds) ? data.kinds : []).forEach(kind => add(kind?.code, kind?.name));
  const hasUnspecified = Array.isArray(data?.libraries)
    && data.libraries.some(library => String(library?.content_kind || '').trim().toLowerCase() === 'unspecified');
  if (hasUnspecified) add('unspecified', '');
  return [...byCode.values()];
}

// 화면에 체크돼 보이는 유형. 웹소설 유형이 생기기 전(version < 1) 설정에서 소설을 골랐다면
// 서버가 웹소설도 포함해 동작하므로 화면에도 그렇게 보여 준다.
export function displayedKinds(value, available, version) {
  const configured = parseKinds(value);
  if (configured === null) return new Set(available);
  const shown = new Set(configured.filter(code => available.includes(code)));
  if (toInt(version, 0) < 1 && configured.includes('novel') && available.includes('webnovel')) shown.add('webnovel');
  return shown;
}

export function canonKinds(checked, available) {
  return available.filter(code => checked.has(code)).join(',');
}

// 이 보관함에 없는 유형 코드는 화면에 없으므로 저장값에서 지우지 않고 보존한다.
export function serializeKinds(checked, available, previous) {
  const hidden = (parseKinds(previous) || []).filter(code => !available.includes(code));
  return available.filter(code => checked.has(code)).concat(hidden).join(',');
}

// ── 값 변환 규칙 ────────────────────────────────────────────

export function parseConversionMap(value) {
  let rows;
  if (Array.isArray(value)) {
    rows = value.map(item => (Array.isArray(item) ? { from: item[0], to: item[1] } : { from: item?.from, to: item?.to }));
  } else if (value && typeof value === 'object') {
    rows = Object.entries(value).map(([from, to]) => ({ from, to }));
  } else {
    rows = String(value ?? '').split(/[\r\n;]+/).map(item => item.trim()).filter(Boolean).map(item => {
      const match = item.match(/^(.+?)\s*(?:=>|->|=)\s*(.+)$/);
      return match ? { from: match[1], to: match[2] } : null;
    });
  }
  return rows.filter(Boolean)
    .map(row => ({ from: String(row.from ?? '').trim(), to: String(row.to ?? '').trim() }))
    .filter(row => row.from && row.to);
}

export function serializeConversionMap(rows) {
  return parseConversionMap(rows).map(row => `${row.from} => ${row.to}`).join('\n');
}

// ── 홈 화면 신규 도서 ───────────────────────────────────────

export function parseSections(value) {
  let raw = value;
  if (typeof raw === 'string') {
    try { raw = JSON.parse(raw || '[]'); } catch (_) { raw = []; }
  }
  if (!Array.isArray(raw)) raw = [];
  const seen = new Set();
  return raw.map(section => ({
    library_id: String(section?.library_id ?? '').trim(),
    limit: Math.min(20, Math.max(1, toInt(section?.limit, 0) || 5)),
  })).filter(section => {
    if (!section.library_id || seen.has(section.library_id)) return false;
    seen.add(section.library_id);
    return true;
  });
}

export function serializeSections(sections) {
  return sections.map(section => ({ library_id: Number(section.library_id), limit: section.limit }));
}

export function canonSections(sections) {
  return JSON.stringify(serializeSections(sections));
}

// 지워진 라이브러리를 가리키는 탭은 화면에 보일 수 없으므로 비교·표시에서 뺀다.
export function knownSections(sections, libraries) {
  if (!Array.isArray(libraries)) return sections;
  const ids = new Set(libraries.map(library => String(library?.id)));
  return sections.filter(section => ids.has(section.library_id));
}

// 자료 유형 기본값 버전을 올릴 때 함께 저장해야 하는 다른 유형 목록.
// 버전이 1 미만이면 서버는 '소설'을 고른 목록에 '웹소설'을 덧붙여 동작한다. 버전을 올리면
// 그 보정이 사라지므로, 지금 보이는(보정된) 목록을 그대로 명시해 동작이 바뀌지 않게 한다.
export function kindMigrationValues(settings, available, skipKeys = []) {
  const values = {};
  for (const key of KIND_SETTING_KEYS) {
    if (skipKeys.includes(key)) continue;
    const configured = parseKinds(settings?.[key]);
    if (configured === null || !configured.includes('novel')) continue;
    values[key] = serializeKinds(displayedKinds(settings[key], available, 0), available, settings[key]);
  }
  return values;
}

// ── 서버 표현 ───────────────────────────────────────────────

// 서버가 돌려준 값(sample)과 같은 표현으로 보낸다. 서버 정규화 방식이 바뀌어도
// 화면이 다른 형식을 지어내지 않게 하기 위함이다.
export function encodeLike(kind, sample, value) {
  switch (kind) {
    case 'bool':
      if (typeof sample === 'string') {
        return ['true', 'false'].includes(sample.trim().toLowerCase()) ? String(!!value) : (value ? '1' : '0');
      }
      if (typeof sample === 'number') return value ? 1 : 0;
      return !!value;
    case 'int':
      return typeof sample === 'string' ? String(value) : Number(value);
    case 'version':
      // 버전 표시는 서버가 문자열로 보관한다. 숫자로 받았을 때만 숫자로 돌려준다.
      return typeof sample === 'number' ? Number(value) : String(value);
    case 'sources':
    case 'fields':
    case 'kinds':
      return Array.isArray(sample) ? parseTokens(value) : String(value);
    case 'map': {
      const rows = parseConversionMap(value);
      if (Array.isArray(sample)) return rows;
      if (sample && typeof sample === 'object') return Object.fromEntries(rows.map(row => [row.from, row.to]));
      return serializeConversionMap(rows);
    }
    case 'sections':
      return typeof sample === 'string' ? JSON.stringify(serializeSections(value)) : serializeSections(value);
    default:
      return String(value ?? '');
  }
}

export function overrideKeys(overrides) {
  if (Array.isArray(overrides)) return new Set(overrides.map(String));
  if (overrides && typeof overrides === 'object') {
    return new Set(Object.entries(overrides).filter(([, value]) => value !== false).map(([key]) => key));
  }
  return new Set();
}

export function isExtensionRenderer(value) {
  return typeof value === 'string' && value.startsWith('extension:') && value.length > 'extension:'.length;
}

export function normalizeRenderers(raw) {
  const renderers = {};
  for (const type of SETTINGS_TYPES) {
    const value = raw && typeof raw === 'object' ? raw[type] : undefined;
    renderers[type] = typeof value === 'string' ? value : '';
  }
  return renderers;
}

// 비밀 값이 지금 범위에서 어떤 상태인지. 원문은 다루지 않고 저장 여부(configured)와 출처(origin)만 본다.
//  - 일반 도서: configured(저장됨) / missing(없음)
//  - 다른 보관함: own(이 보관함 전용 키) / cleared(이 보관함에서 비워 둠, 검색 건너뜀)
//                 / inherited(일반 도서 키를 따름) / missing(어디에도 없음)
export function secretState(key, { type, secrets = {}, origins = {}, overrides } = {}) {
  const configured = !!secrets[key];
  const scope = safeType(type);
  if (scope === 'general') return configured ? 'configured' : 'missing';
  const origin = origins[key];
  // 출처를 주지 않는 응답이면 보관함 전용 값 목록으로 판단한다.
  const local = origin ? origin === scope : !!overrides?.has?.(key);
  if (local) return configured ? 'own' : 'cleared';
  return configured ? 'inherited' : 'missing';
}

// 응답을 화면 상태로 옮긴다. 비밀 값은 서버가 실수로 넣어 보내더라도 상태에 남기지 않는다.
export function normalizeSettingsResponse(data, requestedType) {
  const settings = { ...(data?.settings && typeof data.settings === 'object' ? data.settings : {}) };
  const secrets = {};
  const origins = {};
  for (const key of SECRET_KEYS) {
    delete settings[key];
    secrets[key] = !!data?.secrets?.[key]?.configured;
    const origin = data?.origins?.[key];
    if (typeof origin === 'string' && (origin === 'default' || SETTINGS_TYPES.includes(origin))) origins[key] = origin;
  }
  // 자료 유형 목록은 문자열로 오고 "모든 유형"(저장값 없음)은 kind_selections.all로만 구분된다.
  for (const key of KIND_SETTING_KEYS) {
    if (data?.kind_selections?.[key]?.all === true) settings[key] = null;
  }
  return {
    type: safeType(data?.type || requestedType),
    enabled: toBool(data?.enabled, true),
    writableSettings: Array.isArray(data?.writable_settings) ? new Set(data.writable_settings) : null,
    renderers: normalizeRenderers(data?.detail_renderers),
    settings,
    overrides: overrideKeys(data?.overrides),
    secrets,
    origins,
  };
}

// "설정 형식을 확인하세요 (exclude_tags)." 같은 서버 오류에서 문제 항목 이름을 찾는다.
export function fieldFromError(message) {
  const match = String(message || '').match(/\(([a-z0-9_]+)\)\.?\s*$/);
  return match && Object.prototype.hasOwnProperty.call(SETTING_KINDS, match[1]) ? match[1] : '';
}

export function buildPatchBody({ settings = {}, inherit = [], enabled, renderers } = {}) {
  const body = {};
  if (Object.keys(settings).length) body.settings = settings;
  if (inherit.length) body.inherit = inherit;
  if (enabled !== undefined) body.enabled = enabled;
  if (renderers && Object.keys(renderers).length) body.detail_renderers = renderers;
  return body;
}

// 초 단위/밀리초 단위 숫자와 날짜 문자열을 모두 받는다. 읽을 수 없으면 null.
export function toDate(value) {
  if (value === undefined || value === null || value === '') return null;
  const numeric = typeof value === 'number' ? value : (/^\d+(\.\d+)?$/.test(String(value).trim()) ? Number(value) : NaN);
  const date = Number.isFinite(numeric)
    ? new Date(numeric < 1e12 ? numeric * 1000 : numeric)
    : new Date(String(value));
  return Number.isNaN(date.getTime()) ? null : date;
}
