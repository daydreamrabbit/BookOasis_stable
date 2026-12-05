// viewer_focus.js - 뷰어를 열고 닫을 때, 보기 설정이나 옆 패널을 닫을 때 키보드 초점이 갈 곳을 정한다.
// 초점이 숨은 요소나 body에 남으면 키보드·화면 낭독기 사용자가 위치를 잃는다.
import { getFocusableElements } from '../utils/focus_trap.js';

let opener = null;

// 뷰어가 열려 있는 동안 뒤의 화면(목록·상세·사이드바)을 inert로 만들고, Tab·Shift+Tab이 뷰어와 뷰어의 옆 패널
// (목차·독서노트·검색, body에 붙는다) 안에서만 돌게 한다. 예전에는 뷰어 끝에서 Tab을 누르면 가려진 상세 화면으로
// 넘어갔다. utils/focus_trap.js의 activateFocusTrap은 대화상자용이라 쓰지 않는다: 그 레이어는 안에서 누른 키가
// document로 올라가지 않게 막아(뷰어의 쪽 넘김·단축키는 document에서 듣는다) Escape를 가로챈다(패널 → 설정 → 뷰어
// 순서로 닫는 뷰어의 Escape가 바뀐다). 멈출 곳은 같은 기준(getFocusableElements)으로 고른다.
const VIEWER_SCOPE = '#media-viewer-modal, .viewer-side-panel, #epub-toc-container';
const VIEWER_PANELS = '.viewer-side-panel, #epub-toc-container';
// 뷰어가 열려 있어도 inert로 만들지 않는 것: 뷰어의 옆 패널·입력 창, 알림(낭독기가 읽어야 한다).
const KEEP_INTERACTIVE = `${VIEWER_PANELS}, #epub-toc-btn, #plugin-prompt-modal, #toast-container, [aria-live], [role="status"], [role="alert"]`;
const NEVER_INERT_TAGS = new Set(['SCRIPT', 'STYLE', 'LINK', 'TEMPLATE', 'NOSCRIPT']);
const containment = { modal: null, inerted: new Set(), observer: null, keyBound: false };

function zIndexOf(element) {
  return Number.parseInt(getComputedStyle(element).zIndex, 10) || 0;
}

// 지금 숨어 있는 요소(뷰어에서 여는 대화상자·패널)와 뷰어 위에 그려지는 요소(메뉴·알림)는 그대로 둔다.
// 이미 inert였던 요소도 건드리지 않는다(대화상자 관리자 focus_trap.js가 붙인 것).
function staysInteractive(element, modal) {
  return element.hasAttribute('inert') || NEVER_INERT_TAGS.has(element.tagName) || element.matches(KEEP_INTERACTIVE)
    || !element.getClientRects().length || zIndexOf(element) > zIndexOf(modal);
}

function releaseViewerContainment() {
  containment.inerted.forEach(element => element.removeAttribute('inert'));
  containment.inerted.clear();
  containment.modal = null;
}

function viewerTabStops(modal) {
  const roots = [modal, ...document.querySelectorAll(VIEWER_PANELS)];
  return roots.flatMap(root => getFocusableElements(root))
    .sort((a, b) => (a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING ? -1 : 1));
}

// 뷰어 끝에서 Tab, 처음에서 Shift+Tab을 누르면 반대쪽 끝으로 돈다. 그 사이는 브라우저의 기본 이동에 맡긴다.
// 뷰어 위에 뜬 대화상자(.library-modal)가 있으면 뷰어가 inert가 되고, 그 대화상자가 Tab을 맡는다.
function onViewerTab(event) {
  if (event.key !== 'Tab' || event.defaultPrevented || event.altKey || event.ctrlKey || event.metaKey) return;
  const { modal } = containment;
  if (!modal || modal.style.display !== 'flex' || modal.closest('[inert]')) return;
  const active = document.activeElement;
  const lost = !active || active === document.body || active === document.documentElement;
  if (!lost && !active.closest(VIEWER_SCOPE)) return;
  const stops = viewerTabStops(modal);
  if (!stops.length) return;
  const backward = event.shiftKey;
  if (!lost) {
    const direction = backward ? Node.DOCUMENT_POSITION_PRECEDING : Node.DOCUMENT_POSITION_FOLLOWING;
    if (stops.some(stop => stop !== active && (active.compareDocumentPosition(stop) & direction))) return;
  }
  event.preventDefault();
  focusQuietly(backward ? stops[stops.length - 1] : stops[0]);
}

