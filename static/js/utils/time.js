// time.js – 서버가 내려주는 타임스탬프 문자열을 다루는 공용 유틸리티.
// "N분 전" 식 상대시간 표시가 여러 파일에 제각각 구현되어 있던 것을 하나로 통합했다.

// 서버는 타임존 정보 없이 "YYYY-MM-DD HH:mm:ss" 형태의 로컬 시각을 내려준다.
// new Date()에 그대로 넘기면 브라우저/엔진에 따라 UTC로 해석되어 KST 기준 9시간 오차가 발생할 수 있어,
// 연-월-일-시-분-초 컴포넌트를 직접 읽어 항상 "로컬 시각"으로 고정 생성한다.
const NAIVE_DATETIME_RE = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2}):(\d{2})(?:\.\d+)?$/;

export function parseServerDateTime(value) {
  const raw = String(value ?? '').trim();
  if (!raw || raw === '-') return null;

  const naiveMatch = raw.match(NAIVE_DATETIME_RE);
  if (naiveMatch) {
    const [, y, mo, d, h, mi, s] = naiveMatch.map(Number);
    const local = new Date(y, mo - 1, d, h, mi, s);
    return Number.isNaN(local.getTime()) ? null : local;
  }

  // Z 또는 +09:00 같은 타임존 오프셋이 명시된 표준 ISO 문자열은 그대로 위임
  const parsed = new Date(raw);
  return Number.isNaN(parsed.getTime()) ? null : parsed;
}

