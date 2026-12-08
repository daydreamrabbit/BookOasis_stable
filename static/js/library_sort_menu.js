// Keep the existing sort choices and add metadata score sorting, without
// replacing the custom search/filter state or introducing upstream read filters.
import { bindFloatingMenuOutsideClose, enableMenuKeyboard, hideFloatingMenu, isFloatingMenuOpen, positionMenuAtElement } from './context_menu_manager.js';
import { state } from './state.js';

export const SORT_OPTIONS = [
  { value: 'asc', key: 'book_list.sort_asc', icon: 'fa-sort-alpha-down' },
  { value: 'desc', key: 'book_list.sort_desc', icon: 'fa-sort-alpha-up' },
  { value: 'date_desc', key: 'book_list.sort_date_desc', icon: 'fa-sort-numeric-down-alt' },
  { value: 'date_asc', key: 'book_list.sort_date_asc', icon: 'fa-sort-numeric-up' },
  { value: 'rating_desc', key: 'book_list.sort_rating_desc', icon: 'fa-star' },
  { value: 'rating_asc', key: 'book_list.sort_rating_asc', icon: 'fa-star-half-stroke' },
];

// 정렬 버튼이 메뉴를 연다는 것과 지금 펼쳐져 있는지를 알린다(버튼은 템플릿에 있다).
function markSortToggles(expanded) {
  document.querySelectorAll('[data-role="library-sort-toggle"]').forEach((button) => {
    button.setAttribute('aria-haspopup', 'menu');
    button.setAttribute('aria-expanded', String(expanded));
  });
}
markSortToggles(false);

export function toggleLibrarySortMenu(anchor, { current, onSelect }) {
  let menu = document.getElementById('library-sort-menu');
  if (!menu) {
    menu = document.createElement('div');
    menu.id = 'library-sort-menu';
    menu.className = 'context-menu library-sort-menu';
    menu.style.display = 'none';
    document.body.append(menu);
    bindFloatingMenuOutsideClose(menu, {
      shouldIgnoreEvent: event => !!event.target?.closest?.('[data-role="library-sort-toggle"]'),
    });
    enableMenuKeyboard(menu);
    // 메뉴가 어떤 경로로 닫히든(항목 선택, 바깥 클릭, Escape) 버튼의 펼침 상태를 맞춘다.
    new MutationObserver(() => markSortToggles(isFloatingMenuOpen(menu)))
      .observe(menu, { attributes: true, attributeFilter: ['style'] });
  }
  menu.setAttribute('aria-label', i18n.t('header.sort_title'));
  if (isFloatingMenuOpen(menu)) { hideFloatingMenu(menu); return; }
  const list = document.createElement('ul');
  list.className = 'context-menu-list';
  for (const option of SORT_OPTIONS) {
    // 별점 정렬은 앱의 별점이 있는 일반·성인 서재에서, 관리자가 별점 기능을 켜 두었을 때만 보인다.
    if (option.value.startsWith('rating_') && (!['general','adult'].includes(state.currentLibraryType) || state.ratingsEnabled === false)) continue;
    const item = document.createElement('li');
    item.className = 'context-menu-item';
    item.dataset.sort = option.value;
    item.classList.toggle('active', option.value === current);
    item.setAttribute('role', 'menuitemradio');
    item.setAttribute('aria-checked', String(option.value === current));
    const icon = document.createElement('i');
    icon.className = `fa-solid ${option.icon}`;
    icon.setAttribute('aria-hidden', 'true');
    const label = document.createElement('span');
    label.textContent = option.label || i18n.t(option.key);
    item.append(icon, label);
    item.addEventListener('click', () => {
      hideFloatingMenu(menu);
      if (option.value !== current) onSelect(option.value);
    });
    list.append(item);
  }
  menu.replaceChildren(list);
  positionMenuAtElement(menu, anchor, { zIndex: 20050 });
}
