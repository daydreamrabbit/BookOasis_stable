// table_view/mode.js – 제거된 관리자 표 보기 대신 이전 저장 상태를 그리드로 고정한다.
import { state } from '../state.js';

export const LIST_VIEW_MODE_STORAGE_KEY = 'library_list_view_mode';

export function isTableViewAvailable() {
  return false;
}

// 이전 버전에서 저장한 표 보기 선호도도 현재는 그리드로 정리한다.
export function isTableModeActive() {
  return false;
}

export function setListViewMode(_mode) {
  state.listViewMode = 'grid';
  try {
    localStorage.setItem(LIST_VIEW_MODE_STORAGE_KEY, 'grid');
  } catch (e) {}
}

// 남아 있는 이전 템플릿·저장 상태가 표 화면을 다시 켜지 못하게 한다.
export function syncTableModeUi() {
  if (state.listViewMode !== 'grid') setListViewMode('grid');
  const tableBtn = document.getElementById('btn-view-table');
  if (tableBtn) {
    tableBtn.hidden = true;
    tableBtn.classList.remove('active');
  }
  document.getElementById('books-grid-view')?.classList.remove('table-mode');
  return false;
}

if (typeof window !== 'undefined') {
  window.addEventListener('resize', syncTableModeUi, { passive: true });
}
