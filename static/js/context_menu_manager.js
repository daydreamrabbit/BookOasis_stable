function resolveMenuElement(menuOrId) {
  if (!menuOrId) return null;
  if (typeof menuOrId === 'string') {
    return document.getElementById(menuOrId);
  }
  return menuOrId;
}

export function clampToViewport(value, maxValue) {
  if (value < 0) return 0;
  if (value > maxValue) return Math.max(0, maxValue);
  return value;
}

export function ensureFloatingMenu(menuOrId, { zIndex = 20000 } = {}) {
  const menuEl = resolveMenuElement(menuOrId);
  if (!menuEl) return null;

  if (menuEl.parentElement !== document.body) {
    document.body.appendChild(menuEl);
  }

  menuEl.style.position = 'fixed';
  menuEl.style.zIndex = String(zIndex);
  menuEl.style.pointerEvents = 'auto';
  menuEl.style.visibility = 'visible';
  menuEl.style.opacity = '1';
  return menuEl;
}

export function hideFloatingMenu(menuOrId) {
  const menuEl = resolveMenuElement(menuOrId);
  if (!menuEl) return;
  menuEl.style.display = 'none';
}

export function hideAllContextMenus({ except = [] } = {}) {
  const exceptSet = new Set((Array.isArray(except) ? except : [except])
    .map((item) => resolveMenuElement(item))
    .filter(Boolean));

  document.querySelectorAll('.context-menu').forEach((menuEl) => {
    if (exceptSet.has(menuEl)) return;
    menuEl.style.display = 'none';
  });
}

export function isFloatingMenuOpen(menuOrId) {
  const menuEl = resolveMenuElement(menuOrId);
  return !!menuEl && menuEl.style.display !== 'none';
}

export function positionMenuAtPoint(menuOrId, x, y, { zIndex = 20000 } = {}) {
  const menuEl = ensureFloatingMenu(menuOrId, { zIndex });
  if (!menuEl) return null;

  hideAllContextMenus({ except: [menuEl] });

  const opening = menuEl.style.display === 'none';
  menuEl.style.display = 'block';

  const menuHeight = menuEl.offsetHeight || 180;
  const menuWidth = menuEl.offsetWidth || 160;

  let targetX = Number.isFinite(x) ? x : 0;
  let targetY = Number.isFinite(y) ? y : 0;

  if (targetY + menuHeight > window.innerHeight) {
    targetY -= menuHeight;
  }
  if (targetX + menuWidth > window.innerWidth) {
    targetX -= menuWidth;
  }

  targetX = clampToViewport(targetX, window.innerWidth - menuWidth);
  targetY = clampToViewport(targetY, window.innerHeight - menuHeight);

  menuEl.style.left = `${targetX}px`;
  menuEl.style.top = `${targetY}px`;
  prepareKeyboardMenu(menuEl, opening);
  return menuEl;
}

export function positionMenuAtElement(menuOrId, anchorEl, { zIndex = 20000 } = {}) {
  if (!anchorEl || typeof anchorEl.getBoundingClientRect !== 'function') return null;

  const rect = anchorEl.getBoundingClientRect();
  const menuEl = ensureFloatingMenu(menuOrId, { zIndex });
  if (!menuEl) return null;

  hideAllContextMenus({ except: [menuEl] });

  const opening = menuEl.style.display === 'none';
  menuEl.style.display = 'block';

  const menuHeight = menuEl.offsetHeight || 180;
  const menuWidth = menuEl.offsetWidth || 160;

  let targetX = rect.left;
  let targetY = rect.bottom;

  if (rect.bottom + menuHeight > window.innerHeight) {
    targetY = rect.top - menuHeight;
  }
  if (rect.left + menuWidth > window.innerWidth) {
    targetX = rect.right - menuWidth;
  }

  targetX = clampToViewport(targetX, window.innerWidth - menuWidth);
  targetY = clampToViewport(targetY, window.innerHeight - menuHeight);

  menuEl.style.left = `${targetX}px`;
  menuEl.style.top = `${targetY}px`;
  prepareKeyboardMenu(menuEl, opening);
  return menuEl;
}

