function getSystemCategoryLabel(id) {
  if (!window.i18n || typeof window.i18n.t !== 'function') return String(id || '');
  if (id === 'home') return window.i18n.t('header.title') || '도서 보관함';
  if (id === 'history') return window.i18n.t('category.history') || '최근 읽은 도서';
  if (id === 'favorite') return window.i18n.t('category.favorite') || '즐겨찾기';
  if (id === 'plugins') return window.i18n.t('category.plugins') || '플러그인 데스크';
  if (id === 'all') return window.i18n.t('category.all') || '전체 도서 목록';
  if (id === 'settings') return window.i18n.t('sidebar.settings') || '환경설정';
  if (id === 'stats') return window.i18n.t('sidebar.statistics') || '통계';
  if (id === 'top100_comics') return window.i18n.t('top100.comics_title', {}, '만화 TOP 100') || '만화 TOP 100';
  if (id === 'top100_novel') return window.i18n.t('top100.novel_title', {}, '소설 TOP 100') || '소설 TOP 100';
  return String(id || '');
}

export function updateCurrentCategoryIndicator(id, activeItem = null) {
  const indicator = document.getElementById('current-category-indicator');

  const targetId = String(id || '');
  const resolvedItem = activeItem || Array.from(document.querySelectorAll('#sidebar-categories .menu-item'))
    // Group IDs and library/category IDs come from separate tables and can
    // overlap. Group headers have data-id too, so match only category IDs.
    .find(item => String(item.getAttribute('data-category-id') || '') === targetId);
  document.querySelectorAll('#sidebar-categories .menu-item').forEach(item => {
    item.classList.toggle('active', item === resolvedItem);
  });
  if (!indicator) return;

  let label = '';
  if (resolvedItem && (resolvedItem.dataset.name || resolvedItem.getAttribute('data-name'))) {
    label = String(resolvedItem.dataset.name || resolvedItem.getAttribute('data-name') || '').trim();
  }
  if (!label && ['home', 'history', 'favorite', 'plugins', 'all', 'settings', 'stats', 'top100_comics', 'top100_novel'].includes(targetId)) {
    label = getSystemCategoryLabel(targetId);
  }
  if (!label && resolvedItem) {
    label = String(resolvedItem.textContent || '').replace(/\s+/g, ' ').trim();
  }
  if (!label) label = targetId;

  indicator.textContent = label;
  indicator.title = label;
}
