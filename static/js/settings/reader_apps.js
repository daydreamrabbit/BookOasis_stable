// reader_apps.js - 설정 > 내 설정 > "독서 앱 연결" 소절 (templates/components/settings/reader_apps_section.html)
//
// 외부 독서 앱에 등록할 주소(EPUB 리더용 /opds, Mihon 확장용 /app-opds)를 보여 주고 복사/선택을 돕는다.
// - 주소는 브라우저의 현재 origin(스킴+호스트+포트)에 루트 기준 경로를 붙여 만든다. 리버스 프록시
//   뒤에서도 사용자가 실제로 접속한 주소가 그대로 쓰이므로 서버가 호스트를 추측할 필요가 없다.
// - origin에는 userinfo가 없다. 주소에 사용자명/비밀번호를 넣지 않는다(앱이 물을 때 따로 입력).
// - 주소 칸이 여럿이므로 복사 결과는 누른 버튼이 속한 그룹에서, 그 주소의 이름으로 알린다.

const STATUS_CLEAR_MS = 4000;

// 복사에 성공했을 때의 안내: 주소 칸 id → [번역 키, 번역 전(한국어) 문구].
// 어느 주소가 클립보드에 들어갔는지 알 수 있도록 칸마다 문구가 다르다.
const COPIED_MESSAGES = {
  'reader-apps-opds-url': ['settings.reader_apps_copied', 'OPDS 주소를 복사했습니다.'],
  'reader-apps-mihon-url': ['settings.reader_apps_mihon_copied', 'Mihon 서버 주소를 복사했습니다.'],
};
// 실패했을 때는 그 버튼의 주소 칸을 선택해 두고 같은 그룹에서 알리므로 문구는 함께 쓴다.
const COPY_MANUAL_MESSAGE = ['settings.reader_apps_copy_manual', '자동으로 복사하지 못했습니다. 선택된 주소를 직접 복사해 주세요.'];

function translate(key, fallback) {
  const text = window.i18n?.t?.(key, fallback);
  return text && text !== key ? text : fallback;
}

/**
 * 루트 기준 서비스 경로를 현재 origin의 전체 주소로 바꾼다.
 * origin을 알 수 없으면(file:, 불투명 origin 등) 경로를 그대로 돌려준다.
 */
export function buildServiceUrl(path, loc = window.location) {
  const origin = typeof loc?.origin === 'string' ? loc.origin : '';
  if (!/^https?:\/\//i.test(origin)) return path;
  try {
    const url = new URL(path, origin);
    url.username = '';
    url.password = '';
    return url.href;
  } catch (error) {
    return path;
  }
}

// 줄바꿈된 주소가 잘리지 않도록 높이를 내용에 맞춘다. 탭이 숨겨진 동안에는 잴 수 없으므로
// ResizeObserver가 표시/너비 변경 시점에 다시 부른다.
function fitHeight(field) {
  if (!field.getClientRects().length) return;
  const border = field.offsetHeight - field.clientHeight;
  field.style.height = 'auto';
  field.style.height = `${field.scrollHeight + border}px`;
}

function selectAll(field) {
  field.focus({ preventScroll: true });
  field.select();
  // iOS Safari는 select()만으로 선택되지 않을 때가 있다.
  try { field.setSelectionRange(0, field.value.length); } catch (error) { /* 지원하지 않는 입력 형식 */ }
}

async function copyText(field) {
  // 비보안(http) 접속에서는 navigator.clipboard가 없다. 홈 서버에서 흔하므로 execCommand로 대체한다.
  if (navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(field.value);
      return true;
    } catch (error) { /* 권한 거부 등 - 아래 대체 경로 */ }
  }
  selectAll(field);
  try {
    return document.execCommand('copy');
  } catch (error) {
    return false;
  }
}

function initReaderApps(root) {
  if (!root || root.dataset.readerAppsBound === '1') return;
  root.dataset.readerAppsBound = '1';

  // 그룹마다 안내 줄이 하나씩 있다. 클립보드에는 마지막 주소 하나만 남고 선택도 한 칸에만 남으므로,
  // 방금 누른 버튼의 그룹에만 안내를 남기고 다른 그룹의 지난 안내는 지운다.
  const statuses = [...root.querySelectorAll('.reader-apps-status')];
  let statusTimer = 0;
  const announce = (status, text, isError) => {
    clearTimeout(statusTimer);
    statuses.forEach(line => {
      const current = line === status;
      line.textContent = current ? text : '';
      line.classList.toggle('is-error', current && !!isError);
    });
    if (status && !isError) statusTimer = setTimeout(() => { status.textContent = ''; }, STATUS_CLEAR_MS);
  };

  const resize = typeof ResizeObserver === 'function'
    ? new ResizeObserver(entries => entries.forEach(entry => fitHeight(entry.target)))
    : null;

  root.querySelectorAll('[data-reader-apps-path]').forEach(field => {
    field.value = buildServiceUrl(field.dataset.readerAppsPath);
    fitHeight(field);
    resize?.observe(field);
    // Tab으로 들어오면 바로 Ctrl+C 할 수 있게 전체 선택. 클릭은 사용자가 직접 끌어 고른 범위를 지킨다.
    field.addEventListener('focus', () => field.select());
    field.addEventListener('click', () => {
      if (field.selectionStart === field.selectionEnd) selectAll(field);
    });
  });

  root.addEventListener('click', async event => {
    const button = event.target.closest?.('[data-reader-apps-copy]');
    if (!button || !root.contains(button)) return;
    const field = document.getElementById(button.dataset.readerAppsCopy);
    const copied = field && COPIED_MESSAGES[field.id];
    if (!copied) return;
    const status = button.closest('.reader-apps-item')?.querySelector('.reader-apps-status') || null;
    if (await copyText(field)) {
      // 대체 경로는 주소 칸으로 포커스를 옮긴다. 키보드 사용자가 누른 버튼으로 되돌린다.
      if (document.activeElement !== button) button.focus({ preventScroll: true });
      announce(status, translate(...copied), false);
    } else {
      // 복사하지 못했으면 이 버튼의 주소를 선택해 둔 채로 남겨 직접 복사할 수 있게 한다.
      selectAll(field);
      announce(status, translate(...COPY_MANUAL_MESSAGE), true);
    }
  });
}

function boot() {
  initReaderApps(document.getElementById('reader-apps-section'));
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', boot, { once: true });
} else {
  boot();
}