function containViewerFocus(modal) {
  if (containment.modal === modal) return;
  releaseViewerContainment();
  containment.modal = modal;
  let node = modal;
  while (node && node !== document.body && node.parentElement) {
    for (const sibling of node.parentElement.children) {
      if (sibling === node || staysInteractive(sibling, modal)) continue;
      sibling.setAttribute('inert', '');
      containment.inerted.add(sibling);
    }
    node = node.parentElement;
  }
  if (!containment.keyBound) {
    containment.keyBound = true;
    document.addEventListener('keydown', onViewerTab, true);
  }
  // 어떤 경로로 닫히든(닫기 단추, 브라우저 뒤로, 다른 화면으로 이동) 뷰어가 숨으면 뒤 화면을 되돌린다.
  if (!containment.observer) {
    containment.observer = new MutationObserver(() => {
      if (containment.modal && containment.modal.style.display !== 'flex') releaseViewerContainment();
    });
  }
  containment.observer.disconnect();
  containment.observer.observe(modal, { attributes: true, attributeFilter: ['style'] });
}

// 숨긴 도구 모음(투명하게만 숨는다) 안의 버튼도 보이지 않는 것으로 본다.
function isShown(element) {
  return Boolean(element && element.isConnected && element.getClientRects().length
    && !element.closest('[hidden], [inert], .viewer-chrome-hidden .ridi-viewer-toolbar'));
}

function focusQuietly(element) {
  if (!element) return false;
  try {
    element.focus({ preventScroll: true });
  } catch (err) {
    element.focus();
  }
  return document.activeElement === element;
}

function focusModal(modal) {
  if (!modal || modal.style.display !== 'flex') return false;
  if (!modal.hasAttribute('tabindex')) modal.setAttribute('tabindex', '-1');
  return focusQuietly(modal);
}

// 초점이 body에 있거나, 뷰어 안의 이제 보이지 않는 요소에 남아 있으면 잃은 것으로 본다.
export function isViewerFocusLost(modal = document.getElementById('media-viewer-modal')) {
  const active = document.activeElement;
  if (!active || active === document.body || active === document.documentElement) return true;
  return Boolean(modal && modal.contains(active) && !isShown(active));
}

// 뷰어를 열면 뒤의 화면에 남은 초점을 뷰어로 옮기고, 닫을 때 돌아갈 곳을 기억한다.
export function focusViewerOnOpen(modal = document.getElementById('media-viewer-modal')) {
  if (!modal) return;
  const active = document.activeElement;
  // 다음 권으로 넘어갈 때처럼 뷰어 안에서 다시 열면 처음 연 버튼을 그대로 기억한다.
  if (!modal.contains(active)) opener = active && active !== document.body ? describeOpener(active) : null;
  if (!(modal.contains(active) && isShown(active))) focusModal(modal);
  if (modal.style.display === 'flex') containViewerFocus(modal);
}

// 상세 화면은 뷰어를 닫은 뒤 다시 그려질 수 있다. 같은 버튼을 다시 찾을 수 있게
// 요소와 함께 id, 태그·첫 클래스, 접근 이름(aria-label)을 기억한다.
function describeOpener(element) {
  const firstClass = typeof element.className === 'string' ? element.className.trim().split(/\s+/)[0] : '';
  return {
    element,
    id: element.id || '',
    selector: element.tagName.toLowerCase() + (firstClass ? `.${CSS.escape(firstClass)}` : ''),
    label: element.getAttribute('aria-label') || '',
    text: element.textContent.trim(),
  };
}