// 키보드로 연 메뉴는 포인터 위치가 없으므로 기준 요소(카드) 옆에 붙인다. 오른쪽에 자리가 없으면 왼쪽,
// 양쪽 다 없으면(좁은 화면) 아래나 위에 두고, 그래도 안 되면 화면 안으로만 밀어 넣는다.
export function positionMenuBesideElement(menuOrId, anchorEl, { zIndex = 20000, gap = 8 } = {}) {
  if (!anchorEl || typeof anchorEl.getBoundingClientRect !== 'function') return null;

  const rect = anchorEl.getBoundingClientRect();
  const menuEl = ensureFloatingMenu(menuOrId, { zIndex });
  if (!menuEl) return null;

  hideAllContextMenus({ except: [menuEl] });

  const opening = menuEl.style.display === 'none';
  menuEl.style.display = 'block';

  const menuHeight = menuEl.offsetHeight || 180;
  const menuWidth = menuEl.offsetWidth || 160;

  let targetX = rect.right + gap;
  let targetY = rect.top;
  if (targetX + menuWidth > window.innerWidth) targetX = rect.left - gap - menuWidth;
  if (targetX < 0) {
    targetX = rect.left;
    if (rect.bottom + gap + menuHeight <= window.innerHeight) targetY = rect.bottom + gap;
    else if (rect.top - gap - menuHeight >= 0) targetY = rect.top - gap - menuHeight;
  }

  targetX = clampToViewport(targetX, window.innerWidth - menuWidth);
  targetY = clampToViewport(targetY, window.innerHeight - menuHeight);

  menuEl.style.left = `${targetX}px`;
  menuEl.style.top = `${targetY}px`;
  prepareKeyboardMenu(menuEl, opening);
  return menuEl;
}

// 그립 버튼(handleOrId)을 잡고 드래그하면 대상 요소(menuOrId) 전체가 따라 움직이게 한다.
// context_menu_manager가 관리하는 fixed 플로팅 메뉴뿐 아니라, flexbox 등으로 auto-배치된
// 임의의 패널(예: 뷰어 오버레이 컨트롤 패널)에도 그대로 쓸 수 있다 — 첫 드래그 시점에
// 현재 화면 위치를 fixed 좌표로 굳힌 뒤 그 위에서 delta만 더한다.
// setPointerCapture로 포인터를 핸들에 고정해두기 때문에, 드래그 후 손을 뗀 지점이 메뉴 바깥이어도
// 그 시점의 click 이벤트의 target은 여전히 핸들(메뉴 내부)로 잡혀 bindFloatingMenuOutsideClose 등
// 바깥-클릭 감지 로직이 오작동(드래그 직후 메뉴가 즉시 닫힘)하지 않는다.
export function enableMenuDrag(menuOrId, handleOrId) {
  const menuEl = resolveMenuElement(menuOrId);
  const handleEl = resolveMenuElement(handleOrId);
  if (!menuEl || !handleEl) return;
  if (menuEl.dataset.dragBound === '1') return;
  menuEl.dataset.dragBound = '1';

  let dragging = false;
  let pointerId = null;
  let startX = 0;
  let startY = 0;
  let startLeft = 0;
  let startTop = 0;

  const onPointerMove = (event) => {
    if (!dragging || event.pointerId !== pointerId) return;
    const menuWidth = menuEl.offsetWidth;
    const menuHeight = menuEl.offsetHeight;
    const nextLeft = clampToViewport(startLeft + (event.clientX - startX), window.innerWidth - menuWidth);
    const nextTop = clampToViewport(startTop + (event.clientY - startY), window.innerHeight - menuHeight);
    menuEl.style.left = `${nextLeft}px`;
    menuEl.style.top = `${nextTop}px`;
  };

  const endDrag = (event) => {
    if (!dragging) return;
    dragging = false;
    handleEl.classList.remove('is-dragging');
    if (pointerId !== null && handleEl.releasePointerCapture) {
      try { handleEl.releasePointerCapture(pointerId); } catch (e) { /* 이미 해제된 경우 무시 */ }
    }
    pointerId = null;
    document.removeEventListener('pointermove', onPointerMove);
    document.removeEventListener('pointerup', endDrag);
    document.removeEventListener('pointercancel', endDrag);
  };

  handleEl.addEventListener('pointerdown', (event) => {
    if (event.button !== undefined && event.button !== 0) return; // 마우스 좌클릭/터치만
    dragging = true;
    pointerId = event.pointerId;
    startX = event.clientX;
    startY = event.clientY;
    const rect = menuEl.getBoundingClientRect();
    // flexbox 등으로 auto-배치되던 요소(예: 뷰어 오버레이 패널)도 첫 드래그 시점에
    // 화면상 현재 위치를 그대로 굳혀 fixed 좌표로 전환한다 — 안 그러면 left/top을
    // 아무리 바꿔도 static/relative 배치에 눌려 시각적으로 움직이지 않는다.
    const computedPosition = window.getComputedStyle(menuEl).position;
    if (computedPosition !== 'fixed' && computedPosition !== 'absolute') {
      menuEl.style.position = 'fixed';
      menuEl.style.margin = '0';
    }
    startLeft = rect.left;
    startTop = rect.top;
    menuEl.style.left = `${startLeft}px`;
    menuEl.style.top = `${startTop}px`;
    handleEl.classList.add('is-dragging');
    if (handleEl.setPointerCapture) {
      try { handleEl.setPointerCapture(pointerId); } catch (e) { /* 캡처 실패 시 그냥 진행 */ }
    }
    document.addEventListener('pointermove', onPointerMove);
    document.addEventListener('pointerup', endDrag);
    document.addEventListener('pointercancel', endDrag);
    event.preventDefault();
  });
}

