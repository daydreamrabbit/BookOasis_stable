// stacked_table.js - 좁은 화면에서 설정 표의 행을 카드로 쌓을 때(css/settings_operations.css) 필요한 두 가지를 맡는다.
//
// 1. 열 정보. 표를 그리는 코드(scheduler.js, settings/reports.js, settings/metadata_history.js)는 그대로 두고,
//    <table data-stack-table>의 머리글에서 열 이름(data-col)과 지금 보이는 머리글 문구를 읽어
//    본문 칸의 data-col / data-label에 복사한다. 행이 다시 그려지거나 언어가 바뀌어 머리글 문구가 달라지면 다시 맞춘다.
//
//    카드로 쌓으면 CSS display가 바뀌어 일부 브라우저(예전 Safari 등)가 표의 의미를 버린다.
//    넓은 화면의 표와 같은 역할을 명시해 화면 낭독기가 어느 폭에서나 행과 칸으로 읽게 한다.
//
//    data-stack-static 표(대기열)의 행과 칸은 건드리지 않는다. queue.js는 행의 innerHTML을 비교해 다시 그릴지 정하므로,
//    칸에 속성을 더하면 5초마다 행을 새로 그려 취소 버튼의 포커스를 잃는다. 그 표는 CSS가 열 순서로 배치한다.
//
// 2. 태블릿 폭(769~1024px)에서 표로 둘지 카드로 쌓을지. 표로 그렸을 때 감싼 틀 안에 들어가면 <table>에
//    data-table-fits를 붙이고(CSS의 카드 규칙에서 빠진다 = 예전 표 그대로), 옆으로 넘치면 뗀다(카드로 쌓인다).
//    행이 바뀌거나 틀의 폭이 달라지면 다시 잰다. 768px 이하는 항상 카드, 1025px 이상은 항상 표이므로 재지 않는다.

const STACKABLE = 'table[data-stack-table]';
const FITS = 'data-table-fits';
const TABLET = typeof matchMedia === 'function' ? matchMedia('(min-width: 769px) and (max-width: 1024px)') : null;
const watched = new WeakSet();

// 값이 달라질 때만 쓴다. 다른 관찰자를 깨우지 않고, 같은 내용으로 되풀이해 불러도 DOM이 바뀌지 않는다.
function setAttribute(node, name, value) {
  if (value == null) {
    if (node.hasAttribute(name)) node.removeAttribute(name);
  } else if (node.getAttribute(name) !== value) {
    node.setAttribute(name, value);
  }
}

// 머리글 한 줄의 열 이름과 보이는 문구. 열 이름이 없는 표는 라벨만 쓴다.
function readHeaders(table) {
  return Array.from(table.tHead?.rows[0]?.cells || [], cell => ({
    col: cell.dataset.col || null,
    label: cell.textContent.replace(/\s+/g, ' ').trim() || null,
  }));
}

export function describeStackedTable(table) {
  const headers = readHeaders(table);
  setAttribute(table, 'role', 'table');
  if (table.tHead) {
    setAttribute(table.tHead, 'role', 'rowgroup');
    for (const row of table.tHead.rows) {
      setAttribute(row, 'role', 'row');
      for (const cell of row.cells) setAttribute(cell, 'role', 'columnheader');
    }
  }
  for (const body of table.tBodies) {
    setAttribute(body, 'role', 'rowgroup');
    for (const row of body.rows) {
      setAttribute(row, 'role', 'row');
      let column = 0;
      for (const cell of row.cells) {
        setAttribute(cell, 'role', cell.tagName === 'TH' ? 'rowheader' : 'cell');
        // 여러 열에 걸친 칸(안내 문구, 실패 원인)은 어느 한 열의 값이 아니다.
        const header = cell.colSpan === 1 ? headers[column] : null;
        setAttribute(cell, 'data-col', header?.col ?? null);
        setAttribute(cell, 'data-label', header?.label ?? null);
        column += cell.colSpan;
      }
    }
  }
}

// 틀 안에서 내용이 쓸 수 있는 폭(안쪽 여백 제외).
function contentWidth(frame) {
  const style = getComputedStyle(frame);
  return frame.clientWidth - (parseFloat(style.paddingLeft) || 0) - (parseFloat(style.paddingRight) || 0);
}