// ── 예약 실행 시각(서버 시간) ───────────────────────────────────────────────
// 서버는 다음 예약을 오프셋이 붙은 ISO 문자열로 준다(예: "2026-12-05T03:00:00+09:00",
// services/scan_activity_service.py). 그 문자열의 날짜·시각 숫자가 곧 서버 시간대의 벽시계 시각이다.
const SCHEDULED_ISO_RE = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::\d{2}(?:\.\d+)?)?(Z|[+-]\d{2}:\d{2})$/;
const SCHEDULE_FORMAT = { month: 'short', day: 'numeric', weekday: 'short', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' };

// 분 단위 오프셋 → "UTC", "UTC+09:00", "UTC-04:00"
export function formatUtcOffset(minutes) {
  const value = Math.round(Number(minutes) || 0);
  if (value === 0) return 'UTC';
  const sign = value > 0 ? '+' : '-';
  const abs = Math.abs(value);
  return `UTC${sign}${String(Math.floor(abs / 60)).padStart(2, '0')}:${String(abs % 60).padStart(2, '0')}`;
}

// 어떤 시간대가 주어진 순간에 UTC보다 몇 분 앞서는지. timeZone을 빼면 이 기기의 시간대다.
// 'longOffset' 표기를 쓰지 않고 벽시계 숫자를 비교하므로 오래된 브라우저에서도 같다. 모르는 시간대면 null.
export function zoneOffsetMinutes(date, timeZone) {
  const instant = date instanceof Date ? date : new Date(date);
  if (Number.isNaN(instant.getTime())) return null;
  if (!timeZone) return -instant.getTimezoneOffset();
  let parts;
  try {
    parts = new Intl.DateTimeFormat('en-US', {
      timeZone, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
    }).formatToParts(instant);
  } catch (_) {
    return null;
  }
  const get = type => Number(parts.find(part => part.type === type)?.value);
  const wall = Date.UTC(get('year'), get('month') - 1, get('day'), get('hour') % 24, get('minute'), get('second'));
  return Math.round((wall - Math.floor(instant.getTime() / 1000) * 1000) / 60000);
}

function scheduleFormatter(lang, timeZone) {
  const options = timeZone ? { ...SCHEDULE_FORMAT, timeZone } : SCHEDULE_FORMAT;
  try {
    return new Intl.DateTimeFormat(lang || undefined, options);
  } catch (_) {
    return new Intl.DateTimeFormat(undefined, options);
  }
}

/**
 * 다음 예약 시각을 서버 시간으로 적는다. 이 기기의 시간대가 그 순간 서버와 다르면 기기 시각도 함께 준다.
 * @param {string} iso - 오프셋이 붙은 ISO 문자열
 * @param {string} lang - 화면 언어(i18n.currentLang)
 * @param {{deviceTimeZone?: string}} [options] - 기기 시간대를 바꿔 볼 때(시험용). 빼면 이 기기의 시간대.
 * @returns {{valid: boolean, iso: string, text: string, offsetMinutes: number|null, offsetLabel: string, deviceText: string}}
 *   valid가 false면 text에 받은 문자열을 그대로 둔다.
 */
export function formatScheduledRun(iso, lang = 'ko', { deviceTimeZone } = {}) {
  const raw = String(iso ?? '').trim();
  const match = raw.match(SCHEDULED_ISO_RE);
  const instant = match ? new Date(raw) : null;
  if (!match || Number.isNaN(instant.getTime())) {
    return { valid: false, iso: raw, text: raw, offsetMinutes: null, offsetLabel: '', deviceText: '' };
  }
  const [, year, month, day, hour, minute, zone] = match;
  const offsetMinutes = zone === 'Z' ? 0
    : (zone[0] === '-' ? -1 : 1) * (Number(zone.slice(1, 3)) * 60 + Number(zone.slice(4, 6)));
  // 서버 벽시계 숫자를 UTC로 고정해서 적으면 기기 시간대와 상관없이 서버가 적은 날짜·시각이 그대로 나온다.
  const serverWall = new Date(Date.UTC(Number(year), Number(month) - 1, Number(day), Number(hour), Number(minute)));
  const text = scheduleFormatter(lang, 'UTC').format(serverWall);
  const deviceOffset = zoneOffsetMinutes(instant, deviceTimeZone);
  const deviceText = deviceOffset === null || deviceOffset === offsetMinutes
    ? '' : scheduleFormatter(lang, deviceTimeZone).format(instant);
  return { valid: true, iso: raw, text, offsetMinutes, offsetLabel: formatUtcOffset(offsetMinutes), deviceText };
}

// "N분 전" / "어제" / "N달 전" 식의 상대시간 문자열. 분 단위로 반올림하고, 하루가 지나면 "어제",
// 30일 이상이면 "N달 전"으로 표시한다 (scan_routes.py의 예전 백엔드 로직과 동일한 등급 체계).
export function formatRelativeTime(value, { fallback = '-' } = {}) {
  const target = value instanceof Date ? value : parseServerDateTime(value);
  if (!target) return fallback;

  const elapsedMinutes = Math.max(0, Math.floor((Date.now() - target.getTime()) / 60000));
  if (elapsedMinutes < 1) {
    return i18n.t('settings.scan_just_now') || '방금 전';
  }
  if (elapsedMinutes < 60) {
    return i18n.t('settings.scan_minutes_ago', { count: elapsedMinutes });
  }
  const elapsedHours = Math.floor(elapsedMinutes / 60);
  if (elapsedHours < 24) {
    return i18n.t('settings.scan_hours_ago', { count: elapsedHours });
  }
  const elapsedDays = Math.floor(elapsedHours / 24);
  if (elapsedDays === 1) {
    return i18n.t('settings.scan_yesterday') || '어제';
  }
  if (elapsedDays < 30) {
    return i18n.t('settings.scan_days_ago', { count: elapsedDays });
  }
  return i18n.t('settings.scan_months_ago', { count: Math.floor(elapsedDays / 30) });
}

// 초 단위 재생시간을 "h:mm:ss" (1시간 이상) 또는 "m:ss" 클록 포맷으로 표시한다.
// emptyLabel을 지정하면 0초 이하일 때 그 문자열을 대신 반환한다 (예: 아직 길이를 분석 못한 미디어의 '분석전').
export function formatClockDuration(totalSeconds, { emptyLabel = null } = {}) {
  const sec = Math.max(0, Math.floor(Number(totalSeconds) || 0));
  if (sec <= 0 && emptyLabel !== null) return emptyLabel;
  const h = Math.floor(sec / 3600);
  const m = Math.floor((sec % 3600) / 60);
  const s = sec % 60;
  if (h > 0) return `${h}:${String(m).padStart(2, '0')}:${String(s).padStart(2, '0')}`;
  return `${m}:${String(s).padStart(2, '0')}`;
}

// 초 단위 재생시간을 "H시간 M분" 서술형으로 표시한다 (영상 강좌 목록 카드 등 클록 포맷이 아닌 곳에서 사용).
export function formatDurationLong(totalSeconds, { emptyLabel = '분석전' } = {}) {
  const sec = Math.max(0, Math.floor(Number(totalSeconds) || 0));
  if (sec <= 0) return emptyLabel;
  const hours = Math.floor(sec / 3600);
  const minutes = Math.floor((sec % 3600) / 60);
  if (hours > 0) return `${hours}시간 ${minutes}분`;
  return `${minutes}분`;
}