export function bindFloatingMenuOutsideClose(menuOrId, {
  eventTypes = ['click'],
  capture = true,
  shouldIgnoreEvent = null,
} = {}) {
  const menuEl = resolveMenuElement(menuOrId);
  if (!menuEl) return;

  const bindKey = `__outsideCloseBound:${eventTypes.join(',')}:${capture ? '1' : '0'}`;
  if (menuEl.dataset[bindKey] === '1') return;
  menuEl.dataset[bindKey] = '1';

  const listener = (event) => {
    const currentMenuEl = resolveMenuElement(menuOrId);
    if (!currentMenuEl || currentMenuEl.style.display === 'none') return;
    if (typeof shouldIgnoreEvent === 'function' && shouldIgnoreEvent(event)) return;
    if (event && event.target && currentMenuEl.contains(event.target)) return;
    currentMenuEl.style.display = 'none';
  };

  eventTypes.forEach((eventType) => {
    document.addEventListener(eventType, listener, capture);
  });
}

// ── 키보드로 쓰는 메뉴 ──────────────────────────────────────────────
// enableMenuKeyboard()로 등록한 메뉴에만 적용한다. 키보드로 열면 첫 항목이 포커스를 받고, 방향키·Home·End로
// 옮기고 Enter·Space로 실행한다. Escape나 Tab으로 닫으면 열었던 곳으로 포커스가 돌아간다.
// 마우스나 터치로 연 메뉴는 전처럼 포커스를 옮기지 않고, Escape와 방향키만 듣는다.
const keyboardMenus = new Map();   // 메뉴 요소 → { close, opener }
let lastInputWasKeyboard = false;
let menuKeyboardBound = false;

function visibleMenuItems(menuEl) {
  return [...menuEl.querySelectorAll('.context-menu-item')].filter(item => item.getClientRects().length > 0);
}

// 템플릿을 고치지 않고 메뉴 역할을 붙인다. 열린 뒤에 들어오는 항목(플러그인 항목 등)도 있어서 위치를 잡을 때마다 다시 본다.
function describeMenu(menuEl) {
  if (!menuEl.hasAttribute('role')) menuEl.setAttribute('role', 'menu');
  const title = menuEl.querySelector('.context-menu-title');
  if (title && !menuEl.hasAttribute('aria-label')) {
    if (!title.id) title.id = `${menuEl.id}-title`;
    menuEl.setAttribute('aria-labelledby', title.id);
  }
  // 머리글의 닫기 버튼은 목록 끝의 "닫기" 항목과 같은 일을 한다. 메뉴 안에는 항목만 남긴다.
  menuEl.querySelectorAll('.context-menu-close-btn').forEach((button) => {
    button.tabIndex = -1;
    button.setAttribute('aria-hidden', 'true');
  });
  menuEl.querySelectorAll('.context-menu-list').forEach(list => list.setAttribute('role', 'none'));
  menuEl.querySelectorAll('.context-menu-list > li:not(.context-menu-item)').forEach((row) => {
    row.setAttribute('role', row.classList.contains('plugin-context-menu-separator') ? 'separator' : 'none');
  });
  menuEl.querySelectorAll('.context-menu-item').forEach((item) => {
    if (!item.hasAttribute('role')) item.setAttribute('role', 'menuitem');
    item.tabIndex = -1;
    item.querySelectorAll('i').forEach(icon => icon.setAttribute('aria-hidden', 'true'));
  });
}

function prepareKeyboardMenu(menuEl, opening) {
  const entry = keyboardMenus.get(menuEl);
  if (!entry) return;
  describeMenu(menuEl);
  if (!opening) return;
  const active = document.activeElement;
  entry.opener = lastInputWasKeyboard && active && active !== document.body ? active : null;
  if (!lastInputWasKeyboard) return;
  const items = visibleMenuItems(menuEl);
  (items.find(item => item.getAttribute('aria-checked') === 'true') || items[0])?.focus();
}