function findOpener(info) {
  if (!info) return null;
  if (isShown(info.element)) return info.element;
  if (info.id) {
    const byId = document.getElementById(info.id);
    if (isShown(byId)) return byId;
  }
  if (!info.label && !info.text) return null;
  return [...document.querySelectorAll(info.selector)].find((candidate) => isShown(candidate)
    && (info.label ? candidate.getAttribute('aria-label') === info.label : candidate.textContent.trim() === info.text)) || null;
}

// 화면 복원(상세 다시 그리기)이 끝날 때까지 잠시 기다렸다가, 초점이 빈 곳에 남아 있을 때만
// 뷰어를 연 버튼으로 돌려보낸다. 다른 코드가 이미 초점을 옮겼으면 건드리지 않는다.
export function restoreFocusAfterViewerClose(modal = document.getElementById('media-viewer-modal')) {
  // 뒤 화면의 inert를 먼저 풀어야 뷰어를 연 버튼이 초점을 받을 수 있다.
  if (!modal || modal.style.display !== 'flex') releaseViewerContainment();
  const info = opener;
  opener = null;
  if (!info) return;
  // 상세 화면이 한 번 더 그려지면 돌려준 초점도 사라진다. 2초 동안 지켜보며 다시 찾는다.
  let tries = 0;
  let restored = null;
  const restore = () => {
    if (modal && modal.style.display === 'flex') return;
    const active = document.activeElement;
    if (!isViewerFocusLost(modal) && active !== restored) return;
    if (isViewerFocusLost(modal)) {
      const target = findOpener(info);
      if (target && focusQuietly(target)) restored = target;
    }
    tries += 1;
    if (tries < 20) setTimeout(restore, 100);
  };
  requestAnimationFrame(() => requestAnimationFrame(restore));
}

// 뷰어 안의 컨트롤(보기 설정 버튼, 옆 패널을 연 버튼)로 초점을 돌린다.
// 그 버튼이 숨어 있으면 더보기 버튼, 그것도 없으면 뷰어 자체로 보낸다.
export function focusViewerControl(element, modal = document.getElementById('media-viewer-modal')) {
  if (isShown(element) && focusQuietly(element)) return;
  const more = document.getElementById('btn-viewer-more');
  if (isShown(more) && focusQuietly(more)) return;
  focusModal(modal);
}

// 보기 설정을 열 때 초점을 설정 영역으로 옮겨 Tab이 바로 설정 항목으로 가게 한다.
export function focusViewerPanel(panel) {
  if (!isShown(panel)) return;
  if (!panel.hasAttribute('tabindex')) panel.setAttribute('tabindex', '-1');
  focusQuietly(panel);
}

// 좁은 화면에서는 목차·독서노트·검색을 '더보기' 메뉴에서 연다. 메뉴가 닫히면서 누른 항목이 숨어 초점이 BODY로
// 떨어졌다(320·390px). 옆 패널이 열렸는데 초점을 잃었으면 그 패널로 옮긴다. 넓은 화면처럼 도구 모음 단추에
// 초점이 남아 있으면 건드리지 않는다(Escape로 패널을 닫으면 그 단추로 돌아간다). 패널은 비동기로 그려질 수 있어
// 잠시 다시 본다.
function openSidePanel() {
  const panel = document.querySelector('.viewer-side-panel');
  if (isShown(panel)) return panel;
  const toc = document.getElementById('epub-toc-container');
  const visible = toc?.checkVisibility ? toc.checkVisibility({ visibilityProperty: true, opacityProperty: true }) : isShown(toc);
  return visible && isShown(toc) ? toc : null;
}

document.addEventListener('viewer-side-panel-state-changed', (event) => {
  if (!event.detail?.panel) return;
  let tries = 0;
  const settle = () => {
    const modal = document.getElementById('media-viewer-modal');
    if (!modal || modal.style.display !== 'flex' || !isViewerFocusLost(modal)) return;
    const panel = openSidePanel();
    if (panel) {
      focusViewerPanel(panel);
      return;
    }
    tries += 1;
    if (tries < 10) setTimeout(settle, 60);
  };
  requestAnimationFrame(settle);
});