// 카드로 쌓여 있는 표를 표로 그리면 틀 안에 들어가는가. 화면의 표는 건드리지 않는다(스크롤 위치와 포커스가 그대로다).
// 보이지 않는 사본을 같은 틀 안에 같은 폭으로 표로 그려, 옆으로 넘치는지 본다.
function copyFitsAsTable(table, frame) {
  const box = document.createElement('div');
  box.setAttribute('aria-hidden', 'true');
  box.inert = true;
  box.style.cssText = 'position:absolute;left:0;top:0;height:0;margin:0;padding:0;border:0;overflow:hidden;'
    + `visibility:hidden;pointer-events:none;width:${contentWidth(frame)}px`;
  const copy = table.cloneNode(true);
  copy.setAttribute(FITS, '');
  // 같은 이름의 라디오 단추는 문서 안에서 하나만 선택된다. 사본이 원본의 선택을 가져가지 않게 이름을 뗀다.
  for (const field of copy.querySelectorAll('[name]')) field.removeAttribute('name');
  box.appendChild(copy);
  frame.appendChild(box);
  const fits = box.scrollWidth <= box.clientWidth + 1;
  box.remove();
  return fits;
}

// 태블릿 폭에서만: 표로 그려도 들어가면 data-table-fits를 붙이고, 넘치면 뗀다.
export function fitStackedTable(table) {
  if (!TABLET?.matches) {
    // 휴대폰은 항상 카드, 넓은 화면은 항상 표다. 태블릿에서 붙였던 표시가 휴대폰 폭에 남으면 카드가 되지 않으므로 뗀다.
    setAttribute(table, FITS, null);
    return;
  }
  const frame = table.parentElement;
  // 닫혀 있는 탭의 표는 잴 수 없다. 탭이 열려 틀에 폭이 생기면 아래 ResizeObserver가 다시 부른다.
  if (!frame || frame.clientWidth === 0) return;
  const fits = table.hasAttribute(FITS)
    ? frame.scrollWidth <= frame.clientWidth + 1    // 지금 표로 그려져 있다. 틀에 가로 스크롤이 생겼는지만 본다.
    : copyFitsAsTable(table, frame);
  setAttribute(table, FITS, fits ? '' : null);
}

function fitAll(root = document) {
  for (const table of root.querySelectorAll(STACKABLE)) fitStackedTable(table);
}

// 틀의 폭이 달라지면(창 크기, 화면 회전, 탭 열기, 옆 메뉴 접기) 다시 잰다. 높이만 달라진 것(행 수, 표↔카드 전환)은 넘어간다.
// 표시를 바꾸면 틀의 높이가 달라지므로, 알림을 받은 그 자리에서 바꾸지 않고 다음 프레임에 바꾼다(ResizeObserver 되돌이 방지).
const frameWidths = new WeakMap();
const frames = typeof ResizeObserver === 'function' ? new ResizeObserver(entries => {
  const resized = [];
  for (const {target} of entries) {
    const width = target.clientWidth;
    if (frameWidths.get(target) === width) continue;
    frameWidths.set(target, width);
    resized.push(target);
  }
  if (!resized.length) return;
  requestAnimationFrame(() => {
    for (const frame of resized) {
      for (const table of frame.children) {
        if (table.matches(STACKABLE)) fitStackedTable(table);
      }
    }
  });
}) : null;

// 태블릿 폭으로 들어오거나 나갈 때. 나갈 때는 닫혀 있는 탭의 표에서도 표시를 뗀다.
if (TABLET) {
  const onChange = () => fitAll();
  if (typeof TABLET.addEventListener === 'function') TABLET.addEventListener('change', onChange);
  else if (typeof TABLET.addListener === 'function') TABLET.addListener(onChange);
}

// 속성 변화는 지켜보지 않으므로 여기서 쓰는 role / data-col / data-label / data-table-fits가 관찰자를 다시 부르지 않는다.
export function watchStackedTables(root = document) {
  for (const table of root.querySelectorAll(STACKABLE)) {
    const described = !table.hasAttribute('data-stack-static');
    if (described) describeStackedTable(table);
    fitStackedTable(table);
    if (watched.has(table)) continue;
    watched.add(table);
    new MutationObserver(() => {
      if (described) describeStackedTable(table);
      fitStackedTable(table);
    }).observe(table, {childList: true, subtree: true, characterData: true});
    if (frames && table.parentElement) frames.observe(table.parentElement);
  }
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', () => watchStackedTables(), {once: true});
} else {
  watchStackedTables();
}
