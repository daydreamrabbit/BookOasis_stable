// sidebar_manager.js – 모바일/데스크톱 사이드바 토글 및 상태 유지 관리
let lastToggleTime = 0;
let mobileNavigationToken = 0;
const MOBILE_BREAKPOINT = 1200;

function isMobileLayout() {
  return window.matchMedia(`(max-width: ${MOBILE_BREAKPOINT}px)`).matches;
}

function getSidebarElements() {
  const content = document.getElementById('sidebar-collapsible-content');
  const btn = document.getElementById('btn-sidebar-toggle');
  const mobileHeaderBtn = document.getElementById('btn-mobile-sidebar-toggle');
  const mobileCloseBtn = document.getElementById('btn-mobile-sidebar-close');
  const mobileBackdrop = document.getElementById('mobile-sidebar-backdrop');
  const desktopBtn = document.getElementById('btn-sidebar-toggle-desktop');
  const infoBtnMobile = document.getElementById('btn-category-info-mobile');
  const infoBtnDesktop = document.getElementById('btn-category-info');
  const brandHome = document.querySelector('[data-role="mobile-brand-home"]');
  const btnIcon = btn ? btn.querySelector('i') : null;
  return { content, btn, mobileHeaderBtn, mobileCloseBtn, mobileBackdrop, desktopBtn, infoBtnMobile, infoBtnDesktop, brandHome, btnIcon };
}

function translateSidebarLabel(key, fallback) {
  const value = window.i18n?.t?.(key, fallback);
  return value && value !== key ? value : fallback;
}

function setControlLabel(control, label) {
  if (!control?.setAttribute) return;
  control.setAttribute('aria-label', label);
  if (control.hasAttribute?.('title')) control.setAttribute('title', label);
}

// 모바일 메뉴 버튼, 서랍의 닫기 버튼, 배경 버튼의 이름을 현재 언어와 열림 상태에 맞춘다.
function syncMobileMenuLabels(isOpen) {
  const { mobileHeaderBtn, mobileCloseBtn, mobileBackdrop } = getSidebarElements();
  const closeLabel = translateSidebarLabel('sidebar.menu_close', '메뉴 닫기');
  setControlLabel(mobileHeaderBtn, isOpen ? closeLabel : translateSidebarLabel('sidebar.menu_open', '메뉴 열기'));
  setControlLabel(mobileCloseBtn, closeLabel);
  setControlLabel(mobileBackdrop, closeLabel);
}

// 모바일 서랍이 열려 있는 동안에만 포커스를 서랍 안에 가둔다(utils/focus_trap.js가 만든 전역).
// 열면 닫기 버튼으로 포커스가 가고, Escape로 닫히며, 닫히면 메뉴 버튼으로 돌아간다.
// 이 모듈은 테스트에서 단독으로 로드되므로 정적 import 대신 window 전역을 쓴다.
function syncDrawerFocusTrap(isOpen, initialFocus = null) {
  const focusManager = window.kiwikiFocus;
  if (!focusManager) return;
  const { content, mobileHeaderBtn, mobileBackdrop } = getSidebarElements();
  if (!content) return;
  if (!isOpen || !isMobileLayout()) {
    focusManager.deactivate(content);
    return;
  }
  focusManager.activate(content, {
    label: translateSidebarLabel('sidebar.menu_title', '메뉴'),
    initialFocus: initialFocus || '#btn-mobile-sidebar-close',
    returnFocus: document.querySelector('#header-navigation > summary') || mobileHeaderBtn,
    keepInteractive: [mobileBackdrop],
    onEscape: () => setSidebarMenuOpen(false),
    // 서랍 안의 버튼이 대화상자를 열면 대화상자가 서랍 밑에 깔리므로 서랍을 먼저 닫는다.
    // 대화상자가 닫히면(Escape·취소·저장) 서랍을 다시 열고 그 버튼으로 포커스를 돌려준다.
    onCovered: ({ opener } = {}) => {
      const selector = opener && content.contains(opener) ? describeDrawerControl(opener) : null;
      setSidebarMenuOpen(false);
      if (!selector) return undefined;
      return () => {
        if (isMobileLayout()) setSidebarMenuOpen(true, { initialFocus: selector });
      };
    },
  });
}

