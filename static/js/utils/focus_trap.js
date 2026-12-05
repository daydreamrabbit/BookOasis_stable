// focus_trap.js – 대화상자(.library-modal)와 모바일 메뉴 서랍이 함께 쓰는 포커스 관리
//
// 대화상자는 각 모듈이 `modal.style.display = 'flex' | 'none'`으로만 여닫는다. 여닫는 코드를
// 하나씩 고치는 대신 표시 상태를 관찰해서, 어떤 코드가 열었든 같은 규칙을 적용한다.
//   - 열리면 포커스를 안으로 옮기고, Tab/Shift+Tab은 안에서만 돈다.
//   - Escape는 맨 위 대화상자 하나만 닫고, 뒤 화면의 단축키로 새어 나가지 않는다.
//   - 닫히면 열기 전에 포커스가 있던 요소로 돌아간다.
//   - 열려 있는 동안 뒤 화면은 inert라서 Tab으로도 닿지 않는다.
// 이 파일은 modal.style.display를 바꾸지 않는다(scheduler.js 등이 그 값을 직접 비교한다).

const GLOBAL_KEY = 'bookOasisFocus';
const MODAL_CLASS = 'library-modal';
const CLOSE_SELECTOR = '.library-modal-close';
const FOCUSABLE_SELECTOR = [
  'a[href]', 'area[href]', 'button', 'input:not([type="hidden"])', 'select', 'textarea', 'summary',
  'iframe', 'audio[controls]', 'video[controls]', '[contenteditable]:not([contenteditable="false"])', '[tabindex]',
].join(',');
const NON_TEXT_INPUT_TYPES = new Set(['button', 'checkbox', 'color', 'file', 'image', 'radio', 'range', 'reset', 'submit']);
// 대화상자를 연 Enter가 이어서 들어올 때(길게 누르기, 연달아 두 번) 무시하는 시간과, 여는 키로 보는 시간.
const OPENING_ENTER_GUARD_MS = 500;
const OPENING_ENTER_WINDOW_MS = 1000;
const NEVER_INERT_TAGS = new Set(['SCRIPT', 'STYLE', 'LINK', 'TEMPLATE', 'NOSCRIPT']);

