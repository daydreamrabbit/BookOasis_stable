// chapter_drawer.js - 오디오 챕터(트랙) 드로어 리스트 렌더링/전환 전담
import { escapeHtml } from '../category/kind_options.js';
import { activateFocusTrap, deactivateFocusTrap } from '../utils/focus_trap.js';

const DRAWER_ID = 'audio-chapter-drawer';
const LIST_ID = 'audio-chapter-list';
const TRACK_SELECTOR = '[data-role="audio-chapter-track"]';
// 플레이어 아래 줄의 목차 단추. 서랍 안의 닫기 단추도 같은 data-action을 쓰므로 서랍 밖의 것만 고른다.
const TOGGLE_SELECTOR = '#audio-player-modal [data-action="toggle-chapters"]';

export function createChapterDrawer(deps) {
  const {
    getAudiobookData,
    getCurrentTrackIndex,
    getViewMode,
    openTrack
  } = deps;

  const getDrawer = () => document.getElementById(DRAWER_ID);

  function outsideToggles(drawer) {
    return [...document.querySelectorAll(TOGGLE_SELECTOR)].filter(button => !drawer.contains(button));
  }

  // 목록을 다시 그려도 키보드 초점이 같은 트랙에 남게 한다(재생 중 다음 트랙으로 넘어가면 다시 그린다).
  function renderChapterList() {
    const container = document.getElementById(LIST_ID);
    const audiobookData = getAudiobookData();
    if (!container || !audiobookData || !audiobookData.tracks) return;

    const active = document.activeElement;
    const focusedTrackId = active && container.contains(active) ? active.getAttribute('data-track-id') : null;
    const tracks = audiobookData.tracks;
    const currentTrackIndex = getCurrentTrackIndex();
    container.innerHTML = tracks.map((t, idx) => {
      const isPlaying = idx === currentTrackIndex;
      const activeStyle = isPlaying ? 'background: rgba(56, 189, 248, 0.15); border: 1px solid rgba(56, 189, 248, 0.4); color: #38bdf8;' : 'background: rgba(255,255,255,0.03); border: 1px solid rgba(255,255,255,0.06); color: var(--app-text-primary);';
      const playIcon = isPlaying ? '<i aria-hidden="true" class="fa-solid fa-volume-high" style="color: #38bdf8;"></i>' : `<span style="font-size: 0.8rem; color: var(--app-text-muted);">${t.track_number || (idx + 1)}</span>`;

      // 키보드로 고를 수 있게 단추로 그린다. 지금 재생 중인 트랙은 aria-current로 알린다.
      return `
        <button type="button" data-role="audio-chapter-track" data-track-id="${t.id}"${isPlaying ? ' aria-current="true"' : ''} style="width: 100%; flex-shrink: 0; font: inherit; text-align: left; display: flex; align-items: center; justify-content: space-between; gap: 0.5rem; padding: 0.8rem 1rem; border-radius: 12px; cursor: pointer; transition: all 0.2s; ${activeStyle}">
          <span style="display: flex; align-items: center; gap: 0.9rem; overflow: hidden; min-width: 0;">
            ${playIcon}
            <span style="font-size: 0.9rem; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">${escapeHtml(t.title)}</span>
          </span>
          <span style="font-size: 0.8rem; color: var(--app-text-muted); font-family: monospace; flex-shrink: 0;">${t.time_str || ''}</span>
        </button>
      `;
    }).join('');

    if (focusedTrackId) {
      container.querySelector(`${TRACK_SELECTOR}[data-track-id="${CSS.escape(focusedTrackId)}"]`)?.focus({ preventScroll: true });
    }
  }

  function isChapterDrawerOpen() {
    const drawer = getDrawer();
    return !!drawer && !!drawer.style.transform && drawer.style.transform !== 'translateY(100%)';
  }

  // 목록 안에서만 스크롤한다(scrollIntoView는 overflow: hidden인 플레이어까지 밀어 올린다).
  function revealInList(item) {
    const list = document.getElementById(LIST_ID);
    if (!list || !list.contains(item)) return;
    const top = item.getBoundingClientRect().top - list.getBoundingClientRect().top + list.scrollTop;
    if (top < list.scrollTop) list.scrollTop = top;
    else if (top + item.offsetHeight > list.scrollTop + list.clientHeight) list.scrollTop = top + item.offsetHeight - list.clientHeight;
  }

  // 서랍이 열린 동안 플레이어의 나머지는 inert라 눌리지 않는다(아래 setChapterDrawerOpen). inert 요소는 클릭을 받지 않아
  // 그 자리를 누르면 플레이어 요소 자신이 클릭 대상이 된다. 그때 서랍을 닫는다(서랍을 연 목차 단추의 클릭은 해당하지 않는다).
  let outsideCloseBound = false;
  function bindOutsideClose(drawer) {
    const modal = drawer.closest('#audio-player-modal');
    if (outsideCloseBound || !modal) return;
    outsideCloseBound = true;
    modal.addEventListener('click', (event) => {
      if (event.target === modal && isChapterDrawerOpen()) setChapterDrawerOpen(false);
    });
  }

  // 서랍은 닫혀도 화면 밖으로 밀려날 뿐이다. 닫힌 동안은 inert로 두어 Tab과 화면 낭독기가 닿지 않게 한다.
  // 열린 서랍은 플레이어 아래쪽(재생 단추 줄)을 덮으므로, 플레이어 위에 겹친 대화상자로 다룬다(utils/focus_trap.js):
  // 열면 지금 트랙으로 초점이 가고 나머지는 inert가 되며, Esc나 닫기로 닫으면 목차 단추로 돌아온다.
  // moveFocus: false는 플레이어 자체를 접거나 닫을 때 쓴다(초점은 플레이어를 연 단추로 돌아간다).
  function setChapterDrawerOpen(open, { moveFocus = true } = {}) {
    const drawer = getDrawer();
    if (!drawer) return;
    const wasOpen = isChapterDrawerOpen();
    const toggles = outsideToggles(drawer);
    toggles.forEach(button => button.setAttribute('aria-expanded', String(!!open)));
    if (!open) {
      deactivateFocusTrap(drawer, { restoreFocus: moveFocus });
      drawer.style.transform = 'translateY(100%)';
      drawer.setAttribute('inert', '');
      return;
    }
    drawer.style.transform = 'translateY(0%)';
    drawer.removeAttribute('inert');
    // 서랍은 플레이어가 펼쳐져 있을 때만 보인다(미니바 목록에서 고른 경우 등에는 대화상자로 만들지 않는다).
    if (wasOpen || drawer.closest('#audio-player-modal')?.style.display !== 'block') return;
    bindOutsideClose(drawer);
    const target = drawer.querySelector(`${TRACK_SELECTOR}[aria-current="true"]`)
      || drawer.querySelector(TRACK_SELECTOR)
      || drawer.querySelector('button');
    // 먼저 스크롤 없이 초점을 옮긴다. 아직 화면 밖에서 올라오는 중이라, 보통의 focus()는 플레이어 전체를 밀어 올린다.
    if (target) {
      target.focus({ preventScroll: true });
      revealInList(target);
    }
    activateFocusTrap(drawer, {
      labelledBy: 'audio-chapter-drawer-title',
      initialFocus: target,
      returnFocus: toggles.find(button => button.getClientRects().length > 0),
      onEscape: () => setChapterDrawerOpen(false),
    });
  }

  function toggleAudioChapterDrawer() {
    setChapterDrawerOpen(!isChapterDrawerOpen());
  }

  function selectChapterTrack(trackId) {
    const audiobookData = getAudiobookData();
    if (!audiobookData) return;
    openTrack(trackId, 0, { viewMode: getViewMode() || 'full' });
    // 고르면 서랍을 닫는다. 미니바 목록에서 고른 경우 전에는 숨은 서랍을 열림으로 뒤집어,
    // 다음에 전체 화면을 펼치면 서랍이 열린 채 나왔다.
    setChapterDrawerOpen(false);
  }

  return { renderChapterList, toggleAudioChapterDrawer, selectChapterTrack, setChapterDrawerOpen, isChapterDrawerOpen };
}
