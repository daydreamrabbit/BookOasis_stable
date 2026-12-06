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
function invokeOpenReader(viewer, args) {
  try {
    const result = viewer.openReader(...args);
    if (result && typeof result.then === 'function') {
      return result.catch((error) => {
        reportOpenFailure(error);
      });
    }
    return result;
  } catch (error) {
    reportOpenFailure(error);
    return undefined;
  }
}

function reportOpenFailure(error) {
  console.error('[Viewer] 열기 실패:', error);
  const reason = describeLoadFailure(error);
  const message = reason ? `뷰어를 열지 못했습니다. 원인: ${reason}` : '뷰어를 열지 못했습니다. 브라우저 콘솔에서 오류를 확인해 주세요.';
  window.showToast?.(message, 'error');
}

export const openReader = (...args) => {
  const generation = ++openingGeneration;
  const viewer = loadViewer.peek();
  if (viewer) return invokeOpenReader(viewer, args);
  return loadViewer().then(module => {
    if (generation === openingGeneration) return invokeOpenReader(module, args);
  }).catch(() => {
    // loadViewer가 구체적인 실패 원인을 기록하고 사용자에게 이미 알렸다.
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
