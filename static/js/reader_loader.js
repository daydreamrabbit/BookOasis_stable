// Preserve the public viewer API without loading the reader engines on the home screen.
import { describeLoadFailure, lazyModule } from './utils/lazy_module.js';
export const loadViewer = lazyModule(async () => {
  const [viewer] = await Promise.all([import('./viewer.js'), import('./viewer/viewer_padding.js')]);
  viewer.initKeyboardListener();
  return viewer;
});
const invoke = (name, args) => {
  const viewer = loadViewer.peek();
  return viewer ? viewer[name](...args) : loadViewer().then(module => module[name](...args));
};
let openingGeneration = 0;

// 언어 팩 문구. 사전을 아직 못 읽었으면(키가 그대로 오면) 한국어 기본 문구를 쓴다.
function feedbackText(key, fallback, vars = {}) {
  const text = window.i18n?.t?.(key, vars);
  if (text && text !== key) return text;
  return String(fallback).replace(/\{(\w+)\}/g, (match, name) => (name in vars ? vars[name] : match));
}

function reportOpenFailure(error) {
  console.error('[Viewer] open failed:', error);
  const reason = describeLoadFailure(error);
  const message = reason
    ? feedbackText('common.viewer_open_failed_cause', '뷰어를 열지 못했습니다. 페이지를 새로 고친 뒤 다시 시도해 주세요. (원인: {reason})', { reason })
    : feedbackText('common.viewer_open_failed', '뷰어를 열지 못했습니다. 페이지를 새로 고친 뒤 다시 시도해 주세요.');
  window.showToast?.(message, 'error');
}

// 뷰어 모듈은 불러왔지만 여는 중에 오류가 나면(동기 예외·거부된 Promise) 원인을 알린다.
function invokeOpenReader(viewer, args) {
  try {
    const result = viewer.openReader(...args);
    if (result && typeof result.then === 'function') {
      return result.catch(reportOpenFailure);
    }
    return result;
  } catch (error) {
    reportOpenFailure(error);
    return undefined;
  }
}

export const openReader = (...args) => {
  const generation = ++openingGeneration;
  const viewer = loadViewer.peek();
  if (viewer) return invokeOpenReader(viewer, args);
  return loadViewer().then(module => {
    if (generation === openingGeneration) return invokeOpenReader(module, args);
  }).catch(() => {
    // lazyModule이 모듈을 불러오지 못한 원인을 이미 기록하고 알렸다.
    return undefined;
  });
};
export const toggleFullscreenViewer = (...args) => invoke('toggleFullscreenViewer', args);
export const setComicFitMode = (...args) => invoke('setComicFitMode', args);
export const changeFontSize = (...args) => invoke('changeFontSize', args);
export const toggleReaderTheme = (...args) => invoke('toggleReaderTheme', args);
export const nextComicPage = (...args) => invoke('nextComicPage', args);
export const nextPage = (...args) => invoke('nextPage', args);
export const prevComicPage = (...args) => invoke('prevComicPage', args);
export const nextPdfPage = (...args) => invoke('nextPdfPage', args);
export const prevPdfPage = (...args) => invoke('prevPdfPage', args);
export const epubPrevPage = (...args) => invoke('epubPrevPage', args);
export const epubNextPage = (...args) => invoke('epubNextPage', args);
export const prevTxtPage = (...args) => invoke('prevTxtPage', args);
export const nextTxtPage = (...args) => invoke('nextTxtPage', args);
export const initKeyboardListener = () => loadViewer.peek()?.initKeyboardListener();
export const closeMediaViewer = (...args) => {
  ++openingGeneration;
  return loadViewer.peek()?.closeMediaViewer(...args);
};
export function flushProgress(...args) {
  if (!loadViewer.peek()) return Promise.resolve(null);
  return import('./viewer_progress.js').then(module => module.flushProgress(...args));
}