function createFocusManager() {
  const stack = [];           // 열린 순서대로 쌓인 레이어. 마지막이 맨 위다.
  const inerted = new Set();  // 이 파일이 inert를 붙인 요소(원래 inert였던 요소는 건드리지 않는다)
  const watched = new WeakSet();
  let lastFocusMove = null;   // 가장 최근의 포커스 이동 { from, to }
  let enterHeld = false;      // Enter를 누르고 있는 중인지
  let lastEnterDownAt = -Infinity;
  const modals = document.getElementsByClassName(MODAL_CLASS);
  let attributeObserver = null;

  const topLayer = () => stack[stack.length - 1] || null;

  function translate(key, fallback) {
    const value = window.i18n?.t?.(key, fallback);
    return value && value !== key ? value : fallback;
  }

  function isVisible(el) {
    if (!el?.isConnected) return false;
    if (typeof el.checkVisibility === 'function') {
      return el.checkVisibility({ checkVisibilityCSS: true, visibilityProperty: true });
    }
    return el.getClientRects().length > 0 && getComputedStyle(el).visibility !== 'hidden';
  }

  function isTabbable(el) {
    if (el.tabIndex < 0 || el.matches(':disabled') || el.closest('[inert]')) return false;
    if (el.localName === 'input' && el.type === 'radio' && el.name && !el.checked) {
      // 라디오 묶음에서는 선택된 항목만 Tab으로 멈춘다.
      const scope = el.form || el.getRootNode();
      if (scope.querySelector?.(`input[type="radio"][name="${CSS.escape(el.name)}"]:checked`)) return false;
    }
    return true;
  }

  function getFocusable(container) {
    if (!container?.querySelectorAll) return [];
    return [...container.querySelectorAll(FOCUSABLE_SELECTOR)].filter(el => isTabbable(el) && isVisible(el));
  }

  function canReceiveFocus(el) {
    return !!el && el.nodeType === 1 && el !== document.body && el !== document.documentElement
      && !el.matches(':disabled') && !el.closest('[inert]') && isVisible(el);
  }

  function focusElement(el, preventScroll = false) {
    try { el?.focus?.({ preventScroll }); } catch { /* 포커스를 받을 수 없는 요소는 건너뛴다. */ }
  }

  function inScope(layer, node) {
    return !!node && (layer.root.contains(node) || layer.keepInteractive.some(el => el.contains(node)));
  }

  function isFocusLost(active) {
    return !active || active === document.body || active === document.documentElement || !!active.closest?.('[inert]');
  }

  function queryAll(selector) {
    try {
      return [...document.querySelectorAll(selector)];
    } catch {
      return [];
    }
  }

  // 열기 버튼이 다시 그려져 다른 요소로 바뀌어도 찾을 수 있게, id 또는 data-*·aria-label 속성으로 선택자를 만든다.
  // 저장하면서 이름이 바뀌면 aria-label도 달라지므로, data-* 속성만으로 찾은 같은 종류의 버튼들의 이름과
  // 그 가운데 몇 번째였는지도 함께 기억한다.
  function describeElement(el) {
    if (el.id) return { exact: `#${CSS.escape(el.id)}` };
    const toSelector = marks => el.localName + marks.map(attribute => `[${attribute.name}="${CSS.escape(attribute.value)}"]`).join('');
    const data = [...el.attributes].filter(attribute => attribute.name.startsWith('data-'));
    const label = [...el.attributes].filter(attribute => attribute.name === 'aria-label');
    if (!data.length && !label.length) return null;
    const description = { exact: toSelector([...data, ...label]) };
    if (data.length && label.length) {
      description.loose = toSelector(data);
      const siblings = queryAll(description.loose);
      description.index = siblings.indexOf(el);
      description.labels = siblings.map(sibling => sibling.getAttribute('aria-label'));
    }
    return description;
  }

  function findBySelector(description) {
    if (!description) return null;
    const exact = queryAll(description.exact).find(canReceiveFocus);
    if (exact || !description.loose) return exact || null;
    // 이름이 바뀐 경우: 전에 없던 이름의 버튼이 하나뿐이면 그것이 열기 버튼이다. 가려낼 수 없으면 원래 자리의 버튼으로 간다.
    const candidates = queryAll(description.loose);
    const renamed = candidates.filter(candidate => !description.labels.includes(candidate.getAttribute('aria-label')));
    const target = renamed.length === 1
      ? renamed[0]
      : candidates[Math.min(Math.max(description.index, 0), candidates.length - 1)];
    return canReceiveFocus(target) ? target : (candidates.find(canReceiveFocus) || null);
  }

  function resolveReturnTarget(layer) {
    return canReceiveFocus(layer.returnFocus) ? layer.returnFocus : findBySelector(layer.returnSelector);
  }

  // 저장한 뒤 목록이 다시 그려지면 열기 버튼이 새 요소로 바뀐다. 잠시 지켜보다가,
  // 포커스가 갈 곳을 잃은 상태라면 같은 자리의 새 버튼으로 옮긴다.
  function followReplacedOpener(selector, current) {
    if (!selector) return;
    const observer = new MutationObserver(() => {
      if (current?.isConnected) return;
      const replacement = !topLayer() && isFocusLost(document.activeElement) ? findBySelector(selector) : null;
      if (replacement) focusElement(replacement);
      if (replacement || topLayer() || !isFocusLost(document.activeElement)) stop();
    });
    const timer = window.setTimeout(() => observer.disconnect(), 3000);
    const stop = () => {
      observer.disconnect();
      window.clearTimeout(timer);
    };
    observer.observe(document.body, { childList: true, subtree: true });
  }

  function setLayerAttribute(layer, el, name, value) {
    layer.restoreAttributes.push([el, name, el.getAttribute(name)]);
    el.setAttribute(name, value);
  }

  // 지금 보이지 않는 형제(닫힌 컨텍스트 메뉴, 팝오버 등)는 건드리지 않는다. 대화상자 위에
  // 나중에 뜨는 메뉴나 알림까지 inert가 되어 눌리지 않는 일을 막는다.
  function shouldStayInteractive(el, layer) {
    return el.hasAttribute('inert') || NEVER_INERT_TAGS.has(el.tagName) || el.id === 'toast-container'
      || el.matches('[aria-live], [role="status"], [role="alert"]')
      || layer.keepInteractive.some(kept => el === kept || el.contains(kept))
      || !isVisible(el);
  }

  // 맨 위 레이어만 조작할 수 있게, 그 레이어에서 body까지 올라가며 만나는 형제 요소를 모두 inert로 만든다.
  function applyInert() {
    inerted.forEach(el => el.removeAttribute('inert'));
    inerted.clear();
    const layer = topLayer();
    if (!layer) return;
    let node = layer.root;
    while (node && node !== document.body && node.parentElement) {
      const parent = node.parentElement;
      for (const sibling of parent.children) {
        if (sibling === node || shouldStayInteractive(sibling, layer)) continue;
        sibling.setAttribute('inert', '');
        inerted.add(sibling);
      }
      node = parent;
    }
  }

  function prefersNoKeyboardPopup() {
    return !!window.matchMedia?.('(hover: none) and (pointer: coarse)').matches;
  }

  function isTextEntry(el) {
    if (el.isContentEditable || el.localName === 'textarea') return true;
    return el.localName === 'input' && !NON_TEXT_INPUT_TYPES.has(el.type);
  }

  function focusInitial(layer, preferred) {
    const active = document.activeElement;
    // 여는 코드가 이미 안쪽에 포커스를 두었으면 그대로 둔다.
    if (active && active !== layer.root && layer.root.contains(active) && isVisible(active)) return;
    let target = typeof preferred === 'string' ? layer.root.querySelector(preferred) : preferred;
    if (!canReceiveFocus(target)) {
      const focusable = getFocusable(layer.root);
      target = focusable.find(el => !el.matches(CLOSE_SELECTOR)) || focusable[0] || null;
      // 터치 기기에서 입력란에 바로 포커스를 두면 화면 키보드가 대화상자를 가리므로 상자 자체에 둔다.
      if (target && prefersNoKeyboardPopup() && isTextEntry(target)) target = null;
    }
    if (target) focusElement(target);
    else focusElement(layer.container, true);
  }

  // Enter로 연 대화상자는 첫 입력란이 곧바로 포커스를 받는다. 그 Enter를 계속 누르고 있거나 연달아 한 번 더
  // 누르면 입력란이 그 키를 받아 내용이 그대로 제출되므로, 여는 동작에 딸려 온 Enter는 받지 않는다.
  function guardOpeningEnter(layer) {
    const now = performance.now();
    const openedByEnter = enterHeld || now - lastEnterDownAt < OPENING_ENTER_WINDOW_MS;
    layer.enterHeldSinceOpen = enterHeld;
    layer.enterGuardUntil = openedByEnter ? now + OPENING_ENTER_GUARD_MS : 0;
    layer.autoFocused = document.activeElement;
  }

  function isOpeningEnter(layer, event) {
    // 조합을 완료한 뒤 별도로 누른 Enter만 여기 온다. 확정된 값이 조합 전으로 돌아간 경우는 취소다.
    const composition = layer.composition;
    if (composition) {
      layer.composition = null;
      if (composition.field === event.target && composition.edited !== composition.before
          && (event.target.value ?? event.target.textContent) === composition.edited) {
        layer.enterGuardUntil = 0;
      }
    }
    const stillOpening = (event.repeat && layer.enterHeldSinceOpen) || performance.now() < layer.enterGuardUntil;
    if (!stillOpening) return false;
    // 사용자가 직접 옮겨 간 버튼(닫기 등)에서 누른 Enter는 그대로 둔다.
    const target = event.target;
    return target === layer.autoFocused || (target?.nodeType === 1 && isTextEntry(target));
  }

  // 실제 입력은 키보드, 붙여넣기, 가상 키보드로도 온다. 조합 중간 값은 확정 편집으로 보지 않는다.
  function trackDialogEdit(event) {
    const layer = topLayer();
    const field = event.target;
    if (!event.isTrusted || !layer || !layer.root.contains(field)) return;
    if (event.type === 'compositionstart') {
      layer.composition = { field, before: field.value ?? field.textContent };
    } else if (event.isComposing) {
      if (layer.composition?.field === field) layer.composition.edited = field.value ?? field.textContent;
    } else {
      layer.composition = null;
      layer.enterGuardUntil = 0;
    }
  }

  function trackEnterKey(event) {
    if (event.key !== 'Enter') return;
    enterHeld = event.type === 'keydown';
    if (enterHeld && !event.repeat) lastEnterDownAt = performance.now();
    if (!enterHeld) stack.forEach((layer) => { layer.enterHeldSinceOpen = false; });
  }

  function stopShortcutLeak(event) {
    // 대화상자 안에서 누른 키가 document/window의 전역 단축키(서재 전환, 검색, 뷰어)로 올라가지 않게 한다.
    event.stopPropagation();
  }

  function attachLayer(layer) {
    layer.root.addEventListener('keydown', stopShortcutLeak);
    // 안쪽 목록이 다시 그려지면서 포커스를 갖고 있던 요소가 사라지면 다시 안으로 옮긴다.
    layer.contentObserver = new MutationObserver(() => {
      if (topLayer() !== layer || !layer.lastFocused || layer.lastFocused.isConnected) return;
      if (isFocusLost(document.activeElement)) focusInitial(layer, layer.initialFocus);
    });
    layer.contentObserver.observe(layer.root, { childList: true, subtree: true });
  }

  function detachLayer(layer) {
    layer.root.removeEventListener('keydown', stopShortcutLeak);
    layer.contentObserver?.disconnect();
  }

  function release(layer, { restoreFocus = true } = {}) {
    const index = stack.indexOf(layer);
    if (index === -1) return;
    const wasTop = index === stack.length - 1;
    stack.splice(index, 1);
    detachLayer(layer);
    layer.restoreAttributes.reverse().forEach(([el, name, previous]) => {
      if (previous === null) el.removeAttribute(name);
      else el.setAttribute(name, previous);
    });
    // 아래 레이어가 먼저 닫히면, 그 안의 버튼으로 돌아가려던 위 레이어가 돌아갈 곳을 물려받는다.
    stack.slice(index).forEach((upper) => {
      if (upper.returnFocus && layer.root.contains(upper.returnFocus)) {
        upper.returnFocus = layer.returnFocus;
        upper.returnSelector = layer.returnSelector;
      }
    });
    applyInert();
    if (!wasTop || !restoreFocus) return;
    // 닫는 코드가 포커스를 이미 다른 곳으로 옮겼으면 존중한다.
    const active = document.activeElement;
    if (!isFocusLost(active) && !inScope(layer, active) && isVisible(active)) return;
    // 이 레이어가 열리면서 닫힌 아래 레이어(모바일 서랍)를 다시 연다. 다시 연 레이어가 열기 버튼으로 포커스를 옮긴다.
    if (layer.uncover.length) {
      layer.uncover.forEach(reopen => reopen());
      const now = document.activeElement;
      if (!isFocusLost(now) && isVisible(now)) return;
    }
    const target = resolveReturnTarget(layer);
    if (target) focusElement(target);
    else if (topLayer()) focusInitial(topLayer());
    if (!topLayer()) followReplacedOpener(layer.returnSelector, target);
  }

  function findOpener(root, explicit) {
    if (explicit) return explicit;
    const active = document.activeElement;
    if (isFocusLost(active)) return null;
    if (!root.contains(active)) return active;
    // 여는 코드가 이미 포커스를 안으로 옮겼으면, 그 이동 직전에 포커스가 있던 바깥 요소가 열기 버튼이다.
    const from = lastFocusMove && root.contains(lastFocusMove.to) ? lastFocusMove.from : null;
    return from && !root.contains(from) ? from : null;
  }

  // root: 포커스를 가둘 요소. options:
  //   container       포커스할 컨트롤이 없을 때 대신 포커스를 받는 요소(기본 root)
  //   label / labelledBy  주면 container에 role="dialog", aria-modal, 이름을 붙였다가 닫을 때 되돌린다
  //   initialFocus    처음 포커스할 요소 또는 선택자
  //   returnFocus     닫을 때 포커스를 돌려줄 요소(기본: 열기 직전에 포커스가 있던 요소)
  //   keepInteractive root 밖에 있지만 계속 눌려야 하는 요소(서랍의 배경 버튼 등)
  //   onEscape        Escape를 눌렀을 때 호출(없으면 Escape를 삼키기만 한다)
  //   onCovered       다른 레이어가 이 위에 열리기 직전에 { opener }(위 레이어를 연 요소)를 받아 호출된다(서랍은 이때 스스로 닫는다).
  //                   함수를 돌려주면 위 레이어가 닫힐 때 그 함수를 불러 아래 레이어를 다시 연다(서랍 안의 버튼으로 돌아가기).
  // 반환값: release({ restoreFocus }) 함수. 같은 root로 다시 부르면 기존 레이어를 그대로 쓴다.
  function activate(root, options = {}) {
    if (!root || root.nodeType !== 1) return () => {};
    const existing = stack.find(layer => layer.root === root);
    if (existing) return existing.release;

    // 아래 레이어가 닫히며 포커스를 옮기기 전에 열기 버튼을 알아 둔다.
    const coveredOpener = findOpener(root, options.returnFocus);
    const uncover = [];
    [...stack].reverse().forEach((lower) => {
      const reopen = lower.onCovered?.({ opener: coveredOpener });
      if (typeof reopen === 'function') uncover.push(reopen);
    });
    // 다시 열어 줄 아래 레이어가 없으면, 예전처럼 아래 레이어가 닫힌 뒤의 포커스를 열기 버튼으로 본다.
    const opener = uncover.length ? coveredOpener : findOpener(root, options.returnFocus);
    const layer = {
      root,
      container: options.container || root,
      onEscape: typeof options.onEscape === 'function' ? options.onEscape : null,
      onCovered: typeof options.onCovered === 'function' ? options.onCovered : null,
      keepInteractive: (options.keepInteractive || []).filter(Boolean),
      returnFocus: opener,
      returnSelector: opener ? describeElement(opener) : null,
      restoreAttributes: [],
      watched: options.watched === true,
      initialFocus: options.initialFocus,
      lastFocused: null,
      contentObserver: null,
      uncover,
      release: null,
    };
    layer.release = releaseOptions => release(layer, releaseOptions);

    if (options.label || options.labelledBy) {
      setLayerAttribute(layer, layer.container, 'role', 'dialog');
      setLayerAttribute(layer, layer.container, 'aria-modal', 'true');
      if (options.labelledBy) setLayerAttribute(layer, layer.container, 'aria-labelledby', options.labelledBy);
      else setLayerAttribute(layer, layer.container, 'aria-label', options.label);
    }
    if (!layer.container.hasAttribute('tabindex')) setLayerAttribute(layer, layer.container, 'tabindex', '-1');

    stack.push(layer);
    attachLayer(layer);
    applyInert();
    focusInitial(layer, layer.initialFocus);
    guardOpeningEnter(layer);
    return layer.release;
  }

  function deactivate(root, releaseOptions) {
    stack.find(layer => layer.root === root)?.release(releaseOptions);
  }

  function isActive(root) {
    return stack.some(layer => layer.root === root);
  }

  function handleTab(event, layer, active) {
    const focusable = getFocusable(layer.root);
    if (!focusable.length) {
      event.preventDefault();
      focusElement(layer.container, true);
      return;
    }
    const backward = event.shiftKey;
    if (!isFocusLost(active) && layer.root.contains(active)) {
      // 진행 방향에 멈출 곳이 남아 있으면 브라우저의 기본 이동에 맡긴다.
      const direction = backward ? Node.DOCUMENT_POSITION_PRECEDING : Node.DOCUMENT_POSITION_FOLLOWING;
      if (focusable.some(el => el !== active && (active.compareDocumentPosition(el) & direction))) return;
    }
    event.preventDefault();
    focusElement(backward ? focusable[focusable.length - 1] : focusable[0]);
  }

  function isUpgradedCloseControl(el) {
    return !!el?.matches?.(`${CLOSE_SELECTOR}[role="button"]`) && !el.matches('button, a[href], input');
  }

  function onKeydown(event) {
    const layer = topLayer();
    if (event.isComposing || event.keyCode === 229) {
      // IME가 Enter의 기본 동작으로 글자를 확정하도록 두고, 이 키가 일으키는 폼의 암시적 제출만 막는다.
      if (layer && (event.key === 'Enter' || event.code === 'Enter' || event.code === 'NumpadEnter')
          && layer.root.contains(event.target) && event.target.form) {
        const form = event.target.form;
        layer.imeSubmitForm = form;
        setTimeout(() => { if (layer.imeSubmitForm === form) layer.imeSubmitForm = null; }, 0);
        event.stopImmediatePropagation();
      }
      return;
    }
    if (layer) layer.imeSubmitForm = null;
    const openingEnter = !!layer && event.key === 'Enter' && isOpeningEnter(layer, event);
    trackEnterKey(event);
    if (!layer) return;
    const active = document.activeElement;
    const lost = isFocusLost(active);
    // 대화상자 위에 뜬 다른 창(브라우저 <dialog> 등)이 포커스를 갖고 있으면 관여하지 않는다.
    if (!lost && !inScope(layer, active)) return;

    const plain = !event.altKey && !event.ctrlKey && !event.metaKey;
    if (openingEnter) {
      event.preventDefault();
      event.stopImmediatePropagation();
      return;
    }
    if (event.key === 'Tab' && plain) {
      handleTab(event, layer, active);
      return;
    }
    if (event.key === 'Escape' && plain && !event.shiftKey) {
      if (event.defaultPrevented) return;
      event.preventDefault();
      event.stopImmediatePropagation();
      // 키를 누르고 있어서 반복되는 Escape로 아래 대화상자까지 연달아 닫히지 않게 한다.
      if (!event.repeat) layer.onEscape?.(event);
      return;
    }
    if ((event.key === 'Enter' || event.key === ' ') && plain && isUpgradedCloseControl(event.target)) {
      // <span> 닫기 표시를 버튼처럼 쓴다. preventDefault로 keypress/스크롤도 막는다.
      event.preventDefault();
      event.stopPropagation();
      if (!event.repeat) event.target.click();
      return;
    }
    if (lost) {
      // 포커스를 잃은 채(예: 배경을 클릭한 뒤) 누른 키가 뒤 화면의 단축키를 건드리지 않게 한다.
      event.stopPropagation();
      focusElement(layer.container, true);
    }
  }

  function onFocusIn(event) {
    const target = event.target;
    if (!target || target.nodeType !== 1) return;
    lastFocusMove = { from: event.relatedTarget, to: target };
    const layer = topLayer();
    if (!layer) return;
    if (layer.root.contains(target)) {
      layer.lastFocused = target;
    } else if (target.closest('[inert]')) {
      // inert를 지원하지 않는 브라우저에서 뒤 화면으로 포커스가 나간 경우 되돌린다.
      focusElement(canReceiveFocus(layer.lastFocused) ? layer.lastFocused : (getFocusable(layer.root)[0] || layer.container));
    }
  }

  function uniqueId(base) {
    let candidate = base;
    for (let suffix = 2; document.getElementById(candidate); suffix += 1) candidate = `${base}-${suffix}`;
    return candidate;
  }

  // 대화상자 역할·이름과 닫기 표시(<span>&times;</span>)의 버튼 의미를 붙인다. 여러 번 불러도 결과가 같다.
  function prepareDialog(modal) {
    const container = modal.querySelector('.library-modal-content') || modal.firstElementChild || modal;
    if (!container.hasAttribute('role')) container.setAttribute('role', 'dialog');
    if (!container.hasAttribute('aria-modal')) container.setAttribute('aria-modal', 'true');
    if (!container.hasAttribute('aria-labelledby') && !container.hasAttribute('aria-label')) {
      const heading = container.querySelector('.library-modal-header :is(h1, h2, h3, h4)') || container.querySelector('h1, h2, h3, h4');
      if (heading) {
        if (!heading.id) heading.id = uniqueId(`${modal.id || MODAL_CLASS}-title`);
        container.setAttribute('aria-labelledby', heading.id);
      }
    }
    if (!container.hasAttribute('tabindex')) container.setAttribute('tabindex', '-1');

    const closeLabel = translate('common.close', '닫기');
    modal.querySelectorAll(CLOSE_SELECTOR).forEach((control) => {
      if (control.matches('button, a[href], input')) {
        if (!control.hasAttribute('aria-label')) control.setAttribute('aria-label', closeLabel);
        return;
      }
      control.setAttribute('role', 'button');
      control.setAttribute('tabindex', '0');
      control.setAttribute('aria-label', closeLabel);
    });
    return container;
  }

  function zIndexOf(el) {
    return Number.parseInt(getComputedStyle(el).zIndex, 10) || 0;
  }

  function syncDialogs() {
    try {
      // 먼저 닫힌 것을 위에서부터 정리하고, 그다음 새로 열린 것을 아래에서부터 쌓는다.
      [...stack].reverse().forEach((layer) => {
        if (layer.watched && !isVisible(layer.root)) layer.release();
      });
      [...modals]
        .filter(modal => isVisible(modal) && !isActive(modal))
        .sort((a, b) => zIndexOf(a) - zIndexOf(b))
        .forEach((modal) => {
          const container = prepareDialog(modal);
          activate(modal, {
            container,
            watched: true,
            // 닫기 표시가 없는 진행 안내(데이터 이동 중)는 Escape로 닫히지 않는다.
            onEscape: () => modal.querySelector(CLOSE_SELECTOR)?.click(),
          });
        });
    } catch (error) {
      // 실패하면 화면이 inert로 잠긴 채 남지 않도록 모두 푼다.
      stack.splice(0).forEach(detachLayer);
      applyInert();
      console.error('[focus] dialog sync failed', error);
    }
  }

  function watchDialog(modal) {
    if (!modal || watched.has(modal)) return false;
    watched.add(modal);
    prepareDialog(modal);
    attributeObserver.observe(modal, { attributes: true, attributeFilter: ['style', 'class', 'hidden'] });
    return true;
  }

  function watchAllDialogs() {
    let found = false;
    for (const modal of modals) found = watchDialog(modal) || found;
    return found;
  }

  function init() {
    attributeObserver = new MutationObserver(syncDialogs);
    // 나중에 추가되는 대화상자와, 열린 채 DOM에서 빠지는 대화상자를 따라간다.
    new MutationObserver(() => {
      if (watchAllDialogs() || stack.some(layer => !layer.root.isConnected)) syncDialogs();
    }).observe(document.documentElement, { childList: true, subtree: true });
    // 이전 화면에서 누른 Enter는 다음 마우스·터치 개창의 원인이 아니다.
    window.addEventListener('pointerdown', event => { if (event.isTrusted) lastEnterDownAt = -Infinity; }, true);
    for (const type of ['input', 'compositionstart']) {
      document.addEventListener(type, trackDialogEdit, true);
    }
    window.addEventListener('submit', event => {
      if (topLayer()?.imeSubmitForm === event.target) {
        event.preventDefault();
        event.stopImmediatePropagation();
      }
    }, true);
    window.addEventListener('keydown', onKeydown, true);
    window.addEventListener('keyup', trackEnterKey, true);
    window.addEventListener('blur', () => { enterHeld = false; });
    document.addEventListener('focusin', onFocusIn, true);
    // 닫기 표시의 이름은 번역 사전이 준비된 뒤와 언어를 바꾼 뒤에 다시 붙인다.
    const refreshDialogLabels = () => { for (const modal of modals) prepareDialog(modal); };
    document.addEventListener('i18nReady', refreshDialogLabels);
    window.addEventListener('bookoasis_language_changed', refreshDialogLabels);
    if (watchAllDialogs()) syncDialogs();
  }

  init();
  return { activate, deactivate, isActive, getFocusable, watchDialog, sync: syncDialogs };
}

// 같은 모듈이 ?rev= 쿼리만 다른 주소로 두 번 로드돼도 레이어 스택은 하나만 쓴다.
const focusManager = window[GLOBAL_KEY] || (window[GLOBAL_KEY] = createFocusManager());

export const activateFocusTrap = (root, options) => focusManager.activate(root, options);
export const deactivateFocusTrap = (root, options) => focusManager.deactivate(root, options);
export const getFocusableElements = container => focusManager.getFocusable(container);
export default focusManager;
