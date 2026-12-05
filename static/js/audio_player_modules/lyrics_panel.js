// lyrics_panel.js - 음악 모드 가사 패널 (커버 자리를 대신해 보여 준다)
//
// 가사는 서버가 album.yaml → 곡 파일 태그 순으로 찾아 준다(/api/media/audiobooks/<aid>/tracks/<tid>/lyrics).
// 싱크 가사(LRC)면 재생 위치에 맞는 줄을 강조하고 가운데로 스크롤하며, 줄을 누르면 그 시각으로 이동한다.
// 싱크 가사 줄은 단추다. Tab 정지는 한 줄(지금 줄, 없으면 첫 줄)만 두고 위·아래·Home·End로 옮긴다.
// 지금 줄은 aria-current로 알린다. 패널은 '가사' 이름의 그룹이다.
// 가사 텍스트는 파일에서 온 임의 문자열이라 textContent로만 넣는다.

import { scrollBehavior } from '../utils/motion.js';

const LYRICS_OPEN_KEY = 'bookoasis.music.lyrics';

function readOpenPref() {
  try {
    return window.localStorage.getItem(LYRICS_OPEN_KEY) === '1';
  } catch (e) {
    return false;
  }
}

function writeOpenPref(open) {
  try {
    window.localStorage.setItem(LYRICS_OPEN_KEY, open ? '1' : '0');
  } catch (e) {}
}

