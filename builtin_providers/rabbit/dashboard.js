(function (pluginId, shadowRoot, items) {
  const dbType = (items || []).find(item => item.db_type)?.db_type || window.currentLibraryType || 'general';
  const coverRatioModule = import('/static/js/series_cover_ratio.js');
  const tabs = shadowRoot.querySelector('[data-role="library-tabs"]');
  const row = shadowRoot.querySelector('[data-role="book-row"]');
  const previous = shadowRoot.querySelector('[data-scroll="left"]');
  const next = shadowRoot.querySelector('[data-scroll="right"]');
  if (!tabs || !row || !previous || !next) return;

  // 빈 상태 안내 (한국어/영어). 표시할 라이브러리는 설정의 ‘작품 정보 › 홈 화면 신규 도서’에서 고른다.
  // 메뉴 이름은 앱 언어팩의 것을 그대로 써서 실제 화면과 어긋나지 않게 하고, 언어팩이 없을 때만 아래 이름을 쓴다.
  const SETTINGS_PATH_KEYS = ['settings.group_library', 'settings.tab_metadata_works', 'metadata_settings.sec_home'];
  const EMPTY_TEXT = {
    ko: {
      path: ['라이브러리', '작품 정보', '홈 화면 신규 도서'],
      setup: path => `설정 › ${path}에서 표시할 라이브러리와 작품 수를 추가해 주세요.`,
      library: '이 라이브러리에 표시할 신규 도서가 없습니다.',
    },
    en: {
      path: ['Libraries', 'Work Details', 'New books on Home'],
      setup: path => `Add the libraries and number of books to show under Settings › ${path}.`,
      library: 'There are no new books to show for this library.',
    },
  };

  function emptyText(kind) {
    const lang = String(window.i18n?.currentLang || 'ko').toLowerCase();
    const text = EMPTY_TEXT[lang.startsWith('ko') ? 'ko' : 'en'];
    if (kind !== 'setup') return text.library;
    return text.setup(SETTINGS_PATH_KEYS.map((key, index) => {
      const label = window.i18n?.t?.(key, {}, text.path[index]);
      return label && label !== key ? label : text.path[index];
    }).join(' › '));
  }

  function emptyMessage(kind) {
    const empty = document.createElement('p');
    empty.className = 'rabbit-recent-books__empty';
    empty.dataset.emptyKind = kind;
    empty.textContent = emptyText(kind);
    return empty;
  }

  // 언어를 바꾸면 떠 있는 안내도 바꾼다. 홈을 다시 그릴 때마다 위젯이 새로 만들어지므로
  // 처리기는 가장 최근 위젯 것 하나만 남겨, 지난 위젯이 메모리에 붙잡혀 있지 않게 한다.
  const LANGUAGE_LISTENER = '__rabbitRecentBooksLanguageListener';
  function retranslateEmpty() {
    if (!shadowRoot.host?.isConnected) {
      window.removeEventListener('bookoasis_language_changed', retranslateEmpty);
      if (window[LANGUAGE_LISTENER] === retranslateEmpty) window[LANGUAGE_LISTENER] = null;
      return;
    }
    row.querySelectorAll('[data-empty-kind]').forEach(node => { node.textContent = emptyText(node.dataset.emptyKind); });
  }
  if (window[LANGUAGE_LISTENER]) window.removeEventListener('bookoasis_language_changed', window[LANGUAGE_LISTENER]);
  window[LANGUAGE_LISTENER] = retranslateEmpty;
  window.addEventListener('bookoasis_language_changed', retranslateEmpty);

  const libraries = [];
  const librariesById = new Map();
  function groupItems(source) {
    libraries.splice(0);
    librariesById.clear();
    if (!Array.isArray(source)) return;
    source.forEach(item => {
      if (!item) return;
      if ((item.item_type === 'metric' || item.metric) && item.library_id != null) {
        const library = {
          library_id: item.library_id,
          name: item.metric || item.title || '라이브러리',
          books: [],
        };
        libraries.push(library);
        librariesById.set(String(item.library_id), library);
      } else if (item.library_id != null) {
        librariesById.get(String(item.library_id))?.books.push(item);
      }
    });
  }
  groupItems(items);
  function enableDragScroll(element) {
    let start = null;
    let suppressClick = false;
    element.addEventListener('dragstart', event => event.preventDefault());
    element.addEventListener('pointerdown', event => {
      if (event.pointerType !== 'mouse' || event.button !== 0) return;
      suppressClick = false;
      start = { id: event.pointerId, x: event.clientX, left: element.scrollLeft, moved: false };
    });
    element.addEventListener('pointermove', event => {
      if (!start || event.pointerId !== start.id) return;
      if (!(event.buttons & 1)) { start = null; element.classList.remove('is-dragging'); return; }
      const delta = event.clientX - start.x;
      if (!start.moved && Math.abs(delta) < 6) return;
      if (!start.moved) {
        start.moved = true;
        element.setPointerCapture(event.pointerId);
        element.classList.add('is-dragging');
      }
      event.preventDefault();
      element.scrollLeft = start.left - delta;
    });
    const finish = event => {
      if (!start || start.id !== event.pointerId) return;
      suppressClick = start.moved;
      start = null;
      element.classList.remove('is-dragging');
      if (element.hasPointerCapture(event.pointerId)) element.releasePointerCapture(event.pointerId);
    };
    element.addEventListener('pointerup', finish);
    element.addEventListener('pointercancel', finish);
    element.addEventListener('lostpointercapture', finish);
    element.addEventListener('click', event => {
      if (!suppressClick || event.detail === 0) return;
      suppressClick = false;
      event.preventDefault();
      event.stopImmediatePropagation();
    }, true);
  }
  enableDragScroll(tabs);
  enableDragScroll(row);

  let activeIndex = 0;
  let tabScrollPosition = null;

  function captureScrollPosition() {
    const mainContent = document.querySelector('.library-main-content');
    return {
      mainContent,
      mainTop: mainContent?.scrollTop ?? 0,
      pageX: window.scrollX,
      pageY: window.scrollY,
    };
  }

  tabs.addEventListener('pointerdown', event => {
    const target = event.target instanceof Element ? event.target : null;
    if (target?.closest('[data-library-index]')) {
      tabScrollPosition = captureScrollPosition();
    }
  }, true);

  function updateNavigation() {
    previous.disabled = row.scrollLeft <= 1;
    next.disabled = row.scrollLeft + row.clientWidth >= row.scrollWidth - 1;
  }

  function fallbackCover(book, title) {
    const params = new URLSearchParams({
      title: title || '제목 없음',
      format: String(book.file_format || 'text'),
      seed: String(book.id || title || ''),
    });
    return `/covers/fallback?${params.toString()}`;
  }

  function coverUrl(book, title) {
    const fallback = fallbackCover(book, title);
    const cover = String(book.cover_image || book.cover || '').trim();
    if (!cover) return fallback;
    if (/^https?:\/\//i.test(cover) || cover.startsWith('/api/')) return cover;

    let path = cover.replace(/^[\\/]+/, '');
    if (path.toLowerCase().startsWith('covers/')) path = path.slice(7);
    const filename = path.split(/[\\/]/).pop();
    return path && !/[\\/]$/.test(cover) && filename && filename.includes('.')
      ? `/covers/${path}`
      : fallback;
  }

  function createCard(book, library) {
    const title = String(book.series_alias || book.series_name || book.title || '제목 없음');
    const seriesName = String(book.series_name || book.title || title);
    const libraryId = String(book.library_id == null ? library.library_id : book.library_id);
    const bookId = String(book.id || book.book_id || '');
    const card = document.createElement('article');
    card.className = 'book-card';
    card.tabIndex = 0;
    card.setAttribute('aria-label', `작품 상세 보기: ${title}`);
    card.dataset.seriesName = seriesName;
    card.dataset.libraryId = libraryId;
    card.dataset.bookId = bookId;
    coverRatioModule.then(module => module.bindSeriesCoverRatio(card, dbType));
    card.dataset.bookTitle = String(book.title || title);
    card.dataset.displayTitle = String(book.series_alias || seriesName || title);
    card.dataset.fileFormat = String(book.file_format || '');
    card.dataset.totalPages = String(book.total_pages || 0);

    const cover = document.createElement('div');
    cover.className = 'book-card-cover';
    const overlay = document.createElement('div');
    overlay.className = 'book-card-overlay';
    const image = document.createElement('img');
    image.src = coverUrl(book, title);
    image.alt = title;
    image.draggable = false;
    image.loading = 'lazy';
    image.decoding = 'async';
    image.addEventListener('load', () => image.classList.add('is-loaded'), { once: true });
    image.addEventListener('error', () => {
      const fallback = fallbackCover(book, title);
      if (image.getAttribute('src') !== fallback) image.src = fallback;
      else image.removeAttribute('src');
    });

    const readButton = document.createElement('button');
    readButton.className = 'btn-resume-series';
    readButton.type = 'button';
    readButton.dataset.role = 'open-reader';
    readButton.title = '바로읽기';
    readButton.setAttribute('aria-label', `${title} 바로읽기`);
    readButton.innerHTML = '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 7v14M12 7C9.8 5.4 6.7 5 3.5 5.7v13c3.2-.7 6.3-.3 8.5 1.3M12 7c2.2-1.6 5.3-2 8.5-1.3v13c-3.2-.7-6.3-.3-8.5 1.3"/></svg>';

    const info = document.createElement('div');
    info.className = 'book-card-info';
    const heading = document.createElement('h4');
    heading.className = 'book-card-title';
    heading.title = title;
    heading.textContent = title;

    cover.append(overlay, image, readButton);
    info.appendChild(heading);
    card.append(cover, info);
    return card;
  }

  function selectLibrary(index, focusTab = false, preserveScroll = true) {
    const scrollPosition = preserveScroll ? (tabScrollPosition || captureScrollPosition()) : null;
    tabScrollPosition = null;
    activeIndex = index;
    const library = libraries[index];
    tabs.querySelectorAll('[role="tab"]').forEach((tab, tabIndex) => {
      const selected = tabIndex === index;
      tab.setAttribute('aria-selected', selected ? 'true' : 'false');
      tab.tabIndex = selected ? 0 : -1;
      if (selected && focusTab) tab.focus();
    });

    row.replaceChildren();
    row.scrollLeft = 0;
    row.setAttribute('aria-labelledby', `rabbit-library-tab-${index}`);
    const books = Array.isArray(library.books) ? library.books : [];
    if (!books.length) {
      row.appendChild(emptyMessage('library'));
    } else {
      books.forEach(book => row.appendChild(createCard(book, library)));
    }
    updateNavigation();

    if (scrollPosition) {
      requestAnimationFrame(() => {
        if (scrollPosition.mainContent?.isConnected) {
          scrollPosition.mainContent.scrollTop = scrollPosition.mainTop;
        }
        if (window.scrollX !== scrollPosition.pageX || window.scrollY !== scrollPosition.pageY) {
          window.scrollTo(scrollPosition.pageX, scrollPosition.pageY);
        }
      });
    }
  }

  if (!libraries.length) {
    row.appendChild(emptyMessage('setup'));
    previous.disabled = true;
    next.disabled = true;
    return;
  }

  function renderTabs() {
    tabs.replaceChildren();
    libraries.forEach((library, index) => {
      const tab = document.createElement('button');
      tab.type = 'button';
      tab.className = 'rabbit-recent-books__tab';
      tab.id = `rabbit-library-tab-${index}`;
      tab.setAttribute('role', 'tab');
      tab.setAttribute('aria-controls', 'rabbit-library-books');
      tab.setAttribute('aria-selected', index === 0 ? 'true' : 'false');
      tab.tabIndex = index === 0 ? 0 : -1;
      tab.dataset.libraryIndex = String(index);

      const name = document.createElement('span');
      name.textContent = String(library.name || `라이브러리 ${index + 1}`);
      const count = document.createElement('span');
      count.className = 'rabbit-recent-books__count';
      count.textContent = String(Array.isArray(library.books) ? library.books.length : 0);
      tab.append(name, count);
      tabs.appendChild(tab);
    });
  }

  row.id = 'rabbit-library-books';
  renderTabs();
  selectLibrary(0, false, false);
  row.addEventListener('scroll', updateNavigation, { passive: true });

  // The host refreshes its own new-books row after a scan, but keeps plugin
  // widgets mounted. Requery only when that row receives a new data snapshot.
  // Reuse the host's refresh signal instead of opening another SSE connection.
  const coreNewRow = document.getElementById('dashboard-new-row');
  const widgetCard = shadowRoot.host.closest('[data-widget-kind="plugin"]');
  let coreSignature = coreNewRow?.__dashboardSignature || '';
  let itemsSignature = JSON.stringify(items || []);
  let refreshTimer = null;
  let refreshController = null;
  let refreshSequence = 0;
  let listObserver = null;
  let removalObserver = null;

  function disconnectRefresh() {
    if (refreshTimer) clearTimeout(refreshTimer);
    refreshController?.abort();
    listObserver?.disconnect();
    removalObserver?.disconnect();
  }

  async function refreshBooks() {
    if (!shadowRoot.host.isConnected) return disconnectRefresh();
    refreshController?.abort();
    const controller = new AbortController();
    refreshController = controller;
    const sequence = ++refreshSequence;
    try {
      const limit = widgetCard?.dataset.limit || '20';
      const response = await fetch(`/api/media/dashboard/widgets/${encodeURIComponent(pluginId)}/data?type=${encodeURIComponent(dbType)}&limit=${encodeURIComponent(limit)}`, {
        cache: 'no-store', credentials: 'same-origin', signal: controller.signal,
      });
      if (!response.ok) return;
      const data = await response.json();
      if (sequence !== refreshSequence || !shadowRoot.host.isConnected
          || !data?.success || !Array.isArray(data.items)) return;
      const signature = JSON.stringify(data.items);
      if (signature === itemsSignature) return;
      const previousLibraryId = String(libraries[activeIndex]?.library_id ?? '');
      const previousScroll = row.scrollLeft;
      itemsSignature = signature;
      groupItems(data.items);
      renderTabs();
      if (!libraries.length) {
        row.replaceChildren(emptyMessage('setup'));
        previous.disabled = true;
        next.disabled = true;
        return;
      }
      const nextIndex = Math.max(0, libraries.findIndex(library =>
        String(library.library_id) === previousLibraryId));
      selectLibrary(nextIndex, false, false);
      if (String(libraries[nextIndex].library_id) === previousLibraryId) {
        row.scrollLeft = previousScroll;
        updateNavigation();
      }
    } catch (error) {
      if (error.name !== 'AbortError') console.warn('[Rabbit widget] 신규 도서 갱신 실패:', error);
    }
  }

  if (coreNewRow && widgetCard?.parentElement && typeof MutationObserver === 'function') {
    listObserver = new MutationObserver(() => {
      if (!shadowRoot.host.isConnected) return disconnectRefresh();
      const nextSignature = coreNewRow.__dashboardSignature || '';
      if (!coreNewRow.__dashboardReady || !nextSignature.startsWith(dbType + ':')
          || nextSignature === coreSignature) return;
      const initialCoreRender = !coreSignature;
      coreSignature = nextSignature;
      // The widget and core row load together. That first render is not a
      // metadata/progress change and must not duplicate the initial query.
      if (initialCoreRender) return;
      if (refreshTimer) clearTimeout(refreshTimer);
      refreshTimer = setTimeout(refreshBooks, 150);
    });
    listObserver.observe(coreNewRow, { childList: true, subtree: true });
    removalObserver = new MutationObserver(() => {
      if (!shadowRoot.host.isConnected) disconnectRefresh();
    });
    removalObserver.observe(widgetCard.parentElement, { childList: true });
  }

  shadowRoot.addEventListener('click', event => {
    const target = event.target instanceof Element ? event.target : null;
    if (!target) return;

    const tab = target.closest('[data-library-index]');
    if (tab) {
      selectLibrary(Number(tab.dataset.libraryIndex));
      return;
    }

    const nav = target.closest('[data-scroll]');
    if (nav) {
      const direction = nav.dataset.scroll === 'left' ? -1 : 1;
      // 운영체제의 '동작 줄이기'를 켰으면 부드럽게 넘기지 않고 바로 옮긴다(앱의 static/js/utils/motion.js와 같은 기준).
      const reduceMotion = !!window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches;
      row.scrollBy({ left: direction * row.clientWidth * 0.7, behavior: reduceMotion ? 'auto' : 'smooth' });
      return;
    }

    const card = target.closest('.book-card');
    if (!card) return;

    const readButton = target.closest('[data-role="open-reader"]');
    if (readButton) {
      event.preventDefault();
      event.stopPropagation();
      if (typeof window.openReader === 'function' && card.dataset.bookId) {
        window.openReader(
          card.dataset.bookId,
          card.dataset.fileFormat,
          card.dataset.bookTitle,
          0,
          Number(card.dataset.totalPages) || 0
        );
      } else if (typeof window.openBookDetail === 'function') {
        window.openBookDetail(event, card.dataset.seriesName, card.dataset.libraryId, card.dataset.bookId, card.dataset.displayTitle);
      }
      return;
    }

    if (typeof window.openBookDetail === 'function') {
      window.openBookDetail(event, card.dataset.seriesName, card.dataset.libraryId, card.dataset.bookId, card.dataset.displayTitle);
    }
  });

  shadowRoot.addEventListener('keydown', event => {
    const target = event.target instanceof Element ? event.target : null;
    if (!target) return;

    const tab = target.closest('[data-library-index]');
    if (tab && (event.key === 'ArrowLeft' || event.key === 'ArrowRight')) {
      event.preventDefault();
      const offset = event.key === 'ArrowLeft' ? -1 : 1;
      selectLibrary((activeIndex + offset + libraries.length) % libraries.length, true);
      return;
    }

    const card = target.closest('.book-card');
    if (card && target === card && (event.key === 'Enter' || event.key === ' ')) {
      event.preventDefault();
      if (typeof window.openBookDetail === 'function') {
        window.openBookDetail(event, card.dataset.seriesName, card.dataset.libraryId, card.dataset.bookId, card.dataset.displayTitle);
      }
    }
  });
})(pluginId, shadowRoot, items);
