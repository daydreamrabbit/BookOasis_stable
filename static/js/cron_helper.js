// cron_helper.js – 스케줄 설정 모달의 Cron 표현식 ↔ 친화적 UI 헬퍼 (scheduler.js에서 분리)
// 요약 문구는 화면 언어(scheduler.cron_summary_*)로 적고, 요일 이름은 브라우저의 Intl로 화면 언어에 맞춰 만든다.

function pad2(value) {
  return String(value).padStart(2, '0');
}

// 번역이 없으면(키를 그대로 돌려주는 경우 포함) 기본 문구를 쓴다.
function cronText(key, fallback, values = {}) {
  const text = window.i18n?.t(key, values, fallback);
  return text && text !== key ? text : fallback;
}

function currentLang() {
  return window.i18n?.currentLang || 'ko';
}

// 0=일요일 … 6=토요일(Cron의 요일 번호). 2023-01-01은 일요일이다.
export function weekdayName(day, lang = currentLang()) {
  const date = new Date(Date.UTC(2023, 0, 1 + Number(day)));
  try {
    return new Intl.DateTimeFormat(lang, { weekday: 'long', timeZone: 'UTC' }).format(date);
  } catch (_) {
    return ['일요일', '월요일', '화요일', '수요일', '목요일', '금요일', '토요일'][Number(day)] || String(day);
  }
}

// 요일 선택 목록의 이름을 화면 언어로 바꾼다. 고른 값은 그대로 둔다.
export function localizeCronHelper() {
  const select = document.getElementById('scan-settings-helper-weekday');
  if (!select) return;
  Array.from(select.options).forEach((option) => {
    const name = weekdayName(option.value);
    if (option.textContent !== name) option.textContent = name;
  });
}

function getHelperElements() {
  return {
    mode: document.getElementById('scan-settings-helper-mode'),
    time: document.getElementById('scan-settings-helper-time'),
    weekdayWrap: document.getElementById('scan-settings-helper-weekday-wrap'),
    weekday: document.getElementById('scan-settings-helper-weekday'),
    monthdayWrap: document.getElementById('scan-settings-helper-monthday-wrap'),
    monthday: document.getElementById('scan-settings-helper-monthday'),
    summary: document.getElementById('scan-settings-helper-summary'),
    cronInput: document.getElementById('scan-settings-cron')
  };
}

function safeTimeToParts(timeVal) {
  const raw = String(timeVal || '03:00');
  const parts = raw.split(':');
  const hour = Math.min(23, Math.max(0, parseInt(parts[0], 10) || 3));
  const minute = Math.min(59, Math.max(0, parseInt(parts[1], 10) || 0));
  return { hour, minute };
}

function buildCronFromHelper(mode, timeVal, weekdayVal, monthdayVal) {
  const { hour, minute } = safeTimeToParts(timeVal);
  const mm = String(minute);
  const hh = String(hour);

  const time = `${pad2(hour)}:${pad2(minute)}`;

  if (mode === 'daily') {
    return { cron: `${mm} ${hh} * * *`, summary: cronText('scheduler.cron_summary_daily', `매일 ${time} 실행`, { time }) };
  }
  if (mode === 'weekdays') {
    return { cron: `${mm} ${hh} * * 1-5`, summary: cronText('scheduler.cron_summary_weekdays', `평일(월~금) ${time} 실행`, { time }) };
  }
  if (mode === 'weekend') {
    return { cron: `${mm} ${hh} * * 0,6`, summary: cronText('scheduler.cron_summary_weekend', `주말(토·일) ${time} 실행`, { time }) };
  }
  if (mode === 'weekly_once') {
    const day = Math.min(6, Math.max(0, parseInt(weekdayVal, 10) || 0));
    return { cron: `${mm} ${hh} * * ${day}`, summary: cronText('scheduler.cron_summary_weekly', `매주 ${weekdayName(day)} ${time} 실행`, { day: weekdayName(day), time }) };
  }
  if (mode === 'monthly') {
    const day = Math.min(31, Math.max(1, parseInt(monthdayVal, 10) || 1));
    return { cron: `${mm} ${hh} ${day} * *`, summary: cronText('scheduler.cron_summary_monthly', `매월 ${day}일 ${time} 실행`, { day, time }) };
  }
  return {
    cron: '',
    summary: cronText('scheduler.cron_summary_custom', '직접 입력 모드입니다. 아래 예약식을 고치세요.')
  };
}

