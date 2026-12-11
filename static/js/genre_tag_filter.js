// genre_tag_filter.js – 장르 및 태그 플로팅 모달창 관리 모듈
import { state } from './state.js';

let genresData = [];
let tagsData = [];
let selectedGenres = new Set();
let selectedTags = new Set();
let currentTab = 'genres'; // 'genres' or 'tags'
let activeDrag = false;
let currentX = 0;
let currentY = 0;
let initialX = 0;
let initialY = 0;
let xOffset = 0;
let yOffset = 0;

function normalizeMetadataToken(token) {
    if (!token) return '';
    return String(token)
        .replace(/^[\s'"\[\],]+|[\s'"\[\],]+$/g, '')
        .replace(/\s{2,}/g, ' ')
        .trim();
}

// genre/tags 값은 DB의 books.genre/books.tags(사용자/플러그인/MCP 쓰기 도구가 채울 수 있는
// 자유 텍스트)에서 온다 - innerHTML로 꽂기 전에 반드시 이스케이프해야 한다.
function escapeHtml(value) {
    return String(value ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}

// 언어팩 문구. 키가 없거나 언어팩이 아직 없으면 한국어 기본값을 쓴다.
function tr(key, fallback, vars = {}) {
    const value = window.i18n?.t?.(key, vars);
    if (value && value !== key) return value;
    return Object.entries(vars).reduce((text, [name, item]) => text.split(`{${name}}`).join(String(item)), fallback);
}

export async function initFloatingFilter() {
    const modal = document.getElementById('floating-filter-modal');
    const header = document.getElementById('filter-modal-header');
    const btnClose = document.getElementById('btn-filter-close');
    const btnReset = document.getElementById('btn-filter-reset');
    const btnApply = document.getElementById('btn-filter-apply');
    const tabGenres = document.getElementById('tab-genres');
    const tabTags = document.getElementById('tab-tags');
    const searchInput = document.getElementById('filter-search-input');

    if (!modal || modal.dataset.filterInitialized === '1') return;
    modal.dataset.filterInitialized = '1';
    document.querySelectorAll('.filter-read-option').forEach(button => {
        button.addEventListener('click', () => setReadFilter(button.dataset.readFilter || ''));
    });
    syncReadFilterUI();
    updateActiveFilterBar();
    if (!document.getElementById('genre-tag-filter-mode')) {
        // 글자에 data-i18n을 달아 언어를 바꾸면 translateDOM이 함께 바꾼다. select의 이름은 보이는 글자다.
        const label = document.createElement('label');
        label.className = 'filter-match-mode';
        const text = document.createElement('span');
        text.id = 'genre-tag-filter-mode-label';
        text.dataset.i18n = 'filter.match_mode';
        text.textContent = tr('filter.match_mode', '선택값 연결');
        const mode = document.createElement('select');
        mode.id = 'genre-tag-filter-mode';
        mode.setAttribute('aria-labelledby', text.id);
        for (const [value, key, fallback] of [['and', 'filter.match_all', '모두 포함 AND'], ['or', 'filter.match_any', '하나 이상 OR']]) {
            const option = document.createElement('option');
            option.value = value;
            option.dataset.i18n = key;
            option.textContent = tr(key, fallback);
            mode.append(option);
        }
        mode.value = state.filterMode || 'and';
        label.append(text, mode); searchInput?.parentElement?.after(label);
    }
    // 칩·고른 칩·알림 바는 그때그때 만드는 글자라 언어를 바꾸면 다시 그린다.
    window.addEventListener('kiwiki_language_changed', () => {
        renderChips();
        renderSelectedChips();
        updateActiveFilterBar();
    });

    // 드래그 앤 드롭 바인딩
    header.addEventListener('mousedown', dragStart);
    document.addEventListener('mouseup', dragEnd);
    document.addEventListener('mousemove', drag);

    // 버튼 이벤트 바인딩
    btnClose.addEventListener('click', closeFilterModal);
    // Esc로 창을 닫는다(초점은 위 closeFilterModal이 연 단추로 돌려준다). 한글 조합 중의 Esc는 조합 취소로 둔다.
    modal.addEventListener('keydown', (event) => {
        if (event.key !== 'Escape' || event.isComposing || modal.style.display === 'none') return;
        event.preventDefault();
        event.stopPropagation();
        closeFilterModal();
    });
    window.addEventListener('kiwiki:view-changing', event => {
        if (event.detail?.viewName !== 'grid') closeFilterModal();
    });
    window.addEventListener('library:category-selected', closeFilterModal);
    btnReset.addEventListener('click', resetAllFilters);
    btnApply.addEventListener('click', applyFilters);

    tabGenres.addEventListener('click', () => switchFilterTab('genres'));
    tabTags.addEventListener('click', () => switchFilterTab('tags'));
    searchInput.addEventListener('input', onFilterSearchChange);

    // 필터 창 바깥을 클릭하면 닫는다. 필터 창 내부의 검색/탭/칩 조작과
    // 필터 열기 버튼을 다시 누르는 동작은 외부 클릭으로 처리하지 않는다.
    if (document.body.dataset.floatingFilterOutsideBound !== '1') {
        document.body.dataset.floatingFilterOutsideBound = '1';
        document.addEventListener('click', (event) => {
            const currentModal = document.getElementById('floating-filter-modal');
            const currentAnchor = document.getElementById('btn-open-filter');
            if (!currentModal || currentModal.style.display === 'none') return;

            const target = event.target;
            // Chips rerender their container on selection, which detaches the
            // clicked node before this document-level listener runs. `contains`
            // then incorrectly treats that internal click as an outside click.
            // The event path is captured before dispatch and still includes the
            // modal after its child is replaced.
            const eventPath = typeof event.composedPath === 'function' ? event.composedPath() : [];
            if ((target instanceof Element && (currentModal.contains(target) || currentAnchor?.contains(target))) ||
                eventPath.includes(currentModal) || (currentAnchor && eventPath.includes(currentAnchor))) {
                return;
            }

            currentModal.style.display = 'none';
        }, true);
    }

    if (modal.dataset.positionBound !== '1') {
        modal.dataset.positionBound = '1';
        window.addEventListener('resize', () => {
            if (modal.style.display !== 'none') positionFilterModal();
        });
    }

    // 전역 함수 바인딩 (HTML onclick 바인딩 호환용)
    window.toggleFilterModal = toggleFilterModal;
    window.selectGenreFilter = selectGenreFilter;
    window.selectTagFilter = selectTagFilter;
    window.quickFilterByGenre = quickFilterByGenre;
    window.quickFilterByTag = quickFilterByTag;
    window.removeActiveFilterItem = removeActiveFilterItem;
    window.resetAllFilters = resetAllFilters;
}

function positionFilterModal() {
    const modal = document.getElementById('floating-filter-modal');
    const anchor = document.getElementById('btn-open-filter');
    if (!modal || !anchor) return;

    const margin = 8;
    const anchorRect = anchor.getBoundingClientRect();
    const modalRect = modal.getBoundingClientRect();
    const top = Math.min(Math.max(margin, anchorRect.bottom + margin), Math.max(margin, window.innerHeight - 180));
    const availableHeight = Math.max(0, window.innerHeight - top - margin);
    const maxHeight = Math.min(window.innerHeight * 0.7, availableHeight);
    const left = Math.min(
        Math.max(margin, anchorRect.right - modalRect.width),
        Math.max(margin, window.innerWidth - modalRect.width - margin),
    );

    currentX = 0;
    currentY = 0;
    initialX = 0;
    initialY = 0;
    xOffset = 0;
    yOffset = 0;
    modal.style.top = `${Math.round(top)}px`;
    modal.style.left = `${Math.round(left)}px`;
    modal.style.right = 'auto';
    modal.style.bottom = 'auto';
    modal.style.maxHeight = `${Math.round(maxHeight)}px`;
    modal.style.transform = 'none';
}

function sleep(ms) {
    return new Promise(resolve => setTimeout(resolve, ms));
}

async function ensureBooksReady(timeoutMs = 5000) {
    const started = Date.now();
    while (Date.now() - started < timeoutMs) {
        if (!state.isLoading) {
            return;
        }
        await sleep(60);
    }
}

async function ensureFilterDataLoaded() {
    if (genresData.length === 0 || tagsData.length === 0) {
        await loadGenresAndTagsData();
    }
}

function getCurrentLibraryIdForFilterOptions() {
    // Option scope belongs to the selected category, never the last detail view
    // or the separate "search tags in all libraries" preference.
    return state.currentLibraryId || 'all';
}

export function refreshFilterCategory() {
    syncReadFilterUI();
    updateActiveFilterBar();
    genresData = [];
    tagsData = [];
    const modal = document.getElementById('floating-filter-modal');
    if (modal && modal.style.display !== 'none') {
        loadGenresAndTagsData();
    }
}

function getScopedLibraryIdForTagFilter() {
    if (state.tagFilterSearchInAll) {
        return 'all';
    }

    const categoryId = getCurrentLibraryIdForFilterOptions();
    // Home/plugin/profile/collection views cannot render filtered book lists.
    // Preserve real library, favorites and history scopes; otherwise search all.
    return /^(?:[1-9]\d*|all|favorite|history)$/.test(String(categoryId))
        ? categoryId
        : 'all';
}

export function setMetadataFilterState({ genres = [], tags = [] } = {}) {
    selectedGenres = new Set(genres.map(normalizeMetadataToken).filter(Boolean));
    selectedTags = new Set(tags.map(normalizeMetadataToken).filter(Boolean));
    state.filterGenres = Array.from(selectedGenres);
    state.filterTags = Array.from(selectedTags);
}

async function prepareTargetCategoryForQuickFilter(metadataFilters = null, { reload = false } = {}) {
    const targetCategoryId = getScopedLibraryIdForTagFilter();
    const shouldSwitchCategory = reload || String(state.currentLibraryId) !== String(targetCategoryId);
    if (shouldSwitchCategory && typeof window.selectCategory === 'function') {
        // The quick-filter history entry is created by leaveDetailForQuickFilter.
        // Do not add a second category entry or Back would stop there instead of
        // returning to the detail page.
        await window.selectCategory(targetCategoryId, true, metadataFilters ? { metadataFilters } : {});
        if (!metadataFilters) await ensureBooksReady();
        return true;
    }

    // 이미 그리드 카테고리라면 로딩이 완료될 때까지 대기
    if (!metadataFilters) await ensureBooksReady();
    return false;
}

async function applySingleFilter(type, value, options = {}) {
    const normalizedValue = normalizeMetadataToken(value);
    if (!normalizedValue) return;

    // 상세 화면의 빠른 태그/장르 검색은 하나의 검색 조건으로 동작한다.
    // 일반 필터 모달의 다중 선택 동작은 그대로 유지한다.
    const filters = {
        genres: options.replace ? [] : Array.from(selectedGenres),
        tags: options.replace ? [] : Array.from(selectedTags),
    };
    filters[type === 'genre' ? 'genres' : 'tags'].push(normalizedValue);
    // 상세검색이 켜져 있으면 목록·합계는 상세검색 조건으로만 요청된다(filterBooks). 빠른 검색은 그 장르·태그 하나로
    // 찾는 것이므로 상세검색을 끝내고 목록을 다시 연다(카테고리를 옮길 때와 같은 길). 상세검색 결과로는 뒤로 가기로 돌아간다.
    // 전에는 상세검색이 'all'에서 열려 카테고리를 옮기지 않았고, 고른 장르가 필터 바에만 보이고 요청에는 실리지 않았다.
    const leaveAdvancedSearch = Boolean(options.replace && state.advancedSearch);
    const categoryLoaded = await prepareTargetCategoryForQuickFilter(filters, { reload: leaveAdvancedSearch });
    setMetadataFilterState(filters);

    // 현재 탭을 맞춰 두면 사용자가 필터 모달을 열 때 선택 상태를 직관적으로 확인 가능
    currentTab = type === 'genre' ? 'genres' : 'tags';

    renderChips();
    renderSelectedChips();

    if (!categoryLoaded && typeof window.filterBooks === 'function') {
        window.filterBooks();
    }
    
    updateActiveFilterBar();
    // Facet options are presentation data, not a prerequisite for results.
    // Do not delay the filtered list behind two additional network requests.
    await ensureFilterDataLoaded();
}

export async function selectGenreFilter(genreName) {
    await applySingleFilter('genre', genreName);
}

export async function selectTagFilter(tagName) {
    await applySingleFilter('tag', tagName);
}

export async function quickFilterByGenre(genreName) {
    await leaveDetailForQuickFilter();
    await applySingleFilter('genre', genreName, { replace: true });
}

export async function quickFilterByTag(tagName) {
    await leaveDetailForQuickFilter();
    await applySingleFilter('tag', tagName, { replace: true });
}

// 상세 화면에서 필터를 누르면 현재 상세 엔트리를 브라우저 히스토리에
// 남긴 채 목록 엔트리를 새로 쌓는다. 따라서 모바일 뒤로가기가 이전 상세로
// 돌아오고, 목록으로 이동할 때는 기존 태그/장르 선택을 비운다.
async function leaveDetailForQuickFilter() {
    const current = history.state;
    if (current?.view === 'detail') {
        // The result route must describe the target list, not the Home/plugin
        // screen from which this detail was opened. Keep that detail entry for Back.
        const libraryId = getScopedLibraryIdForTagFilter();
        const type = current.type || state.currentLibraryType || 'general';
        const params = new URLSearchParams({ library: String(libraryId), type: String(type) });
        try {
            history.pushState(
                { view: 'list', type, libraryId, scrollTop: current.returnState?.scrollTop || 0 },
                '',
                `${window.location.pathname}${window.location.search}#${params.toString()}`,
            );
        } catch (error) {
            console.warn('[Filter] 상세→목록 히스토리 저장 실패:', error);
        }
    }
    if (typeof window.goBackToList === 'function') window.goBackToList(false);
}

// Close the surface only; retain the existing filter/navigation state policy.
// 창 안에 키보드 초점이 있으면(적용·닫기·Esc) 창을 연 단추로 돌려준다. 숨기기만 하면 초점이 문서(body)로 빠져 다음 Tab이
// 처음부터 시작했다. 초점이 창 밖이면(카테고리 이동·바깥 클릭) 그대로 둔다. 연 단추가 숨어 있으면(다른 보기로 바뀌며 닫힘) 브라우저가 초점을 주지 않는다.
export function closeFilterModal() {
    const modal = document.getElementById('floating-filter-modal');
    const focusInside = !!modal && modal.style.display !== 'none' && modal.contains(document.activeElement);
    if (modal) modal.style.display = 'none';
    activeDrag = false;
    if (!focusInside) return;
    document.getElementById('btn-open-filter')?.focus();
}

// 모달 토글
export function toggleFilterModal() {
    const modal = document.getElementById('floating-filter-modal');
    if (!modal) return;
    
    if (modal.style.display === 'none') {
        modal.style.display = 'flex';
        syncReadFilterUI();
        syncSelectionFromAdvancedSearch();
        positionFilterModal();
        // 카테고리/스코프 변경 시 stale 데이터가 남지 않도록 모달 오픈마다 재조회
        loadGenresAndTagsData();
    } else {
        closeFilterModal();
    }
}

// 상세검색이 켜져 있으면 장르·태그의 포함 조건은 상세검색(state.advancedSearch)에 있다. 상세검색을 적용하면 이동하면서
// 필터 창의 선택이 비워지므로, 열 때 그 값으로 선택과 연결 방식을 맞춘다. 전에는 빈 선택으로 '필터 적용'을 누르면
// 상세검색에서 포함한 장르·태그가 사라졌다.
function syncSelectionFromAdvancedSearch() {
    const advanced = state.advancedSearch;
    if (!advanced) return;
    const values = list => (Array.isArray(list) ? list : []).map(normalizeMetadataToken).filter(Boolean);
    selectedGenres = new Set(values(advanced.genre));
    selectedTags = new Set(values(advanced.tags));
    const mode = document.getElementById('genre-tag-filter-mode');
    if (mode) mode.value = advanced.genre_mode === 'or' ? 'or' : 'and';
    renderSelectedChips();
}

// 필터 창에서 고른 장르·태그는 상세검색의 포함 조건이 된다. 같은 값이 상세검색의 제외 목록에 있으면 뺀다
// (마지막 선택이 이긴다). 전에는 둘 다 남아 '장르: SF'와 '장르 제외: SF' 칩이 함께 보이고 서버는 제외를 따랐다.
function mergeIntoAdvancedSearch(advanced) {
    const genres = Array.from(selectedGenres);
    const tags = Array.from(selectedTags);
    const key = value => normalizeMetadataToken(value).toLocaleLowerCase();
    const without = (list, picked) => {
        const keys = new Set(picked.map(key));
        return (Array.isArray(list) ? list : []).filter(value => !keys.has(key(value)));
    };
    return {
        ...advanced,
        genre: genres,
        tags,
        exclude_genre: without(advanced.exclude_genre, genres),
        exclude_tags: without(advanced.exclude_tags, tags),
        genre_mode: state.filterMode,
        tags_mode: state.filterMode,
    };
}

let filterDataRequestId = 0;

// 장르 및 태그 데이터 로드
export async function loadGenresAndTagsData() {
    const requestId = ++filterDataRequestId;
    const libraryId = getCurrentLibraryIdForFilterOptions();
    const dbType = state.currentLibraryType || 'general';
    const sectionId = state.currentLibrarySectionId;
    const isCurrent = () => requestId === filterDataRequestId &&
        String(libraryId) === String(getCurrentLibraryIdForFilterOptions()) &&
        dbType === (state.currentLibraryType || 'general') && sectionId === state.currentLibrarySectionId;
    // Do not keep the previous library/account's chips visible during refresh.
    genresData = [];
    tagsData = [];
    renderChips();
    const scope = sectionId == null ? '' : `&section_id=${encodeURIComponent(sectionId)}`;
    const genresUrl = `/api/media/genres?type=${dbType}&library_id=${libraryId}${scope}`;
    const tagsUrl = `/api/media/tags?type=${dbType}&library_id=${libraryId}${scope}`;

    try {
        const [genresHttp, tagsHttp] = await Promise.all([
            fetch(genresUrl),
            fetch(tagsUrl),
        ]);

        let genresRes = {};
        let tagsRes = {};
        try {
            genresRes = await genresHttp.json();
        } catch (e) {}
        try {
            tagsRes = await tagsHttp.json();
        } catch (e) {}

        if (!isCurrent()) return;

        if (genresRes.success) {
            genresData = Array.from(new Set((genresRes.genres || []).map(normalizeMetadataToken).filter(Boolean)));
        } else {
            genresData = [];
        }
        if (tagsRes.success) {
            tagsData = Array.from(new Set((tagsRes.tags || []).map(normalizeMetadataToken).filter(Boolean)));
        } else {
            tagsData = [];
        }

        renderChips();
        renderSelectedChips();
    } catch (err) {
        if (!isCurrent()) return;
        genresData = [];
        tagsData = [];
        renderChips();
        console.error("[Filter] 장르 및 태그 목록 로드 실패:", err);
    }
}

// 탭 스위치
function switchFilterTab(tabName) {
    currentTab = tabName;
    
    const tabGenres = document.getElementById('tab-genres');
    const tabTags = document.getElementById('tab-tags');
    
    if (tabName === 'genres') {
        tabGenres.classList.add('active');
        tabTags.classList.remove('active');
    } else {
        tabTags.classList.add('active');
        tabGenres.classList.remove('active');
    }
    
    // 검색창 초기화 및 칩 렌더링
    document.getElementById('filter-search-input').value = '';
    renderChips();
}

// 실시간 검색 매칭
function onFilterSearchChange() {
    renderChips();
}

// 칩 렌더링
function renderChips() {
    const wrapper = document.getElementById('filter-chips-wrapper');
    const searchVal = document.getElementById('filter-search-input').value.trim().toLowerCase();
    
    if (!wrapper) return;
    // 다시 그려도 초점은 그 칩에 남는다(Enter·Space로 고른 뒤, 언어를 바꾼 뒤).
    const focusedValue = wrapper.contains(document.activeElement) ? document.activeElement.dataset.value : undefined;
    wrapper.innerHTML = '';

    const list = currentTab === 'genres' ? genresData : tagsData;
    const selectedSet = currentTab === 'genres' ? selectedGenres : selectedTags;

    // 검색어 매칭 필터링
    const filteredList = list.filter(item => item.toLowerCase().includes(searchVal));

    if (filteredList.length === 0) {
        const noResultText = tr('filter.no_results', '검색 결과가 없습니다.');
        wrapper.innerHTML = `<span style="font-size: 0.8rem; color: var(--app-text-muted); margin: 1rem auto;">${escapeHtml(noResultText)}</span>`;
        return;
    }

    filteredList.forEach(item => {
        // 키보드로도 고르도록 단추로 그리고, 골랐는지는 aria-pressed로 알린다.
        const chip = document.createElement('button');
        chip.type = 'button';
        chip.className = `filter-chip-item ${selectedSet.has(item) ? 'active' : ''}`;
        chip.setAttribute('aria-pressed', String(selectedSet.has(item)));
        chip.dataset.value = item;
        chip.textContent = item;
        chip.addEventListener('click', () => {
            toggleChipSelection(item);
        });
        wrapper.appendChild(chip);
    });
    if (focusedValue !== undefined) [...wrapper.children].find(chip => chip.dataset.value === focusedValue)?.focus();
}

// 칩 선택/해제 토글
function toggleChipSelection(item) {
    const normalizedItem = normalizeMetadataToken(item);
    if (!normalizedItem) return;

    const selectedSet = currentTab === 'genres' ? selectedGenres : selectedTags;
    if (selectedSet.has(normalizedItem)) {
        selectedSet.delete(normalizedItem);
    } else {
        selectedSet.add(normalizedItem);
    }
    renderChips();
    renderSelectedChips();
}

// 선택된 칩 레이아웃 업데이트
function renderSelectedChips() {
    const container = document.getElementById('selected-chips-container');
    if (!container) return;

    // 뺀 칩에 있던 초점은 그 자리의 다음 칩으로, 남은 칩이 없으면 검색칸으로 간다.
    const focusedIndex = [...container.children].indexOf(document.activeElement);
    const restoreFocus = () => {
        if (focusedIndex < 0) return;
        const chips = container.children;
        (chips[Math.min(focusedIndex, chips.length - 1)] || document.getElementById('filter-search-input'))?.focus();
    };
    container.innerHTML = '';
    
    if (selectedGenres.size === 0 && selectedTags.size === 0) {
        container.style.display = 'none';
        restoreFocus();
        return;
    }

    container.style.display = 'flex';

    selectedGenres.forEach(genre => {
        const chip = createSelectedChipElement('genres', genre);
        container.appendChild(chip);
    });

    selectedTags.forEach(tag => {
        const chip = createSelectedChipElement('tags', tag);
        container.appendChild(chip);
    });
    restoreFocus();
}

function createSelectedChipElement(type, value) {
    const isGenre = type === 'genres';
    const text = isGenre ? tr('filter.selected_genre', '[장르] {value}', { value }) : tr('filter.selected_tag', '[태그] {value}', { value });
    const chip = document.createElement('button');
    chip.type = 'button';
    chip.className = 'filter-chip-selected';
    chip.title = text;
    chip.setAttribute('aria-label', isGenre ? tr('filter.remove_genre', '장르 {value} 빼기', { value }) : tr('filter.remove_tag', '태그 {value} 빼기', { value }));
    chip.innerHTML = `<span>${escapeHtml(text)}</span> <i aria-hidden="true" class="fa-solid fa-xmark" style="font-size: 0.7rem;"></i>`;
    chip.addEventListener('click', () => {
        if (type === 'genres') {
            selectedGenres.delete(value);
        } else {
            selectedTags.delete(value);
        }
        renderChips();
        renderSelectedChips();
    });
    return chip;
}

// 필터 적용
export async function applyFilters() {
    state.filterMode = document.getElementById('genre-tag-filter-mode')?.value || 'and';
    if (state.advancedSearch) state.advancedSearch = mergeIntoAdvancedSearch(state.advancedSearch);
    // 선택된 필터 값을 state 객체에 보관하여 도서 검색과 결합할 수 있도록 전달
    const filters = { genres: Array.from(selectedGenres), tags: Array.from(selectedTags) };
    const categoryLoaded = await prepareTargetCategoryForQuickFilter(filters);
    setMetadataFilterState(filters);

    // 필터링 적용을 위해 기존의 도서 검색/렌더링 호출
    if (!categoryLoaded && typeof window.filterBooks === 'function') {
        window.filterBooks();
    }
    
    // 알림 바 UI 업데이트
    updateActiveFilterBar();

    // Navigation may already have closed the surface; never toggle it back open.
    closeFilterModal();
}

// 필터 전체 초기화
export function resetAllFilters() {
    storeReadFilter('');
    syncReadFilterUI();
    clearFilterState();
    // 필터 창은 상세검색의 포함 장르·태그를 선택으로 보여 준다. 초기화하면 그것도 비운다. 제외 조건은 필터 창에 보이지
    // 않으므로 그대로 둔다(filterBooks가 기록과 상세검색 칩을 갱신한다).
    if (state.advancedSearch) state.advancedSearch = {...state.advancedSearch, genre: [], tags: []};
    
    document.getElementById('filter-search-input').value = '';
    renderChips();
    renderSelectedChips();

    // 필터링 갱신 호출
    if (typeof window.filterBooks === 'function') {
        window.filterBooks();
    }
    
    // 알림 바 UI 업데이트 (숨김 처리)
    updateActiveFilterBar();
}

export function clearFilterState({ render = true } = {}) {
    selectedGenres.clear();
    selectedTags.clear();
    state.filterGenres = [];
    state.filterTags = [];
    if (!render) return;
    const input = document.getElementById('filter-search-input');
    if (input) input.value = '';
    renderChips();
    renderSelectedChips();
    updateActiveFilterBar();
}

// 드래그 앤 드롭 자유 이동
function dragStart(e) {
    const modal = document.getElementById('floating-filter-modal');
    if (e.target.closest('.filter-modal-header-actions')) return; // 닫기/초기화 버튼 클릭 시 드래그 방지

    initialX = e.clientX - xOffset;
    initialY = e.clientY - yOffset;

    if (e.target === document.getElementById('filter-modal-header') || e.target.parentNode === document.getElementById('filter-modal-header')) {
        activeDrag = true;
    }
}

function dragEnd(e) {
    initialX = currentX;
    initialY = currentY;
    activeDrag = false;
}

function drag(e) {
    if (activeDrag) {
        e.preventDefault();
        
        currentX = e.clientX - initialX;
        currentY = e.clientY - initialY;

        xOffset = currentX;
        yOffset = currentY;

        setTranslate(currentX, currentY, document.getElementById('floating-filter-modal'));
    }
}

function setTranslate(xPos, yPos, el) {
    el.style.transform = "translate3d(" + xPos + "px, " + yPos + "px, 0)";
}

if (!document.body.dataset.activeFilterRemoveDelegated) {
    document.body.dataset.activeFilterRemoveDelegated = '1';
    document.addEventListener('click', (event) => {
        const removeButton = event.target.closest('[data-role="active-filter-remove"]');
        if (!removeButton) return;

        event.preventDefault();
        event.stopPropagation();
        removeActiveFilterItem(removeButton.dataset.filterType, removeButton.dataset.filterValue || '');
    });
}

// 기존 사이드바 필터 토글 호환용 스텁 함수
export function updateSidebarFilterActiveStates() {}

// 모듈이 직접 import되는 경로에서도 전역 함수가 필요하므로 안전 바인딩
window.selectGenreFilter = selectGenreFilter;
window.selectTagFilter = selectTagFilter;
window.quickFilterByGenre = quickFilterByGenre;
window.quickFilterByTag = quickFilterByTag;
window.clearMetadataFilters = () => clearFilterState();

// 필터 활성 알림 바 동적 렌더링
export function updateActiveFilterBar() {
    const bar = document.getElementById('active-filter-bar');
    const badgeContainer = document.getElementById('active-filter-badges');
    if (!bar || !badgeContainer) return;

    const readFilter = state.currentLibraryType === 'video' ? '' : (state.readFilter || '');
    // 목록이 요청한 값(적용한 값)을 그린다. 필터 창에서 고르고 아직 적용하지 않은 값은 넣지 않는다.
    const genres = appliedValues(state.filterGenres);
    const tags = appliedValues(state.filterTags);
    const totalFilters = genres.length + tags.length + (readFilter ? 1 : 0);
    // 푼 필터의 '×'에 있던 초점은 그 자리의 다음 '×'로, 남은 필터가 없으면 필터 단추로 간다.
    const removeButtons = () => [...badgeContainer.querySelectorAll('[data-role="active-filter-remove"]')];
    const focusedIndex = removeButtons().indexOf(document.activeElement);
    if (totalFilters === 0) {
        bar.style.display = 'none';
        badgeContainer.innerHTML = '';
        if (focusedIndex >= 0) document.getElementById('btn-open-filter')?.focus();
        return;
    }

    // '×'는 키보드로도 누르는 단추이고, 무엇을 푸는지 이름을 단다.
    const remove = (type, value, label) => `<button type="button" class="filter-remove-btn" data-role="active-filter-remove" data-filter-type="${type}"${value === null ? '' : ` data-filter-value="${escapeHtml(value)}"`} aria-label="${escapeHtml(tr('filter.remove_filter', '{value} 필터 해제', { value: label }))}"><i aria-hidden="true" class="fa-solid fa-xmark"></i></button>`;
    let html = '';
    if (readFilter) {
        const readLabel = readFilter === 'only_read' ? tr('filter.read_only', '읽은 도서만') : tr('filter.read_exclude', '읽은 도서 제외');
        html += `<span class="active-filter-item"><i aria-hidden="true" class="fa-solid fa-book-open"></i> ${escapeHtml(readLabel)}${remove('read', null, readLabel)}</span>`;
    }
    genres.forEach(genre => {
        html += `<span class="active-filter-item">
            <i aria-hidden="true" class="fa-solid fa-list-ul"></i> ${escapeHtml(genre)}
            ${remove('genre', genre, genre)}
        </span>`;
    });
    tags.forEach(tag => {
        html += `<span class="active-filter-item">
            <i aria-hidden="true" class="fa-solid fa-tag"></i> ${escapeHtml(tag)}
            ${remove('tag', tag, tag)}
        </span>`;
    });

    badgeContainer.innerHTML = html;
    bar.style.display = 'flex';
    if (focusedIndex >= 0) {
        const buttons = removeButtons();
        buttons[Math.min(focusedIndex, buttons.length - 1)]?.focus();
    }
}

function appliedValues(list) {
    return (Array.isArray(list) ? list : []).map(normalizeMetadataToken).filter(Boolean);
}

// 알림 바의 '×'는 적용한 값에서 그 하나만 빼고 다시 적용한다(연결 방식도 적용한 값).
// 필터 창에서 고르고 적용하지 않은 값은 버린다. 전에는 그 값이 함께 적용됐다.
export function removeActiveFilterItem(type, value) {
    if (type === 'read') return setReadFilter('');
    selectedGenres = new Set(appliedValues(state.filterGenres));
    selectedTags = new Set(appliedValues(state.filterTags));
    const key = normalizeMetadataToken(value);
    if (type === 'genre') {
        selectedGenres.delete(key);
    } else if (type === 'tag') {
        selectedTags.delete(key);
    }
    const mode = document.getElementById('genre-tag-filter-mode');
    if (mode) mode.value = state.filterMode === 'or' ? 'or' : 'and';
    renderChips();
    renderSelectedChips();
    return applyFilters();
}
window.removeActiveFilterItem = removeActiveFilterItem;

function storeReadFilter(value) {
    state.readFilter = ['exclude_read', 'only_read'].includes(value) ? value : '';
    try {
        if (state.readFilter) localStorage.setItem('library_read_filter', state.readFilter);
        else localStorage.removeItem('library_read_filter');
    } catch {}
}

function syncReadFilterUI() {
    const section = document.getElementById('filter-read-state');
    if (section) section.hidden = state.currentLibraryType === 'video';
    document.querySelectorAll('.filter-read-option').forEach(button => {
        const active = (button.dataset.readFilter || '') === (state.readFilter || '');
        button.classList.toggle('active', active);
        button.setAttribute('aria-pressed', String(active));
    });
}

export async function setReadFilter(value) {
    storeReadFilter(value);
    syncReadFilterUI();
    updateActiveFilterBar();
    // Keep the quick genre/tag filter's scope and draft selections untouched.
    const detail = document.getElementById('book-detail-view');
    if (detail && detail.style.display !== 'none' && state.detailSeriesName) leaveDetailForQuickFilter();
    if (['home', 'history'].includes(String(state.currentLibraryId))) {
        await window.selectCategory?.('all', false);
    }
    window.filterBooks?.();
}
window.setReadFilter = setReadFilter;
window.updateActiveFilterBar = updateActiveFilterBar;