function closeKeyboardMenu(menuEl) {
  const entry = keyboardMenus.get(menuEl);
  const hadFocus = menuEl.contains(document.activeElement);
  if (typeof entry.close === 'function') entry.close();
  else hideFloatingMenu(menuEl);
  if (hadFocus && entry.opener?.isConnected) entry.opener.focus();
  entry.opener = null;
}

function activateMenuItem(menuEl, item) {
  const { opener } = keyboardMenus.get(menuEl);
  // 실행 결과로 대화상자나 하위 메뉴가 열리면 그쪽이 "열기 전에 포커스가 있던 곳"을 기억한다.
  // 닫힌 뒤 카드로 돌아오도록 실행하기 전에 포커스를 먼저 돌려준다.
  if (opener?.isConnected) opener.focus({ preventScroll: true });
  item.click();
  window.setTimeout(() => {
    // 실행한 뒤에도 메뉴가 그대로 열려 있으면 그 항목에 머문다.
    if (opener && document.activeElement === opener && isFloatingMenuOpen(menuEl) && item.getClientRects().length > 0) item.focus();
  }, 0);
}

function onMenuKeydown(event) {
  lastInputWasKeyboard = true;
  if (event.defaultPrevented || event.isComposing || event.altKey || event.ctrlKey || event.metaKey) return;
  const menuEl = [...keyboardMenus.keys()].find(menu => menu.isConnected && isFloatingMenuOpen(menu));
  if (!menuEl) return;

  const target = event.target?.nodeType === 1 ? event.target : null;
  const inside = !!target && menuEl.contains(target);
  if (event.key === 'Tab') {
    // 포커스를 열었던 곳으로 돌려놓으면 브라우저가 거기서부터 다음 컨트롤로 옮긴다. 열린 메뉴가 남지 않는다.
    if (inside) closeKeyboardMenu(menuEl);
    return;
  }
  if (event.shiftKey) return;

  const items = visibleMenuItems(menuEl);
  const index = inside ? items.indexOf(target.closest('.context-menu-item')) : -1;
  let next = null;
  if (event.key === 'Escape') {
    closeKeyboardMenu(menuEl);
  } else if (event.key === 'ArrowDown') {
    next = items[(index + 1) % items.length];
  } else if (event.key === 'ArrowUp') {
    next = items[index <= 0 ? items.length - 1 : index - 1];
  } else if (event.key === 'Home' && inside) {
    next = items[0];
  } else if (event.key === 'End' && inside) {
    next = items[items.length - 1];
  } else if ((event.key === 'Enter' || event.key === ' ') && index >= 0) {
    if (!event.repeat) activateMenuItem(menuEl, items[index]);
  } else {
    return;
  }
  if (next) {
    // 마우스로 연 메뉴에 방향키로 들어갈 때는 지금 포커스가 있는 곳을 돌아갈 자리로 기억한다.
    if (!inside) {
      const active = document.activeElement;
      keyboardMenus.get(menuEl).opener = active && active !== document.body ? active : null;
    }
    next.focus();
  }
  event.preventDefault();
  event.stopPropagation();
}

function bindMenuKeyboard() {
  if (menuKeyboardBound) return;
  menuKeyboardBound = true;
  window.addEventListener('keydown', onMenuKeydown, true);
  for (const type of ['pointerdown', 'mousedown', 'touchstart']) {
    window.addEventListener(type, () => { lastInputWasKeyboard = false; }, { capture: true, passive: true });
  }
}

// close: 메뉴를 닫는 함수(모듈마다 닫을 때 정리할 상태가 다르다). 없으면 그냥 숨긴다.
export function enableMenuKeyboard(menuOrId, { close = null } = {}) {
  const menuEl = resolveMenuElement(menuOrId);
  if (!menuEl || keyboardMenus.has(menuEl)) return;
  keyboardMenus.set(menuEl, { close, opener: null });
  bindMenuKeyboard();
  describeMenu(menuEl);
}

// 키보드(메뉴 키, Shift+F10)로 낸 contextmenu 이벤트면 메뉴를 붙일 기준 요소를, 포인터로 낸 것이면 null을 돌려준다.
export function keyboardMenuAnchor(event, selector) {
  if (!lastInputWasKeyboard || !event || event.button === 2) return null;
  return event.target?.closest?.(selector) || null;
}