// 서랍 안 조작을 다시 찾을 선택자. 저장 뒤 목록이 다시 그려져 요소가 바뀌어도 같은 버튼을 찾는다.
function describeDrawerControl(el) {
  const escape = value => (window.CSS?.escape ? window.CSS.escape(value) : String(value).replace(/["\\]/g, '\\$&'));
  if (el.id) return `#${escape(el.id)}`;
  const marks = ['data-role', 'data-id', 'data-category-id']
    .filter(name => el.hasAttribute(name))
    .map(name => `[${name}="${escape(el.getAttribute(name))}"]`);
  return marks.length ? el.localName + marks.join('') : null;
}

// 모바일 머리글의 Kiwiki 제목은 홈으로 가는 버튼 역할을 한다. 이름은 화면 언어를 따른다.
function syncBrandHomeLabel() {
  const { brandHome } = getSidebarElements();
  if (brandHome) brandHome.setAttribute('aria-label', translateSidebarLabel('sidebar.brand_home', 'Kiwiki 홈으로 이동'));
}

export function syncSidebarResponsiveControls() {
  const { content, btn, mobileHeaderBtn, mobileBackdrop, desktopBtn, infoBtnMobile, infoBtnDesktop, brandHome } = getSidebarElements();
  const mobile = isMobileLayout();

  if (btn) {
    btn.style.setProperty('display', mobile ? 'block' : 'none', 'important');
  }
  if (desktopBtn) {
    desktopBtn.style.setProperty('display', mobile ? 'none' : 'flex', 'important');
  }
  if (mobileHeaderBtn) {
    mobileHeaderBtn.style.setProperty('display', mobile ? 'inline-flex' : 'none', 'important');
  }
  if (infoBtnMobile) {
    infoBtnMobile.style.setProperty('display', mobile ? 'inline-flex' : 'none', 'important');
  }
  if (infoBtnDesktop) {
    infoBtnDesktop.style.setProperty('display', mobile && infoBtnMobile ? 'none' : 'inline-flex', 'important');
  }
  if (brandHome) {
    brandHome.setAttribute('role', 'button');
    brandHome.setAttribute('tabindex', '0');
    syncBrandHomeLabel();
  }
  if (!mobile) {
    document.body?.classList?.remove('mobile-sidebar-open');
    if (mobileBackdrop) mobileBackdrop.hidden = true;
    if (content) {
      content.hidden = false;
      content.classList.remove('show');
      content.dataset.open = '0';
    }
    syncDrawerFocusTrap(false);
  }
}

function scheduleSidebarResponsiveSync() {
  syncSidebarResponsiveControls();
  window.requestAnimationFrame(syncSidebarResponsiveControls);
  window.setTimeout(syncSidebarResponsiveControls, 250);
}

function setSidebarMenuOpen(isOpen, options = {}) {
  const { resetScrollTop = false, initialFocus = null } = options;
  const { content, btn, mobileHeaderBtn, mobileBackdrop, btnIcon } = getSidebarElements();
  if (!content) return false;

  if (isOpen) {
    content.classList.add('show');
    content.hidden = false;
    if (resetScrollTop) {
      content.scrollTop = 0;
    }
    if (btnIcon) btnIcon.className = 'fa-solid fa-xmark';
    if (btn) btn.setAttribute('aria-expanded', 'true');
    if (mobileHeaderBtn) {
      mobileHeaderBtn.setAttribute('aria-expanded', 'true');
      mobileHeaderBtn.querySelector('i')?.classList.replace('fa-bars', 'fa-xmark');
    }
    if (mobileBackdrop) mobileBackdrop.hidden = false;
    document.body?.classList?.add('mobile-sidebar-open');
    content.dataset.open = '1';
    syncMobileMenuLabels(true);
    syncDrawerFocusTrap(true, initialFocus);
    return true;
  }

  content.classList.remove('show');
  content.hidden = true;
  if (btnIcon) btnIcon.className = 'fa-solid fa-bars';
  if (btn) btn.setAttribute('aria-expanded', 'false');
  if (mobileHeaderBtn) {
    mobileHeaderBtn.setAttribute('aria-expanded', 'false');
    mobileHeaderBtn.querySelector('i')?.classList.replace('fa-xmark', 'fa-bars');
  }
  if (mobileBackdrop) mobileBackdrop.hidden = true;
  document.body?.classList?.remove('mobile-sidebar-open');
  content.dataset.open = '0';
  syncMobileMenuLabels(false);
  syncDrawerFocusTrap(false);
  return true;
}

export function toggleSidebarMenu() {
  const now = Date.now();
  if (now - lastToggleTime < 180) {
    return; // 고스트 클릭 차단
  }
  lastToggleTime = now;

  const { content } = getSidebarElements();
  if (!content) return;

  const isOpen = content.classList.contains('show');
  setSidebarMenuOpen(!isOpen, { resetScrollTop: !isOpen && isMobileLayout() });
}

export function closeSidebarMenuForMobile() {
  if (!isMobileLayout()) return;
  setSidebarMenuOpen(false);
}

// 모바일에서 메뉴 항목을 누르면 데이터 조회나 기존 목록 정리보다 먼저 메뉴를 닫는다.
// category/index.js의 동적 메뉴 delegation은 캡처 단계에서 이벤트 전파를 중단하므로 위의
// sidebar 버블 리스너(initSidebarAutoClose)가 실행되지 않고, 홈/기록 이동은 selectCategory()가
// 진행률 저장을 await한 뒤에야 끝의 닫기 이벤트에 도달한다. 또 같은 이벤트 작업 안에서 바로
// 무거운 화면 전환을 시작하면 메뉴 닫힘이 다음 페인트까지 보이지 않아 메뉴가 멈춘 것처럼
// 느껴진다. 한 프레임을 양보한 뒤 가장 최근 이동 요청만 실행한다(연속 탭 시 앞선 요청은 취소).
export function runAfterMobileSidebarClose(callback) {
  if (typeof callback !== 'function') return;
  if (!isMobileLayout()) {
    callback();
    return;
  }

  const token = ++mobileNavigationToken;
  closeSidebarMenuForMobile();
  window.requestAnimationFrame(() => {
    window.setTimeout(() => {
      if (token !== mobileNavigationToken) return;
      callback();
    }, 0);
  });
}

export function syncSidebarMenuState() {
  const { content, btn, mobileHeaderBtn, mobileBackdrop, btnIcon } = getSidebarElements();
  if (!content || !btn) return;

  if (!isMobileLayout()) {
    content.hidden = false;
    content.classList.remove('show');
    content.dataset.open = '0';
    document.body?.classList?.remove('mobile-sidebar-open');
    if (mobileBackdrop) mobileBackdrop.hidden = true;
    if (btn) btn.setAttribute('aria-expanded', 'false');
    if (mobileHeaderBtn) mobileHeaderBtn.setAttribute('aria-expanded', 'false');
    syncMobileMenuLabels(false);
    syncDrawerFocusTrap(false);
    return;
  }

  const isOpen = content.classList.contains('show');
  btn.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
  if (btnIcon) btnIcon.className = isOpen ? 'fa-solid fa-xmark' : 'fa-solid fa-bars';
  if (mobileHeaderBtn) {
    mobileHeaderBtn.setAttribute('aria-expanded', isOpen ? 'true' : 'false');
    const icon = mobileHeaderBtn.querySelector('i');
    if (icon) icon.className = isOpen ? 'fa-solid fa-xmark' : 'fa-solid fa-bars';
  }
  if (mobileBackdrop) mobileBackdrop.hidden = !isOpen;
  document.body?.classList?.toggle('mobile-sidebar-open', isOpen && isMobileLayout());
  content.dataset.open = isOpen ? '1' : '0';
  content.hidden = !isOpen;
  syncMobileMenuLabels(isOpen);
  syncDrawerFocusTrap(isOpen);
}

// category/index.js가 그리는 항목들은 라벨이 <span>으로 감싸여 있지 않고 아이콘 뒤에 맨
// 텍스트로 붙어있는 경우가 많다(정적 HTML 마크업과 다름). 그래서 querySelector('span')만으론
// 라벨을 못 얻는 항목이 많아, 아이콘/버튼/배지 등 텍스트가 아닌 요소를 다 걷어낸 나머지
// 텍스트를 라벨로 취급한다.
function extractMenuItemLabel(item) {
  const clone = item.cloneNode(true);
  clone.querySelectorAll('i, button, small, div').forEach((el) => el.remove());
  return clone.textContent.replace(/\s+/g, ' ').trim();
}

// 사이드바 목적지(li.menu-item)는 클릭 delegation으로만 동작한다. 마크업과 클릭 처리는 그대로 두고
// Tab으로 닿을 수 있게 하고(tabindex), 링크로 읽히게 하며(role), 현재 위치를 aria-current로 알린다.
// 항목은 category/index.js가 수시로 다시 그리므로 목록이 바뀔 때마다 다시 붙인다.
function syncSidebarItemSemantics(list) {
  const setAttribute = (el, name, value) => {
    if (el.getAttribute(name) !== value) el.setAttribute(name, value);
  };
  // <li>가 링크 역할을 가지면 목록 구조가 맞지 않으므로, 목록 역할은 걷어 내고 내비게이션 영역으로 묶는다.
  const wrapper = list.closest('.sidebar-menu-wrapper');
  if (wrapper) {
    setAttribute(wrapper, 'role', 'navigation');
    setAttribute(wrapper, 'aria-label', translateSidebarLabel('sidebar.menu_title', '메뉴'));
  }
  setAttribute(list, 'role', 'none');
  list.querySelectorAll('ul, li:not(.menu-item)').forEach(el => setAttribute(el, 'role', 'none'));

  list.querySelectorAll('li.menu-item').forEach((item) => {
    const isAction = item.dataset.role === 'sidebar-show-more';
    setAttribute(item, 'role', isAction ? 'button' : 'link');
    setAttribute(item, 'tabindex', '0');
    if (!isAction && item.classList.contains('active')) setAttribute(item, 'aria-current', 'page');
    else item.removeAttribute('aria-current');
    // 항목 안에 버튼(고정, 추가, 휴지통)이 있으면 그 이름까지 섞여 읽히므로 라벨만 이름으로 준다.
    if (item.querySelector('button')) {
      const label = extractMenuItemLabel(item);
      if (label) {
        setAttribute(item, 'aria-label', label);
        item.dataset.navLabel = '1';
      }
    } else if (item.dataset.navLabel === '1') {
      item.removeAttribute('aria-label');
      delete item.dataset.navLabel;
    }
  });
}

function handleSidebarItemKeydown(event) {
  if (event.key !== 'Enter' && event.key !== ' ') return;
  if (event.defaultPrevented || event.repeat || event.isComposing
    || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) return;
  // 항목 안의 버튼은 각자 처리하므로, 항목 자신에 포커스가 있을 때만 클릭으로 바꾼다.
  const item = event.target;
  if (!item?.matches?.('.sidebar-menu li.menu-item')) return;
  // 뷰어와 오디오 플레이어가 열려 있으면 Space/Enter는 그쪽 단축키다.
  if (document.getElementById('media-viewer-modal')?.style.display === 'flex'
    || document.getElementById('audio-player-modal')?.style.display === 'block') return;
  event.preventDefault();
  event.stopPropagation();
  item.click();
}

function initSidebarItemKeyboardAccess() {
  const list = document.getElementById('sidebar-categories');
  if (!list || list.dataset.keyboardAccessBound === '1') return;
  list.dataset.keyboardAccessBound = '1';
  syncSidebarItemSemantics(list);
  if (typeof MutationObserver === 'function') {
    new MutationObserver(() => syncSidebarItemSemantics(list))
      .observe(list, { childList: true, subtree: true, attributes: true, attributeFilter: ['class'] });
  }
  // 캡처 단계에서 받는다: 모바일 서랍이 열려 있을 때 서랍 밖으로는 keydown이 올라가지 않는다.
  document.addEventListener('keydown', handleSidebarItemKeydown, true);
  window.addEventListener('kiwiki_language_changed', () => {
    syncSidebarItemSemantics(list);
    syncSidebarMenuState();
    syncBrandHomeLabel();
  });
  document.addEventListener('i18nReady', syncBrandHomeLabel);
}

// 접힘(아이콘 전용) 모드에서는 텍스트 라벨이 사라지므로, 남은 아이콘에 네이티브 title
// 툴팁으로 라벨을 대신 붙여준다. 펼침 상태에서는 라벨이 이미 보이니 title은 제거한다
// (그대로 두면 마우스오버 시 텍스트와 중복되는 브라우저 기본 툴팁이 뜬다).
function syncCollapsedSidebarTooltips(sidebar) {
  if (!sidebar) return;
  const isCollapsed = sidebar.classList.contains('collapsed');
  const items = sidebar.querySelectorAll('.menu-item, .sidebar-group-header, .sidebar-more-btn');
  items.forEach((item) => {
    if (!isCollapsed) {
      item.removeAttribute('title');
      return;
    }
    if (!item.dataset.fullLabel) {
      const label = extractMenuItemLabel(item);
      if (label) item.dataset.fullLabel = label;
    }
    if (item.dataset.fullLabel) item.setAttribute('title', item.dataset.fullLabel);
  });
}

export function toggleDesktopSidebar() {
  const sidebar = document.querySelector('.library-sidebar');
  if (sidebar) {
    sidebar.classList.toggle('collapsed');
    const isCollapsed = sidebar.classList.contains('collapsed');
    localStorage.setItem('desktopSidebarCollapsed', isCollapsed ? 'true' : 'false');
    syncCollapsedSidebarTooltips(sidebar);
  }
}

// 모바일 해상도(1200px 이하) 카테고리 클릭 시 사이드바 자동 닫기 처리 등록
export function initSidebarAutoClose() {
  const sidebar = document.querySelector('.library-sidebar');
  if (!sidebar || sidebar.dataset.mobileAutoCloseBound === '1') return;

  sidebar.dataset.mobileAutoCloseBound = '1';
  if (sidebar) {
    sidebar.addEventListener('click', (e) => {
      const menuItem = e.target.closest('.menu-item');
      if (menuItem && isMobileLayout()) {
        // 카테고리 전환 직후 재오픈이 즉시 되도록 쿨다운 타임스탬프는 건드리지 않음
        closeSidebarMenuForMobile();
      }
    });
  }
}

function initSidebarToggleButton() {
  const { btn, mobileHeaderBtn, mobileCloseBtn, mobileBackdrop } = getSidebarElements();
  [btn, mobileHeaderBtn].forEach((toggleButton) => {
    if (!toggleButton || toggleButton.dataset.toggleBound === '1') return;
    toggleButton.dataset.toggleBound = '1';
    toggleButton.addEventListener('click', (e) => {
      e.preventDefault();
      toggleSidebarMenu();
    });
  });
  [mobileCloseBtn, mobileBackdrop].forEach((closeButton) => {
    if (!closeButton || closeButton.dataset.toggleBound === '1') return;
    closeButton.dataset.toggleBound = '1';
    closeButton.addEventListener('click', (e) => {
      e.preventDefault();
      closeSidebarMenuForMobile();
    });
  });
}

function initSidebarCategorySync() {
  if (window.__sidebarCategorySyncBound) return;

  window.addEventListener('library:category-selected', () => {
    closeSidebarMenuForMobile();
    syncSidebarMenuState();
  });

  // 카테고리 목록이 innerHTML로 다시 렌더링된 뒤, 열린 상태라면 높이를 즉시 재측정
  window.addEventListener('library:categories-rendered', () => {
    syncSidebarMenuState();
    // 새로 그려진 항목들(플러그인 카테고리 등)에도 접힘 모드면 title 툴팁을 다시 채워준다
    syncCollapsedSidebarTooltips(document.querySelector('.library-sidebar'));
  });

  window.__sidebarCategorySyncBound = true;
}

// 예전엔 모바일 햄버거 버튼이 CSS position:fixed로 화면에 고정돼 있었고, 핀치줌 시
// visualViewport를 추적해 위치를 맞추는 JS가 있었다. 그 방식이 오히려 흔들림/사라짐
// 등 새 버그를 반복 유발해(2026-08-17) Kiwiki 로고 옆 일반 문서 흐름으로 되돌렸다
// (static/css/mobile.css의 .btn-sidebar-toggle 주석 참고). 더 이상 JS로 위치를 추적할
// 필요가 없어져 관련 코드(syncMobileToggleViewportPosition 등)를 전부 제거했다.

// iOS Safari는 화면 잠금 해제 후 백그라운드 상태에서 이미 그려져 있던 콘텐츠를 즉시
// 다시 페인트하지 않는 경우가 있다(알려진 WebKit 리페인트 버그, 커뮤니티 리포트:
// 잠금 해제 시 상단 헤더(로고+햄버거)가 안 나타남). transform을 살짝 건드렸다 되돌리는
// 것만으로 강제 리페인트를 유도할 수 있다. (버튼이 더 이상 fixed가 아니어도 이 리페인트
// 버그 자체는 fixed 여부와 무관하게 발생할 수 있어 유지한다.)
function forceIosHeaderRepaint() {
  const header = document.querySelector('.sidebar-header-wrapper');
  const sidebar = document.querySelector('.library-sidebar');
  [header, sidebar].forEach((el) => {
    if (!el) return;
    // 어떤 종류의 WebKit 리페인트 누락인지 확신할 수 없어(컴포지팅 레이어 문제인지,
    // 순수 페인트 누락인지) transform과 opacity 두 가지 강제 리페인트 트릭을 함께
    // 건다 - 실제 로그로 확인된 증상은 "계산된 display는 정상인데 화면엔 안 그려짐"
    // 이라, 레이아웃(reflow)이 아니라 페인트 단계의 문제로 보고 opacity를 추가했다.
    const prevOpacity = el.style.opacity;
    el.style.webkitTransform = 'translateZ(0)';
    el.style.opacity = '0.999';
    window.requestAnimationFrame(() => {
      el.style.webkitTransform = '';
      el.style.opacity = prevOpacity;
    });
  });
}

// 실제 원인 확정(2026-08-17, 원격 로그로 확인): 헤더가 "안 그려진" 게 아니라 화면 위로
// 스크롤되어 가려진 것이었다(headerRect.top이 -30~-59까지 나감). html/body가
// overflow:hidden이라도 iOS Safari는 키보드 표시/숨김, 주소창 접힘 등으로 여전히 창을
// 스크롤시킬 수 있다. tab_media_library.js::recoverTopCategoryUiAfterBack()에 뒤로가기
// 전용으로 이미 있던 스크롤 복구 로직과 동일한 원리를 탭 전환/포그라운드 복귀 등
// 다른 트리거 경로에도 적용한다.
function resetScrollIfHeaderHidden() {
  if (!isMobileLayout()) return;
  const sidebarHeader = document.querySelector('.sidebar-header-wrapper');
  const libraryHeader = document.querySelector('.library-header');
  const mainContent = document.querySelector('.library-main-content');
  const isOutOfView = (element) => {
    if (!element) return false;
    const rect = element.getBoundingClientRect();
    return rect.bottom <= 0 || rect.top < -4;
  };
  const libraryScrollTop = Number(mainContent?.scrollTop || 0);
  // .library-header는 목록 스크롤에 따라 정상적으로 화면 위로 사라진다. 이때
  // 목록 자체를 0으로 되돌리면 라이브러리 전환이나 창 포커스 복귀 때마다 튄다.
  // 목록이 맨 위인데도 헤더가 가려진 경우에만 문서 스크롤 위치를 복구한다.
  const appShellOutOfView = isOutOfView(sidebarHeader)
    || (libraryScrollTop === 0 && isOutOfView(libraryHeader));
  if (appShellOutOfView) {
    // y=0 대신 y=1로 스크롤: iOS Safari는 스크롤 위치가 정확히 0일 때 주소창을
    // 완전히 펼치며 페이지 콘텐츠 위에 겹쳐 그리는 버그가 있다. 1px만 남겨두면
    // 주소창이 겹치지 않으면서도 사실상 맨 위와 동일하게 보인다.
    window.scrollTo(0, 1);
  }
}

function initSidebarViewportRecovery() {
  if (window.__sidebarViewportRecoveryBound) return;

  const mediaQuery = window.matchMedia(`(max-width: ${MOBILE_BREAKPOINT}px)`);
  let lastLayoutWidth = Math.round(window.innerWidth);
  const recover = () => {
    scheduleSidebarResponsiveSync();
    forceIosHeaderRepaint();
    resetScrollIfHeaderHidden();
  };

  window.addEventListener('pageshow', recover);
  window.addEventListener('focus', recover);
  const recoverAfterWidthChange = () => {
    const nextWidth = Math.round(window.innerWidth);
    // 모바일 브라우저 주소창이 접히는 동안에는 높이 변화만으로 resize가 반복된다.
    // 폭이 바뀐 경우에만 반응형 재계산과 강제 repaint를 수행한다.
    if (Math.abs(nextWidth - lastLayoutWidth) < 2) return;
    lastLayoutWidth = nextWidth;
    recover();
  };
  window.addEventListener('resize', recoverAfterWidthChange, { passive: true });
  window.addEventListener('orientationchange', () => {
    lastLayoutWidth = Math.round(window.innerWidth);
    recover();
  });
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') recover();
  });
  if (typeof mediaQuery.addEventListener === 'function') {
    mediaQuery.addEventListener('change', recover);
  } else if (typeof mediaQuery.addListener === 'function') {
    mediaQuery.addListener(recover);
  }

  window.__sidebarViewportRecoveryBound = true;
}

export function initSidebarInteractions() {
  initSidebarToggleButton();
  initSidebarAutoClose();
  initSidebarCategorySync();
  initSidebarItemKeyboardAccess();
  initSidebarViewportRecovery();
  // 최초 로드 시에도(백그라운드 복귀 경로와 무관하게) 계산된 display 값과 실제 화면에
  // 그려지는 것이 어긋나는 iOS WebKit 리페인트 버그가 재현됐다(로그상 display는 전부
  // 정상인데 화면엔 안 보임). 1회 보정으로 안 될 수 있어(실측: 300ms 1회 시도로도
  // 재현됨) 여러 시점에 반복 시도한다.
  syncSidebarResponsiveControls();
  resetScrollIfHeaderHidden();
  [100, 300, 800, 1500].forEach((delay) => {
    window.setTimeout(() => {
      forceIosHeaderRepaint();
      resetScrollIfHeaderHidden();
    }, delay);
  });
  syncSidebarMenuState();
}

// 데스크톱 사이드바 초기 접힘 상태 로컬스토리지 기반 복원
export function restoreDesktopSidebarState() {
  if (window.innerWidth > 1200) {
    const isCollapsed = localStorage.getItem('desktopSidebarCollapsed') === 'true';
    const sidebar = document.querySelector('.library-sidebar');
    if (isCollapsed && sidebar) {
      sidebar.classList.add('collapsed');
      syncCollapsedSidebarTooltips(sidebar);
    }
  }
}

// HTML 인라인 onclick 등과의 하위 호환성을 위해 window 전역 공간 노출
window.toggleSidebarMenu = toggleSidebarMenu;
window.toggleDesktopSidebar = toggleDesktopSidebar;
