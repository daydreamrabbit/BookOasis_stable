import { VIEWER_FONTS } from '../viewer_settings.js';
import { applyMobileTextInsets } from './text_mobile_insets.js';
import { getTxtPageScrollLeft, setTxtPageScrollLeft } from './txt_page_utils.js';

// 내장 폰트 로드 실패 시(파일 누락/네트워크 오류) 되돌아갈 시스템 폰트 체인
const BUILTIN_FONT_FALLBACKS = {
  gothic: "'Nanum Gothic', 'Malgun Gothic', sans-serif",
  pretendard: "'Pretendard', -apple-system, BlinkMacSystemFont, system-ui, sans-serif",
};

// KoPub 바탕은 라이선스 이슈로 기본 번들 제공 중단 — 과거 이 값을 저장해둔
// 사용자 설정이 깨지지 않도록 순수 CSS 폴백만 남겨둔다 (커스텀 업로드로 대체 권장)
const LEGACY_FONT_FALLBACKS = {
  batang: "'Nanum Myeongjo', serif",
};

export function applyFontFamilyToElement(element, fontKey, customFonts, loadAndApplyCustomFont) {
  const builtin = VIEWER_FONTS.find(f => f.name === fontKey);
  if (builtin) {
    loadAndApplyCustomFont(builtin.name, builtin.url, element, BUILTIN_FONT_FALLBACKS[fontKey]);
    return;
  }
  if (LEGACY_FONT_FALLBACKS[fontKey]) {
    element.style.fontFamily = LEGACY_FONT_FALLBACKS[fontKey];
    return;
  }
  const found = (customFonts || []).find(f => f.name === fontKey);
  if (found) {
    loadAndApplyCustomFont(found.name, found.url, element);
  } else {
    element.style.fontFamily = fontKey;
  }
}