function parseHelperStateFromCron(cronVal) {
  const text = String(cronVal || '').trim();
  if (!text) {
    return { mode: 'custom', hour: 3, minute: 0, weekday: '0', monthday: '1' };
  }

  const fields = text.split(/\s+/);
  if (fields.length !== 5) {
    return { mode: 'custom', hour: 3, minute: 0, weekday: '0', monthday: '1' };
  }

  const [minF, hourF, domF, monthF, dowF] = fields;
  if (!/^\d+$/.test(minF) || !/^\d+$/.test(hourF)) {
    return { mode: 'custom', hour: 3, minute: 0, weekday: '0', monthday: '1' };
  }

  const minute = Math.min(59, Math.max(0, parseInt(minF, 10)));
  const hour = Math.min(23, Math.max(0, parseInt(hourF, 10)));

  if (domF === '*' && monthF === '*' && dowF === '*') {
    return { mode: 'daily', hour, minute, weekday: '0', monthday: '1' };
  }
  if (domF === '*' && monthF === '*' && dowF === '1-5') {
    return { mode: 'weekdays', hour, minute, weekday: '1', monthday: '1' };
  }
  if (domF === '*' && monthF === '*' && (dowF === '0,6' || dowF === '6,0')) {
    return { mode: 'weekend', hour, minute, weekday: '0', monthday: '1' };
  }
  if (domF === '*' && monthF === '*' && /^[0-6]$/.test(dowF)) {
    return { mode: 'weekly_once', hour, minute, weekday: dowF, monthday: '1' };
  }
  if (/^\d+$/.test(domF) && monthF === '*' && dowF === '*') {
    const day = Math.min(31, Math.max(1, parseInt(domF, 10)));
    return { mode: 'monthly', hour, minute, weekday: '0', monthday: String(day) };
  }

  return { mode: 'custom', hour, minute, weekday: '0', monthday: '1' };
}

function refreshCronHelperVisibility(mode) {
  const els = getHelperElements();
  if (!els.mode) return;

  if (els.weekdayWrap) {
    els.weekdayWrap.style.display = mode === 'weekly_once' ? 'block' : 'none';
  }
  if (els.monthdayWrap) {
    els.monthdayWrap.style.display = mode === 'monthly' ? 'block' : 'none';
  }
}

function refreshCronHelperSummary() {
  const els = getHelperElements();
  if (!els.mode || !els.summary) return;

  const mode = els.mode.value || 'custom';
  const result = buildCronFromHelper(
    mode,
    els.time ? els.time.value : '03:00',
    els.weekday ? els.weekday.value : '0',
    els.monthday ? els.monthday.value : '1'
  );

  if (mode === 'custom') {
    const currentCron = els.cronInput ? String(els.cronInput.value || '').trim() : '';
    els.summary.textContent = currentCron
      ? cronText('scheduler.cron_summary_custom_value', `직접 입력한 예약식: ${currentCron}`, { cron: currentCron })
      : result.summary;
    return;
  }

  els.summary.textContent = cronText('scheduler.cron_summary_with_expression', `${result.summary} · 예약식 ${result.cron}`,
    { summary: result.summary, cron: result.cron });
}

export function hydrateCronHelperFromCron(cronVal) {
  const els = getHelperElements();
  if (!els.mode || !els.time || !els.weekday || !els.monthday) return;

  const parsed = parseHelperStateFromCron(cronVal);
  els.mode.value = parsed.mode;
  els.time.value = `${pad2(parsed.hour)}:${pad2(parsed.minute)}`;
  els.weekday.value = parsed.weekday;
  els.monthday.value = parsed.monthday;

  refreshCronHelperVisibility(parsed.mode);
  refreshCronHelperSummary();
}

export function onCronHelperModeChange() {
  const els = getHelperElements();
  const mode = els.mode ? els.mode.value : 'custom';
  refreshCronHelperVisibility(mode);
  refreshCronHelperSummary();
}
window.onCronHelperModeChange = onCronHelperModeChange;

export function updateCronHelperSummary() {
  refreshCronHelperSummary();
}
window.updateCronHelperSummary = updateCronHelperSummary;

export function applyCronHelperToInput() {
  const els = getHelperElements();
  if (!els.mode || !els.cronInput) return;

  const mode = els.mode.value || 'custom';
  if (mode === 'custom') {
    refreshCronHelperSummary();
    return;
  }

  const result = buildCronFromHelper(
    mode,
    els.time ? els.time.value : '03:00',
    els.weekday ? els.weekday.value : '0',
    els.monthday ? els.monthday.value : '1'
  );
  els.cronInput.value = result.cron;
  refreshCronHelperSummary();
}
window.applyCronHelperToInput = applyCronHelperToInput;