// 시각 순으로 정렬된 줄 목록에서 time 이하인 마지막 줄 (없으면 -1)
export function findActiveLyricIndex(lines, time) {
  let lo = 0;
  let hi = lines.length - 1;
  let found = -1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (lines[mid].t <= time) {
      found = mid;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return found;
}

const LINE_KEYS = new Set(['ArrowDown', 'ArrowUp', 'Home', 'End']);

// emptyLabel·loadingLabel·label은 글이나, 보일 때마다 부르는 함수다. 함수로 주면 그때의 언어로 쓴다.
export function createLyricsPanel({ onSeek, emptyLabel = '가사가 없습니다', loadingLabel = '가사를 불러오는 중…', label = '가사' }) {
  const cache = new Map(); // trackKey -> Promise<lyrics>
  let isOpen = readOpenPref();
  let currentKey = null;
  let currentLyrics = null;
  let activeIndex = -1;

  const panel = () => document.getElementById('audio-player-lyrics');
  const modal = () => document.getElementById('audio-player-modal');
  const textOf = (value) => (typeof value === 'function' ? value() : value);

  // 패널 이름(언어를 바꾸면 다음에 그릴 때 따라간다)과 줄 사이 키보드 이동. 이동 처리기는 한 번만 단다.
  function describePanel(el) {
    el.setAttribute('role', 'group');
    el.setAttribute('aria-label', textOf(label));
    if (el.dataset.lyricsKeysBound === '1') return;
    el.dataset.lyricsKeysBound = '1';
    el.addEventListener('keydown', (event) => {
      if (!LINE_KEYS.has(event.key) || event.altKey || event.ctrlKey || event.metaKey) return;
      const lines = [...el.querySelectorAll('button.audio-lyrics-line')];
      const current = lines.indexOf(document.activeElement);
      if (!lines.length || current < 0) return;
      event.preventDefault();
      const next = event.key === 'Home' ? 0
        : event.key === 'End' ? lines.length - 1
          : Math.max(0, Math.min(lines.length - 1, current + (event.key === 'ArrowDown' ? 1 : -1)));
      setTabStop(el, lines[next]);
      lines[next].focus();
    });
  }

  function setTabStop(el, line) {
    el.querySelectorAll('button.audio-lyrics-line[tabindex="0"]').forEach((other) => {
      if (other !== line) other.tabIndex = -1;
    });
    if (line) line.tabIndex = 0;
  }

  // 다시 그리면 안에 있던 초점이 사라진다. 그 전에 패널 안에 있었으면 Tab 정지 줄이나 가사 단추로 옮긴다.
  function restoreFocus(el, hadFocus) {
    if (!hadFocus || el.contains(document.activeElement)) return;
    const target = el.querySelector('button.audio-lyrics-line[tabindex="0"]') || document.getElementById('btn-audio-lyrics');
    target?.focus({ preventScroll: true });
  }

  function applyOpenState(isMusic) {
    const open = isMusic && isOpen;
    modal()?.classList.toggle('is-lyrics-open', open);
    const btn = document.getElementById('btn-audio-lyrics');
    if (btn) btn.setAttribute('aria-pressed', open ? 'true' : 'false');
    return open;
  }

  function renderMessage(text) {
    const el = panel();
    if (!el) return;
    const hadFocus = el.contains(document.activeElement);
    el.classList.remove('is-synced');
    el.replaceChildren();
    const p = document.createElement('p');
    p.className = 'audio-lyrics-empty';
    p.textContent = textOf(text);
    el.appendChild(p);
    describePanel(el);
    restoreFocus(el, hadFocus);
  }

  function render(lyrics) {
    const el = panel();
    if (!el) return;
    activeIndex = -1;
    if (!lyrics || !lyrics.lines || lyrics.lines.length === 0) {
      renderMessage(emptyLabel);
      return;
    }
    const hadFocus = el.contains(document.activeElement);
    el.classList.toggle('is-synced', !!lyrics.synced);
    el.replaceChildren(...lyrics.lines.map((line, index) => {
      // 싱크 가사 줄은 그 시각으로 옮기는 단추다. 싱크가 없는 가사는 읽기만 하는 글이다.
      const node = document.createElement(lyrics.synced ? 'button' : 'p');
      node.className = 'audio-lyrics-line';
      node.textContent = line.text || ' ';
      if (lyrics.synced) {
        node.type = 'button';
        node.tabIndex = index === 0 ? 0 : -1;
        node.dataset.index = String(index);
        node.addEventListener('click', () => onSeek && onSeek(line.t));
      }
      return node;
    }));
    el.scrollTop = 0;
    describePanel(el);
    restoreFocus(el, hadFocus);
  }

  function fetchLyrics(meta, track) {
    const key = `${meta.id}:${track.id}`;
    if (!cache.has(key)) {
      cache.set(key, fetch(`/api/media/audiobooks/${meta.id}/tracks/${track.id}/lyrics`)
        .then((res) => res.json())
        .then((data) => (data && data.success ? data : null))
        .catch(() => {
          cache.delete(key);
          return null;
        }));
    }
    return cache.get(key);
  }

  async function show(meta, track) {
    const key = `${meta.id}:${track.id}`;
    currentKey = key;
    currentLyrics = null;
    renderMessage(loadingLabel);
    const lyrics = await fetchLyrics(meta, track);
    if (currentKey !== key) return; // 그사이 곡이 바뀜
    currentLyrics = lyrics;
    render(lyrics);
  }

  let currentMeta = null;
  let currentTrack = null;

  return {
    // 곡이 바뀔 때마다 부른다. 패널이 열려 있을 때만 가사를 불러온다.
    onTrackChange(meta, track) {
      currentMeta = meta;
      currentTrack = track;
      const isMusic = !!(meta && meta.is_music && track);
      currentKey = null;
      currentLyrics = null;
      if (applyOpenState(isMusic)) show(meta, track);
    },
    toggle() {
      isOpen = !isOpen;
      writeOpenPref(isOpen);
      const isMusic = !!(currentMeta && currentMeta.is_music && currentTrack);
      if (applyOpenState(isMusic) && currentKey !== `${currentMeta.id}:${currentTrack.id}`) {
        show(currentMeta, currentTrack);
      }
    },
    // timeupdate마다 부른다. 싱크 가사일 때만 강조/스크롤한다.
    sync(time) {
      if (!isOpen || !currentLyrics || !currentLyrics.synced) return;
      const index = findActiveLyricIndex(currentLyrics.lines, time);
      if (index === activeIndex) return;
      const el = panel();
      if (!el) return;
      const previous = el.querySelector('.audio-lyrics-line.is-active');
      previous?.classList.remove('is-active');
      previous?.removeAttribute('aria-current');
      activeIndex = index;
      if (index < 0) return;
      const line = el.querySelector(`.audio-lyrics-line[data-index="${index}"]`);
      if (!line) return;
      line.classList.add('is-active');
      line.setAttribute('aria-current', 'true');
      // 키보드로 줄을 고르는 동안에는 Tab 정지와 스크롤을 지금 줄로 끌어가지 않는다.
      if (el.contains(document.activeElement)) return;
      setTabStop(el, line);
      el.scrollTo({ top: line.offsetTop - el.clientHeight / 2 + line.clientHeight / 2, behavior: scrollBehavior() });
    }
  };
}