export function applyTxtSettingsCore(ctx) {
  const {
    options,
    container,
    scrollWrapper,
    contentArea,
    localStorage,
    getViewerSettings,
    getCurrentChunkIdx,
    setCurrentChunkIdx,
    getChunkCount,
    getActiveBookId,
    getTxtAnchorInfo,
    restoreTxtAnchorInfo,
    renderCurrentChunk,
    snapTxtPageScrollLeft,
    saveDetailPosition,
    showRestoreLoadingToast,
    setPendingRestoreTimer,
    applyFontFamily,
  } = ctx;

  const savedBookId = getActiveBookId();
  const savedChunkIdx = getCurrentChunkIdx();
  const previousMode = options.previousMode || (scrollWrapper.classList.contains('scroll-mode-page') ? 'page' : 'scroll');
  const { theme, fontSize, fontFamily, scrollMode, lineHeight } = getViewerSettings();
  const isModeSwitch = previousMode !== scrollMode;
  let preservedViewport = null;

  // ── 앵커 캡처: DOM이 아직 이전 모드 상태일 때 즉시 수행해야 정확함 ──
  // runApply() 내부(double-rAF 후)에 두면 DOM이 이미 바뀌어 위치가 틀림
  let preservedAnchor = null;
  if (isModeSwitch) {
    const rawAnchor = getTxtAnchorInfo(previousMode);
    // anchorText가 공백/특수문자만으로 구성된 경우 복원이 불가능하므로 검증
    if (rawAnchor && rawAnchor.anchorText) {
      const nonWhitespace = rawAnchor.anchorText.replace(/\s/g, '');
      if (nonWhitespace.length >= 5) {
        preservedAnchor = rawAnchor;
      }
    }
    if (container) container.style.pointerEvents = 'none';

    // 앵커 복원이 실패하더라도 모드 전환 직전의 실제 뷰포트 비율을 기준으로 복원한다.
    if (previousMode === 'scroll') {
      const maxScrollTop = Math.max(0, scrollWrapper.scrollHeight - scrollWrapper.clientHeight);
      const topRatio = maxScrollTop > 0 ? (scrollWrapper.scrollTop / maxScrollTop) : 0;
      preservedViewport = { mode: 'scroll', topRatio: Math.max(0, Math.min(1, topRatio)) };
    } else {
      const maxScrollLeft = Math.max(0, scrollWrapper.scrollWidth - scrollWrapper.clientWidth);
      const leftRatio = maxScrollLeft > 0 ? (getTxtPageScrollLeft(scrollWrapper) / maxScrollLeft) : 0;
      preservedViewport = { mode: 'page', leftRatio: Math.max(0, Math.min(1, leftRatio)) };
    }

    console.log('[Viewer-Txt] 앵커 캡처 완료 (전환 전):', preservedAnchor);
  }

  const runApply = () => {
    console.log('[Viewer-Txt] applyTxtSettings 전환 시작 - 현재 챕터:', savedChunkIdx);

    if (scrollWrapper.__txtScrollHandler) {
      scrollWrapper.removeEventListener('scroll', scrollWrapper.__txtScrollHandler);
    }

    container.className = `viewer-pane ${theme.className}`;
    contentArea.style.fontSize = `${fontSize}rem`;
    contentArea.style.lineHeight = lineHeight;

    if (scrollMode === 'page') {
      scrollWrapper.scrollTop = 0;
      scrollWrapper.classList.add('scroll-mode-page');
      container.classList.add('scroll-mode-page');

      contentArea.style.paddingTop = '0';
      contentArea.style.paddingBottom = '0';
      contentArea.style.paddingLeft = '0';
      contentArea.style.paddingRight = '0';

      const padTop = parseInt(localStorage.getItem('viewer_padding_top') || '40', 10);
      const padBottom = parseInt(localStorage.getItem('viewer_padding_bottom') || '60', 10);
      const padLeft = parseInt(localStorage.getItem('viewer_padding_left') || '20', 10);
      const padRight = parseInt(localStorage.getItem('viewer_padding_right') || '20', 10);
      const parentWidth = container ? container.clientWidth : window.innerWidth;
      const targetWidth = Math.floor(parentWidth - (padLeft + padRight));

      scrollWrapper.style.height = `calc(100vh - ${80 + padTop + padBottom}px)`;
      scrollWrapper.style.marginTop = `${padTop + 40}px`;
      scrollWrapper.style.marginBottom = '40px';
      scrollWrapper.style.marginLeft = 'auto';
      scrollWrapper.style.marginRight = 'auto';
      scrollWrapper.style.paddingTop = '0';
      const pageStep = localStorage.getItem('comic_page_step') || '1';
      const removeCenterGap = (localStorage.getItem('remove_2page_center_gap') === '1');
      contentArea.classList.toggle('epub-no-center-gap', removeCenterGap);
      const pageGap = pageStep === '2' ? (removeCenterGap ? 0 : 40) : 0;

      scrollWrapper.style.paddingLeft = '0';
      scrollWrapper.style.paddingRight = '0';

      const isMobileView = (window.innerWidth <= 768);
      const safeTargetWidth = Math.max(260, targetWidth);
      if (isMobileView) {
        scrollWrapper.style.width = `${safeTargetWidth}px`;
        scrollWrapper.style.maxWidth = '100%';
      } else {
        scrollWrapper.style.width = '100%';
        if (pageStep === '2') {
          scrollWrapper.style.maxWidth = `${Math.min(safeTargetWidth, 1600)}px`;
        } else {
          scrollWrapper.style.maxWidth = `${Math.min(safeTargetWidth, 800)}px`;
        }
      }

      // Measure text columns at their normal width. Rendering may subsequently
      // widen an image-only sheet without changing the text reading width.
      contentArea.classList.remove('epub-single-landscape');
      scrollWrapper.style.setProperty('--epub-illustration-max-width', `${Math.min(safeTargetWidth, 1600)}px`);
      const wrapperWidth = Math.max(1, Math.floor(scrollWrapper.clientWidth));
      const singleColWidth = pageStep === '2'
        ? Math.max(1, Math.floor((wrapperWidth - pageGap) / 2))
        : Math.max(1, wrapperWidth);

      // WebKit(iOS)에서 %/calc 기반 columnWidth + fixed columnCount 조합은
      // 페이지 컬럼이 1개로 축소되어 탭 시 챕터 단위 점프로 오인될 수 있다.
      // 픽셀 기반 columnWidth를 사용해 실제 페이지 컬럼 폭을 고정한다.
      contentArea.style.columnCount = 'auto';
      contentArea.style.columnGap = `${pageGap}px`;
      contentArea.style.setProperty('--epub-image-gap', `${pageGap}px`);
      contentArea.style.columnWidth = `${singleColWidth}px`;
      contentArea.style.columnFill = 'auto';
      contentArea.style.height = '100%';

      scrollWrapper.style.columnCount = '';
      scrollWrapper.style.columnWidth = '';
      scrollWrapper.style.columnGap = '';
    } else {
      // 페이지 모드에서 남은 가로 위치와 레이아웃 인라인 값을 먼저 제거한다.
      // 특히 2장 보기의 확장 폭이 남으면 연속 스크롤 본문이 좌우로 잘린다.
      setTxtPageScrollLeft(scrollWrapper, 0);
      scrollWrapper.classList.remove('scroll-mode-page');
      container.classList.remove('scroll-mode-page');

      scrollWrapper.style.height = '100%';
      scrollWrapper.style.width = '';
      scrollWrapper.style.maxWidth = '850px';
      scrollWrapper.style.marginTop = '0';
      scrollWrapper.style.marginBottom = '0';
      scrollWrapper.style.marginLeft = 'auto';
      scrollWrapper.style.marginRight = 'auto';
      scrollWrapper.style.padding = '0';
      scrollWrapper.style.columnCount = '';
      scrollWrapper.style.columnWidth = '';
      scrollWrapper.style.columnGap = '';

      contentArea.style.columnCount = '';
      contentArea.style.columnWidth = '';
      contentArea.style.columnGap = '';
      contentArea.style.columnFill = '';
      contentArea.style.height = '';
      contentArea.style.width = '';
      contentArea.style.marginRight = '0';

      const padTop = parseInt(localStorage.getItem('viewer_padding_top') || '40', 10);
      const padBottom = parseInt(localStorage.getItem('viewer_padding_bottom') || '60', 10);
      const padLeft = parseInt(localStorage.getItem('viewer_padding_left') || '20', 10);
      const padRight = parseInt(localStorage.getItem('viewer_padding_right') || '20', 10);
      contentArea.style.paddingTop = `${padTop}px`;
      contentArea.style.paddingBottom = `${padBottom}px`;
      contentArea.style.paddingLeft = `${padLeft}px`;
      contentArea.style.paddingRight = `${padRight}px`;
    }

    applyMobileTextInsets(scrollWrapper, contentArea, localStorage);
    applyFontFamily(contentArea, fontFamily);

    if (scrollMode === 'page' && document.fonts && document.fonts.ready) {
      document.fonts.ready.then(() => {
        requestAnimationFrame(() => {
          if (scrollWrapper && scrollWrapper.classList.contains('scroll-mode-page')) {
            snapTxtPageScrollLeft(scrollWrapper);
          }
        });
      });
    }

    setCurrentChunkIdx(savedChunkIdx);
    renderCurrentChunk(true);

    let restored = false;
    const skipSavedPositionRestore = !!options.skipSavedPositionRestore;
    const savedPosStr = localStorage.getItem(`viewer_last_pos_${getActiveBookId()}`);
    if (!skipSavedPositionRestore && !isModeSwitch && savedPosStr) {
      try {
        const pos = JSON.parse(savedPosStr);
        if (pos && pos.chunkIdx === getCurrentChunkIdx()) {
          showRestoreLoadingToast(window.i18n?.t?.('viewer.chrome.restoring_position', '위치 복원 중...') || '위치 복원 중...');
          const timerId = setTimeout(() => {
            if (scrollMode === 'scroll') {
              scrollWrapper.scrollTop = pos.scrollTop;
              // 스크롤 오프셋 복원 후 눈에 보이는 챕터 주변(null) 동적 fetch
              if (window.dispatchEvent) {
                scrollWrapper.dispatchEvent(new Event('scroll'));
              }
            } else {
              setTxtPageScrollLeft(scrollWrapper, pos.scrollLeft);
              snapTxtPageScrollLeft(scrollWrapper);
            }
            setPendingRestoreTimer(null);
            if (container) container.style.pointerEvents = '';
            console.log(`[Viewer-Txt] 로컬 세부 위치 복원 성공 (left=${pos.scrollLeft}, top=${pos.scrollTop})`);
          }, 150);
          setPendingRestoreTimer(timerId);
          restored = true;
        }
      } catch (e) {}
    }

    if (!restored && isModeSwitch && preservedAnchor) {
      const timerId = setTimeout(() => {
        const ok = restoreTxtAnchorInfo(preservedAnchor);
        if (ok) {
          snapTxtPageScrollLeft(scrollWrapper);
          saveDetailPosition();
          console.log('[Viewer-Txt] 모드 전환 앵커 1차 복원 수행 완료');
        }
        
        // ── iOS WebKit Reflow 지연 방어: 2차 래치(Latch) 재검증 ──
        setTimeout(() => {
          if (scrollMode === 'scroll') {
            const currentScrollTop = scrollWrapper ? scrollWrapper.scrollTop : 0;
            // 1차 복원이 실패했거나 offsetTop 미계산으로 scrollTop 이 0에 불과한 경우 재조정
            if (!ok || currentScrollTop === 0) {
              const reOk = restoreTxtAnchorInfo(preservedAnchor);
              if (!reOk || (scrollWrapper && scrollWrapper.scrollTop === 0)) {
                const targetChunk = contentArea.querySelector(`.txt-scroll-chunk[data-idx="${getCurrentChunkIdx()}"]`);
                if (targetChunk && targetChunk.offsetTop > 0) {
                  scrollWrapper.scrollTop = Math.max(0, targetChunk.offsetTop - 20);
                  console.log(`[Viewer-Txt][iOS SafeGuard] 2차 래치로 챕터 오프셋(${targetChunk.offsetTop}) 복원완료`);
                }
              }
            }
          }
          setPendingRestoreTimer(null);
          if (container) container.style.pointerEvents = '';
        }, 120);
      }, 150);
      setPendingRestoreTimer(timerId);
      restored = true;
    }

    // Initial server/local resume is owned by initTxtViewer. A delayed fallback
    // here can otherwise reset a successfully restored scroll position to zero.
    if (!restored && !options.resumePending) {
      if (scrollMode === 'scroll') {
        setTimeout(() => {
          const maxScrollTop = Math.max(0, scrollWrapper.scrollHeight - scrollWrapper.clientHeight);
          if (isModeSwitch && preservedViewport) {
            let ratio = 0;
            if (preservedViewport.mode === 'scroll') {
              ratio = preservedViewport.topRatio || 0;
            } else {
              ratio = preservedViewport.leftRatio || 0;
            }
            scrollWrapper.scrollTop = maxScrollTop * ratio;
            console.log(`[Viewer-Txt] 모드 전환 비율 복원 적용 (scrollTop ratio=${ratio.toFixed(4)})`);
          } else {
            const targetChunk = contentArea.querySelector(`.txt-scroll-chunk[data-idx="${getCurrentChunkIdx()}"]`);
            if (targetChunk) {
              scrollWrapper.scrollTop = Math.max(0, targetChunk.offsetTop - 20);
              console.log(`[Viewer-Txt] 챕터 오프셋 기준으로 스크롤 정렬 완료 (scrollTop = ${scrollWrapper.scrollTop})`);
            } else {
              const ratio = getCurrentChunkIdx() / Math.max(1, getChunkCount());
              scrollWrapper.scrollTop = scrollWrapper.scrollHeight * ratio;
            }
          }
          if (container) container.style.pointerEvents = '';
        }, 150);
      } else {
        if (isModeSwitch && preservedViewport) {
          const maxScrollLeft = Math.max(0, scrollWrapper.scrollWidth - scrollWrapper.clientWidth);
          let ratio = 0;
          if (preservedViewport.mode === 'page') {
            ratio = preservedViewport.leftRatio || 0;
          }
          setTxtPageScrollLeft(scrollWrapper, maxScrollLeft * ratio);
          console.log(`[Viewer-Txt] 모드 전환 비율 복원 적용 (scrollLeft ratio=${ratio.toFixed(4)})`);
        } else {
          setTxtPageScrollLeft(scrollWrapper, 0);
        }
        snapTxtPageScrollLeft(scrollWrapper);
        if (container) container.style.pointerEvents = '';
      }
    }

    setTimeout(() => {
      if (container) container.style.pointerEvents = '';
      if (scrollWrapper.__txtScrollHandler) {
        scrollWrapper.addEventListener('scroll', scrollWrapper.__txtScrollHandler, { passive: true });
      }
    }, 300);
  };

  if (isModeSwitch) {
    // double-rAF: viewer.js의 전환 피드백 오버레이가 먼저 화면에 그려진 뒤
    // 무거운 DOM 재배치를 시작한다.
    requestAnimationFrame(() => {
      requestAnimationFrame(() => {
        // A saved chapter may finish loading while a previous layout waits for its frames.
        if (getActiveBookId() !== savedBookId || getCurrentChunkIdx() !== savedChunkIdx) {
          if (container) container.style.pointerEvents = '';
          return;
        }
        runApply();
      });
    });
  } else {
    runApply();
  }
}
