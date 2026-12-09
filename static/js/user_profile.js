import { buildFallbackCoverUrl, getBookCoverSrc } from './cover_fallback.js';
import {renderActivityCalendar,applyActivityColor,initActivityColors} from './reading_activity.js';
import {initProfileTooltips} from './profile_tooltip.js';
import {state} from './state.js';
import {initProfileLibrary,showProfileLibraryTab,resetProfileLibrary} from './profile_library.js';
import {initProfileMessages,loadProfileMessages} from './profile_messages.js';
import {initProfileCommunity,loadProfileCommunitySettings} from './profile_guestbook.js';
import {renderProfileBio,initProfileBioEditor,resetProfileBioEditor,previewProfileBio,profileBioIsUploading} from './profile_bio.js';
import {pt,profileLocale,formatProfileNumber,translateProfileLabels,onProfileLanguageChange} from './profile_i18n.js';
import {createErrorReference,errorReference,stripErrorReference} from './app_state.js';
import {accentTextColor,mixColors,readableInk} from './utils/readable_ink.js';

const AVATAR_ICONS = {
  oasis: 'fa-solid fa-book-open', moon: 'fa-solid fa-moon', leaf: 'fa-solid fa-leaf',
  wave: 'fa-solid fa-water', star: 'fa-solid fa-star', cat: 'fa-solid fa-cat',
  paw: 'fa-solid fa-paw', spark: 'fa-solid fa-wand-magic-sparkles',
};

let profileData = null;
let selectedAvatar = 'oasis';
let selectedAvatarUrl = '';
let selectedAvatarFile = null;
let previewObjectUrl = '';
let initialized = false;
let profileLoadToken = 0;
let savingProfile = false;
let profileCharts=null;

if(typeof window!=='undefined')window.addEventListener('kiwiki:profile-charts-loaded',event=>{
  profileCharts=event.detail;
  if(profileData?.statistics){renderSummary(profileData.statistics);renderGenreOverview();}
});

if(typeof window!=='undefined')window.addEventListener('kiwiki:activity-color-saved',event=>{
  profileLoadToken++;
  if(profileData?.profile)profileData.profile.activity_color=event.detail.color;
});

export function normalizeProfileAppearance(value={}) {
  const bio=value?.bio??'',banner_url=value?.banner_url??'',accent=value?.accent??'#4f8ef0';
  if(typeof bio!=='string'||bio.length>20000)throw new Error(pt('profile.err_bio_too_long','소개는 20,000자 이하로 입력해 주세요.'));
  if(new TextEncoder().encode(bio).length>60000)throw new Error(pt('profile.err_bio_too_large','소개 내용은 UTF-8 기준 60KB 이하로 입력해 주세요.'));
  if(!/^#[0-9a-f]{6}$/i.test(accent))throw new Error(pt('profile.err_accent','강조색을 확인해 주세요.'));
  if(typeof banner_url!=='string'||banner_url.length>480||/[\s\\]/.test(banner_url))throw new Error(pt('profile.err_banner','배너 이미지 주소를 확인해 주세요.'));
  if(banner_url){
    const parsed=new URL(banner_url,'https://kiwiki.invalid');
    if((!(banner_url.startsWith('/')&&!banner_url.startsWith('//'))&&!banner_url.startsWith('https://'))||parsed.username||parsed.password)throw new Error(pt('profile.err_banner_scheme','https:// 또는 /로 시작하는 이미지 주소를 입력하세요.'));
  }
  return {bio,banner_url,accent};
}

function appearanceInput() {
  return normalizeProfileAppearance({bio:document.getElementById('profile-bio-input').value,
    banner_url:document.getElementById('profile-banner-input').value.trim(),accent:document.getElementById('profile-accent-input').value});
}

function previewAppearance() {
  const preview=document.querySelector('.profile-decoration-preview');
  try { const value=appearanceInput();preview.style.backgroundImage=value.banner_url?`url(${JSON.stringify(value.banner_url)})`:'';preview.style.setProperty('--profile-preview-accent',value.accent); }
  catch { preview.style.backgroundImage=''; }
}

function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>'"]/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;',
  })[char]);
}

function normalizeAvatar(key) {
  return key === 'custom' || Object.prototype.hasOwnProperty.call(AVATAR_ICONS, key) ? key : 'oasis';
}

export function applyAvatar(element, key, avatarUrl = '') {
  if (!element) return;
  const safeKey = normalizeAvatar(key);
  element.dataset.avatar = safeKey;
  if (safeKey === 'custom' && avatarUrl) {
    element.innerHTML = `<img src="${escapeHtml(avatarUrl)}" alt="" aria-hidden="true">`;
  } else {
    const fallbackKey = safeKey === 'custom' ? 'oasis' : safeKey;
    element.dataset.avatar = fallbackKey;
    element.innerHTML = `<i class="${AVATAR_ICONS[fallbackKey]}" aria-hidden="true"></i>`;
  }
}

export function applyProfileToHeader(profile) {
  if (!profile) return;
  applyActivityColor(profile.activity_color);
  initActivityColors();
  document.querySelectorAll('[data-role="account-avatar"]').forEach((el) => applyAvatar(el, profile.avatar, profile.avatar_url));
  const menuAvatar = document.querySelector('#btn-account-menu [data-role="account-avatar"]');
  if (menuAvatar && (profile.avatar !== 'custom' || !profile.avatar_url)) {
    const name = (profile.display_name || profile.username || '').trim();
    const parts = name.split(/\s+/);
    menuAvatar.textContent = (parts.length > 1
      ? parts.slice(0, 2).map(part => Array.from(part)[0]).join('')
      : Array.from(name).slice(0, 2).join('')).toLocaleUpperCase();
  }
  const tooltip = document.getElementById('header-account-tooltip');
  if (tooltip) {
    tooltip.textContent = profile.username ? `@${profile.username}` : '';
    tooltip.hidden = !profile.username;
  }
  const popoverName = document.getElementById('account-popover-display-name');
  const username = document.getElementById('session-username-display');
  if (popoverName) popoverName.textContent = profile.display_name || profile.username || '-';
  if (username) username.textContent = profile.username ? `@${profile.username}` : '-';
}

export async function loadAccountHeaderProfile() {
  const token=profileLoadToken;
  try {
    const response = await fetch('/api/account/profile?compact=1', { cache: 'no-store' });
    const data = await response.json();
    if (!response.ok || !data.success || token!==profileLoadToken) return;
    profileData = {...profileData,...data};
    applyProfileToHeader(data.profile);
  } catch (error) {
    console.error('[UserProfile] 헤더 프로필 조회 실패:', error);
  }
}

function formatDate(value) {
  if (!value) return '';
  const parsed = new Date(String(value).replace(' ', 'T'));
  if (Number.isNaN(parsed.getTime())) return String(value).slice(0, 10);
  return new Intl.DateTimeFormat(profileLocale(), { year: 'numeric', month: 'short', day: 'numeric' }).format(parsed);
}

// 서버가 돌려준 작가 역할('글', '그림')을 화면 언어로 바꾼다.
const STAFF_ROLE_KEYS={'글':['profile.role_writer','글'],'그림':['profile.role_artist','그림']};
function staffRoles(roles=[]){
  return roles.map(role=>STAFF_ROLE_KEYS[role]?pt(...STAFF_ROLE_KEYS[role]):role).join('·');
}

// '기타'로 묶인 나머지 장르(is_other)는 화면 언어 이름을 쓴다.
const overviewName=item=>item.is_other?pt('profile.genre_other','기타'):item.name;

// 서버 실패 응답에서 보여 줄 안내(번호를 뗀 서버 문구, 없으면 기본 문구)와 문의 번호.
function profileFailure(data,fallback){
  const reference=errorReference(data);
  const error=new Error(stripErrorReference(data?.error,reference)||fallback);
  error.reference=reference;
  return error;
}

// 안내 문구와 문의 번호 한 줄을 node에 넣는다. 문구는 textContent로만 넣는다.
function showProfileMessage(node,reason){
  node.textContent=reason?.message||'';
  const line=createErrorReference(reason?.reference);
  if(line)node.append(line);
}


function coverUrl(item) {
  return getBookCoverSrc({
    coverImage: item.cover_image,
    title: item.series_name || item.title,
    format: item.file_format,
    seed: item.id,
  });
}

function renderSummary(statistics) {
  const target = document.getElementById('profile-summary-stats');
  if (!target) return;
  const c=profileCharts;
  const seconds=Number(c?.duration_seconds??statistics.duration_seconds??0);
  const hours=seconds/3600;
  const pages=c?.pages_read??statistics.pages_read??0;
  // [이름, 값, 단위]. 영어처럼 단위를 붙이지 않는 언어는 단위 번역이 빈 문자열이다.
  const items = [
    [pt('profile.stat_titles_read','읽은 작품'),c?.read??'—',pt('profile.unit_titles','작품')],
    [pt('profile.stat_reading_time','독서 시간'),seconds>=3600?Math.round(hours*10)/10:Math.round(seconds/60),seconds>=3600?pt('profile.unit_hours','시간'):pt('profile.unit_minutes','분')],
    [pt('profile.stat_average_rating','평균 별점'),c?.average_rating??'—',''],
    [pt('profile.stat_volumes_completed','완독 도서'),c?.completed_volumes??statistics.completed_books??0,pt('profile.unit_volumes','권')],
    [pt('profile.stat_pages_read','읽은 페이지'),formatProfileNumber(pages),pt('profile.unit_pages','p')],
    [pt('profile.stat_authors_read','읽은 작가'),c?.staff?.length??statistics.author_count??0,pt('profile.unit_people','명')],
  ];
  const milestones=(value,base,label)=>{
    const max=Math.max(base,Math.ceil(value/base)*base),ticks=[.2,.6,1].map(part=>Math.round(max*part));
    const name=pt('profile.milestone_label','{label} 누적',{label});
    return `<div class="profile-summary-milestones" data-profile-tip="${escapeHtml(label)}" data-profile-tip-detail="${escapeHtml(pt('profile.milestone_detail','{value} / {max} 누적',{value,max}))}" tabindex="0"><div>${ticks.map(tick=>`<span>${escapeHtml(formatProfileNumber(tick))}</span>`).join('')}</div><div class="profile-summary-track" role="progressbar" aria-label="${escapeHtml(name)}" aria-valuemin="0" aria-valuemax="${max}" aria-valuenow="${Math.min(max,value)}"><i style="width:${Math.min(100,value/max*100)}%"></i></div></div>`;
  };
  target.setAttribute('aria-label',pt('profile.summary_label','전체 기간 독서 통계 요약'));
  target.innerHTML = [items.slice(0,3),items.slice(3)].map((group,index)=>`<div class="profile-stat-group">${group.map(([label,value,unit])=>`
    <article><strong>${escapeHtml(value)}<small>${escapeHtml(unit)}</small></strong><span>${escapeHtml(label)}</span></article>
  `).join('')}${index===0?milestones(c?.read??0,50,pt('profile.milestone_titles','읽은 작품 수')):milestones(c?.completed_volumes??statistics.completed_books??0,50,pt('profile.milestone_volumes','완독 권수'))}</div>`).join('');
}


function tipAttributes(title,detail){return `data-profile-tip="${escapeHtml(title)}" data-profile-tip-detail="${escapeHtml(detail)}"`;}

// 독서 요약(작품·작가·출판사·장르)만 실패한 응답(200, overview_error·overview_error_id)에서 보여 줄 안내와 문의 번호.
// 서버 안내는 요청할 때의 화면 언어로 번역돼 오므로, 그 뒤 화면 언어를 바꿨으면 화면 언어 문구를 쓴다.
export function overviewFailure(data,currentLang=''){
  if(!data?.overview_error&&!data?.overview_error_id)return null;
  const reference=errorReference({error_id:data.overview_error_id});
  const sameLanguage=!data.requestLang||!currentLang||data.requestLang===currentLang;
  const server=sameLanguage?stripErrorReference(data.overview_error,reference):'';
  return {message:server||pt('profile.overview_failed','독서 통계를 불러오지 못했습니다. 다시 시도해 주세요.'),reference};
}

const currentProfileLang=()=>String(window.i18n?.currentLang||'');

function renderReadingOverview(overview={},failure=null){
  // 실패 안내는 칸마다 글자로만 넣고, 문의 번호 줄은 '많이 읽은 작품' 칸에 한 번만 붙인다
  // (장르 칸은 통계 응답이 오면 다시 그려지므로 번호를 두지 않는다).
  const empty=`<p class="profile-overview-empty">${escapeHtml(failure?failure.message:pt('profile.overview_empty','표시할 독서 기록이 없습니다.'))}</p>`;
  const volumesRead=count=>pt('profile.volumes_read','{count}권 읽음',{count});
  const volumes=count=>escapeHtml(pt('profile.volumes_count','{count}권',{count}));
  const books=document.getElementById('profile-books-overview');
  books.innerHTML=overview.books?.length?overview.books.map((item,index)=>{
    const format=String(item.file_format||'').toUpperCase();
    const detail=[item.publication_year?pt('profile.published_year','{year}년 출간',{year:item.publication_year}):'',format,volumesRead(item.count)].filter(Boolean).join(' · ');
    return `<button type="button" class="profile-poster" data-profile-overview-kind="books" data-profile-overview-index="${index}" ${tipAttributes(item.name,detail)} aria-label="${escapeHtml(item.name)}"><img draggable="false" src="${escapeHtml(coverUrl({...item,series_name:item.name}))}" alt="" loading="lazy" data-fallback-src="${escapeHtml(buildFallbackCoverUrl({title:item.name,format:item.file_format,seed:item.id}))}" onerror="this.onerror=null;this.src=this.dataset.fallbackSrc"></button>`;
  }).join(''):empty;
  const referenceLine=!overview.books?.length&&failure?createErrorReference(failure.reference):null;
  if(referenceLine)books.querySelector('.profile-overview-empty')?.after(referenceLine);
  const staff=document.getElementById('profile-staff-overview');
  staff.innerHTML=overview.staff?.length?overview.staff.map((item,index)=>`<button type="button" class="profile-staff-item" data-profile-overview-kind="staff" data-profile-overview-index="${index}" ${tipAttributes(item.name,`${pt('profile.staff_roles','{roles} 작가',{roles:staffRoles(item.roles||[])})} · ${volumesRead(item.count)}`)}><span class="profile-staff-avatar" aria-hidden="true">${escapeHtml(item.name.slice(0,2))}</span><strong>${escapeHtml(item.name)}</strong><small>${volumes(item.count)}</small></button>`).join(''):empty;
  const publishers=document.getElementById('profile-publishers-overview');
  publishers.innerHTML=overview.publishers?.length?overview.publishers.map((item,index)=>`<button type="button" data-profile-overview-kind="publishers" data-profile-overview-index="${index}" ${tipAttributes(item.name,volumesRead(item.count))}><strong>${escapeHtml(item.name)}</strong><small>${volumes(item.count)}</small></button>`).join(''):empty;
  const colors=['#68b95b','#519dda','#9769ce','#d676a0','#d58964','#b7a64b'];
  const genres=document.getElementById('profile-genre-overview');
  const genreDetail=item=>pt('profile.genre_share','{count}권 · {percent}%',{count:item.count,percent:item.percent});
  genres.innerHTML=overview.genres?.length?`<div class="profile-genre-distribution">${overview.genres.map((item,index)=>`<button type="button" style="flex-grow:${Math.max(1,Number(item.count)||1)};background:${colors[index%colors.length]}" data-profile-overview-kind="genres" data-profile-overview-index="${index}" ${tipAttributes(overviewName(item),genreDetail(item))} aria-label="${escapeHtml(overviewName(item))} ${volumes(item.count)}"></button>`).join('')}</div><div class="profile-genre-entries">${overview.genres.map((item,index)=>`<button type="button" style="--genre-color:${colors[index%colors.length]}" data-profile-overview-kind="genres" data-profile-overview-index="${index}" ${tipAttributes(overviewName(item),genreDetail(item))}><span>${escapeHtml(overviewName(item))}</span><small>${volumes(item.count)}</small></button>`).join('')}</div>`:empty;
}

async function navigateOverview(event,button){
  const kind=button.dataset.profileOverviewKind,index=Number(button.dataset.profileOverviewIndex),item=profileData?.overview?.[kind]?.[index];
  if(!item)return;
  if(item.is_other)return;
  event.preventDefault();
  if(item.db_type&&state.currentLibraryType!==item.db_type){await window.switchLibraryType?.(item.db_type);}
  if(kind==='books'){
    window.openBookDetail?.(event,item.series_name,item.library_id,item.id,item.name);return;
  }
  let field=kind==='publishers'?'publisher':kind==='genres'?'genre':(item.roles?.includes('글')?'author':'cover_artist');
  const advancedSearch={categories:[],[field]:['publisher','genre'].includes(field)?[item.name]:item.name};
  await window.selectCategory?.('all',false,{preserveSearch:true,searchNavigation:true,searchQuery:'',advancedSearch});
}

function renderHeatmap(statistics) {
  const year = Number(statistics.year);
  renderActivityCalendar(document.getElementById('profile-overview-calendar'),year,statistics.daily||[],statistics.today);
}

function renderGenreOverview(){
  const target=document.getElementById('profile-genre-overview');
  const rows=profileCharts?.breakdowns?.genres;if(!target||!rows)return;
  // 칩 글자는 계열 색마다 흰색·짙은 색 중 대비가 큰 쪽(4.5:1 이상)을 쓴다. 보라는 두 글자색 모두 4.5에 못 미쳐 조금 밝혔다.
  const colors=['#68b95b','#29a4e7','#a07ee8','#ed739e','#ee9368'];
  const titles=count=>pt('profile.titles_count','{count}작품',{count});
  target.innerHTML=rows.length?`<div class="profile-genre-entries">${rows.slice(0,5).map((row,i)=>`<div style="--genre-color:${colors[i]};--genre-ink:${readableInk(colors[i])}"><span>${escapeHtml(row.name)}</span><small>${escapeHtml(titles(row.count))}</small></div>`).join('')}</div><div class="profile-genre-distribution">${rows.slice(0,5).map((row,i)=>`<span style="flex:${row.count};background:${colors[i]}" ${tipAttributes(row.name,`${titles(row.count)} · ${pt('profile.volumes_read','{count}권 읽음',{count:row.volumes})}`)} tabindex="0"></span>`).join('')}</div><small class="profile-genre-basis">${escapeHtml(pt('profile.genre_basis','읽거나 평가한 작품 · 상위 5개 장르'))}</small>`:`<p class="profile-overview-empty">${escapeHtml(pt('profile.no_titles','표시할 작품이 없습니다.'))}</p>`;
}

function renderYearOptions(currentYear) {
  const select = document.getElementById('profile-year-select');
  if (!select) return;
  const now = new Date().getFullYear();
  select.innerHTML = '';
  for (let year = now; year >= now - 5; year -= 1) {
    const option = document.createElement('option');
    option.value = String(year);
    option.textContent = pt('profile.year_label','{year}년',{year});
    option.selected = year === Number(currentYear);
    select.appendChild(option);
  }
}

// 이름 옆 권한 배지와 가입일. 언어를 바꾸면 다시 쓴다.
function renderIdentityText(profile={}) {
  // 배지에 번역 키도 달아 두어 전역 translateDOM이 관리자 배지를 '사용자'로 덮지 않게 한다.
  const badge = document.getElementById('profile-role-badge');
  badge.dataset.i18n = profile.role === 'admin' ? 'profile.role_admin' : 'profile.role_user';
  badge.textContent = profile.role === 'admin' ? pt('profile.role_admin','관리자') : pt('profile.role_user','사용자');
  const joined = document.getElementById('profile-joined-at');
  joined.textContent = profile.created_at ? pt('profile.joined','가입 {date}',{date:formatDate(profile.created_at)}) : '';
}

// 언어를 바꾸면 지금 받은 자료로 화면 언어 문구를 다시 그린다(서버에 다시 묻지 않는다).
function rerenderProfileText() {
  translateProfileLabels(document.getElementById('user-profile-view'));
  if (!profileData?.statistics) return;
  const appearance=(()=>{try{return normalizeProfileAppearance(profileData.profile?.appearance||{});}catch{return null;}})();
  if (appearance) renderProfileBio(document.getElementById('profile-bio'),appearance.bio,pt('profile.bio_empty_own','프로필 편집에서 나의 독서 취향을 소개해 보세요.'));
  renderIdentityText(profileData.profile||{});
  renderSummary(profileData.statistics);
  renderReadingOverview(profileData.overview||{},overviewFailure(profileData,currentProfileLang()));
  renderGenreOverview();
  renderYearOptions(profileData.statistics.year);
  if(!document.getElementById('profile-edit-dialog')?.hidden)renderAvatarOptions();
}

function renderProfile(data) {
  resetProfileLibrary();
  profileCharts=null;
  profileData = data;
  const profile = data.profile || {};
  const stats = data.statistics || {};
  const appearance=normalizeProfileAppearance(profile.appearance||{});
  applyProfileAccent(appearance.accent);
  renderProfileBio(document.getElementById('profile-bio'),appearance.bio,pt('profile.bio_empty_own','프로필 편집에서 나의 독서 취향을 소개해 보세요.'));
  document.querySelector('.user-profile-banner').style.backgroundImage=appearance.banner_url?`url(${JSON.stringify(appearance.banner_url)})`:'';
  selectedAvatar = normalizeAvatar(profile.avatar);
  selectedAvatarUrl = profile.avatar_url || '';
  applyProfileToHeader(profile);
  applyAvatar(document.querySelector('[data-role="profile-avatar"]'), selectedAvatar, selectedAvatarUrl);
  document.getElementById('profile-display-name').textContent = profile.display_name || profile.username || '-';
  document.getElementById('profile-username').textContent = `@${profile.username || '-'}`;
  renderIdentityText(profile);
  renderSummary(stats);
  loadProfileMessages();
  loadProfileCommunitySettings();
  renderReadingOverview(data.overview||{},overviewFailure(data,currentProfileLang()));
  renderYearOptions(stats.year);
  document.getElementById('profile-loading').hidden = true;
  switchProfileTab(document.querySelector('[data-profile-tab].active')?.dataset.profileTab || 'overview');
}

async function fetchProfile(year) {
  const suffix = year ? `?year=${encodeURIComponent(year)}` : '';
  const requestLang = currentProfileLang();
  const response = await fetch(`/api/account/profile${suffix}`, { cache: 'no-store' });
  if(!response.headers.get('content-type')?.includes('application/json')){
    const error=new Error(pt('profile.err_response','프로필 서버 응답을 확인하지 못했습니다. 다시 시도해 주세요.'));
    error.reference=errorReference({error_id:response.status>=500?response.headers.get('X-Request-ID'):''});
    throw error;
  }
  const data = await response.json();
  if (!response.ok || !data.success) throw profileFailure(data,pt('profile.load_failed','프로필을 불러오지 못했습니다.'));
  // 서버 안내(overview_error)가 어느 화면 언어로 요청한 것인지 기억해 둔다(언어를 바꾸면 화면 문구로 바꿔 쓴다).
  data.requestLang = requestLang;
  return data;
}

export async function loadUserProfile({ year = null, headerOnly = false } = {}) {
  const token=++profileLoadToken;
  const loading = document.getElementById('profile-loading');
  const error = document.getElementById('profile-error');
  if (!headerOnly && loading) loading.hidden = false;
  if (error) error.hidden = true;
  try {
    const data = await fetchProfile(year);
    if(token!==profileLoadToken)return;
    if (headerOnly) applyProfileToHeader(data.profile);
    else renderProfile(data);
  } catch (reason) {
    if(token!==profileLoadToken)return;
    if (loading) loading.hidden = true;
    if (error) {
      showProfileMessage(error, {message: reason.message || pt('profile.load_failed','프로필을 불러오지 못했습니다.'), reference: reason.reference});
      error.hidden = false;
    }
  }
}

function switchProfileTab(tabName) {
  window.dispatchEvent(new Event('kiwiki:profile-rendering'));
  document.querySelectorAll('[data-profile-tab]').forEach((button) => button.classList.toggle('active', button.dataset.profileTab === tabName));
  document.querySelectorAll('[data-profile-panel]').forEach((panel) => { panel.hidden = panel.dataset.profilePanel !== tabName; });
  if(profileData?.statistics)renderHeatmap(profileData.statistics);
  showProfileLibraryTab(tabName);
}

function openEditDialog() {
  if (!profileData) return;
  const dialog = document.getElementById('profile-edit-dialog');
  const input = document.getElementById('profile-display-name-input');
  const options = document.getElementById('profile-avatar-options');
  if (!dialog || !input || !options) return;
  input.value = profileData.profile.display_name || profileData.profile.username || '';
  const appearance=normalizeProfileAppearance(profileData.profile.appearance||{});
  resetProfileBioEditor();
  document.getElementById('profile-bio-input').value=appearance.bio;
  document.getElementById('profile-bio-status').hidden=true;
  previewProfileBio();
  document.getElementById('profile-banner-input').value=appearance.banner_url;
  document.getElementById('profile-accent-input').value=appearance.accent;
  previewAppearance();
  selectedAvatar = normalizeAvatar(profileData.profile.avatar);
  selectedAvatarUrl = profileData.profile.avatar_url || '';
  selectedAvatarFile = null;
  if (previewObjectUrl) URL.revokeObjectURL(previewObjectUrl);
  previewObjectUrl = '';
  renderAvatarOptions();
  dialog.hidden = false;
  document.body.classList.add('profile-dialog-open');
  input.focus();
}

function renderAvatarOptions() {
  const options = document.getElementById('profile-avatar-options');
  if (!options || !profileData) return;
  const customUrl = previewObjectUrl || selectedAvatarUrl;
  const customChoice = customUrl
    ? `<button type="button" data-avatar-choice="custom" class="${selectedAvatar === 'custom' ? 'selected' : ''}" aria-pressed="${selectedAvatar === 'custom'}" aria-label="${escapeHtml(pt('profile.avatar_custom','내 이미지'))}"><span class="user-avatar" data-avatar="custom"><img src="${escapeHtml(customUrl)}" alt=""></span></button>`
    : '';
  options.innerHTML = customChoice + (profileData.avatars || []).map(({ key, icon }) => `<button type="button" data-avatar-choice="${escapeHtml(key)}" class="${key === selectedAvatar ? 'selected' : ''}" aria-pressed="${key === selectedAvatar}" aria-label="${escapeHtml(avatarName(key))}"><span class="user-avatar" data-avatar="${escapeHtml(key)}"><i class="${escapeHtml(icon)}" aria-hidden="true"></i></span></button>`).join('');
}

// 기본 프로필 그림의 이름. 서버가 보내는 키(oasis, moon …)를 화면 언어 이름으로 바꾼다.
const AVATAR_NAMES={oasis:'책',moon:'달',leaf:'나뭇잎',wave:'물결',star:'별',cat:'고양이',paw:'발자국',spark:'반짝임'};
function avatarName(key){
  return Object.prototype.hasOwnProperty.call(AVATAR_NAMES,key)?pt(`profile.avatar_${key}`,AVATAR_NAMES[key]):String(key);
}

function closeEditDialog() {
  if(savingProfile)return;
  resetProfileBioEditor();
  const dialog = document.getElementById('profile-edit-dialog');
  // 창 안에 초점이 있었으면(닫기·취소·배경 단추, Esc, 저장 뒤) '프로필 편집' 단추로 돌려준다. 창은 모달이라 초점이 아무 데도
  // 없을 때(저장 중 꺼진 저장 단추에서 빠진 경우)도 같다. 전에는 Esc만 돌려주고 나머지는 초점이 문서(body)로 빠졌다.
  const active = document.activeElement;
  const restoreFocus = !!dialog && !dialog.hidden && (!active || active === document.body || dialog.contains(active));
  if (dialog) dialog.hidden = true;
  const fileInput = document.getElementById('profile-avatar-file');
  if (fileInput) fileInput.value = '';
  selectedAvatarFile = null;
  if (previewObjectUrl) URL.revokeObjectURL(previewObjectUrl);
  previewObjectUrl = '';
  document.body.classList.remove('profile-dialog-open');
  if (restoreFocus) document.getElementById('profile-edit-button')?.focus();
}

async function submitProfile(event) {
  event.preventDefault();
  if(savingProfile)return;
  const save = event.currentTarget.querySelector('.profile-edit-save');
  const message = document.getElementById('profile-edit-message');
  if (save) save.disabled = true;
  if (message) message.hidden = true;
  try {
    if(profileBioIsUploading())throw new Error(pt('profile.err_bio_uploading','소개 이미지 업로드가 끝난 뒤 저장해 주세요.'));
    const appearance=appearanceInput();savingProfile=true;
    let response;
    if (selectedAvatar === 'custom' && selectedAvatarFile) {
      const form = new FormData();
      form.append('avatar', selectedAvatarFile);
      form.append('display_name', document.getElementById('profile-display-name-input').value);
      form.append('appearance',JSON.stringify(appearance));
      response = await fetch('/api/account/profile/avatar', { method: 'POST', body: form });
    } else {
      response = await fetch('/api/account/profile', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ display_name: document.getElementById('profile-display-name-input').value, avatar: selectedAvatar, appearance }),
      });
    }
    if(!response.headers.get('content-type')?.includes('application/json')){
      const error=new Error(pt('profile.err_save_response','저장 응답을 확인하지 못했습니다. 다시 시도해 주세요.'));
      error.reference=errorReference({error_id:response.status>=500?response.headers.get('X-Request-ID'):''});
      throw error;
    }
    const data = await response.json();
    if (!response.ok || !data.success) throw profileFailure(data,pt('profile.save_failed','저장하지 못했습니다.'));
    await loadUserProfile({ year: document.getElementById('profile-year-select')?.value });
    savingProfile=false;closeEditDialog();
  } catch (reason) {
    if (message) { showProfileMessage(message, reason); message.hidden = false; }
  } finally {
    savingProfile=false;
    if (save) save.disabled = false;
  }
}

// 사용자가 고른 프로필 색을 화면에 입힌다.
// - 그 색으로 채운 곳의 글자(편집 배지, 지표 전환, 순위, 보내기 버튼): 흰색·짙은 색 중 대비가 큰 쪽.
// - 그 색을 글자로 쓰는 곳(요약 숫자, 고른 목록·통계 메뉴): 놓일 바탕(카드, 화면 바탕, 고른 메뉴 바탕) 모두와
//   4.5:1이 되도록 테마 글자색 쪽으로 필요한 만큼만 섞는다. 테마를 바꾸면 다시 계산한다.
let profileAccent='';
function applyProfileAccent(accent=profileAccent){
  const view=document.getElementById('user-profile-view');
  if(!view||!accent)return;
  profileAccent=accent;
  view.style.setProperty('--profile-accent',accent);
  const ink=readableInk(accent);
  if(ink)view.style.setProperty('--profile-accent-ink',ink);else view.style.removeProperty('--profile-accent-ink');
  const theme=getComputedStyle(document.documentElement);
  const resolve=name=>{
    const probe=document.createElement('i');
    probe.style.color=theme.getPropertyValue(name).trim();
    view.appendChild(probe);
    const colour=getComputedStyle(probe).color;
    probe.remove();
    return colour;
  };
  const card=resolve('--app-bg-card');
  const page=mixColors(resolve('--app-bg-main'),'#000000',0.97);
  const text=accentTextColor(accent,resolve('--app-text-primary'),[card,page,mixColors(accent,card,0.14)].filter(Boolean));
  if(text)view.style.setProperty('--profile-accent-text',text);else view.style.removeProperty('--profile-accent-text');
}

export function initUserProfile() {
  if (initialized) return;
  initialized = true;
  new MutationObserver(()=>applyProfileAccent()).observe(document.documentElement,{attributes:true,attributeFilter:['data-app-theme']});
  initProfileTooltips();
  initProfileLibrary();
  initProfileMessages();
  initProfileBioEditor();
  initProfileCommunity(applyAvatar);
  document.addEventListener('click', (event) => {
    const overview=event.target.closest('[data-profile-overview-kind]');
    if(overview){navigateOverview(event,overview).catch(error=>console.error('[UserProfile] 통계 항목 이동 실패:',error));return;}
    const tab = event.target.closest('[data-profile-tab]');
    if (tab) return switchProfileTab(tab.dataset.profileTab);
    if (event.target.closest('#profile-edit-button, #profile-avatar-edit')) return openEditDialog();
    if (event.target.closest('#profile-avatar-upload-button')) return document.getElementById('profile-avatar-file')?.click();
    if (event.target.closest('[data-profile-edit-close]')) return closeEditDialog();
    const avatar = event.target.closest('[data-avatar-choice]');
    if (avatar) {
      selectedAvatar = normalizeAvatar(avatar.dataset.avatarChoice);
      document.querySelectorAll('[data-avatar-choice]').forEach((button) => {
        button.classList.toggle('selected', button === avatar);
        button.setAttribute('aria-pressed', String(button === avatar));
      });
    }
  });
  document.getElementById('profile-edit-form')?.addEventListener('submit', submitProfile);
  document.addEventListener('keydown',event=>{
    const dialog=document.getElementById('profile-edit-dialog');if(!dialog||dialog.hidden)return;
    if(event.key==='Escape'){event.preventDefault();closeEditDialog();}
    if(event.key==='Tab'){
      const controls=[...dialog.querySelectorAll('button:not([disabled]),input:not([type=file]),textarea,[contenteditable=true]')].filter(el=>el.getClientRects().length);
      const first=controls[0],last=controls.at(-1);
      if(event.shiftKey&&document.activeElement===first){event.preventDefault();last?.focus();}
      if(!event.shiftKey&&document.activeElement===last){event.preventDefault();first?.focus();}
    }
  });
  for(const id of ['profile-bio-input','profile-banner-input','profile-accent-input'])document.getElementById(id)?.addEventListener('input',previewAppearance);
  document.getElementById('profile-avatar-file')?.addEventListener('change', (event) => {
    const file = event.target.files?.[0];
    const message = document.getElementById('profile-edit-message');
    if (!file) return;
    if (!file.type.startsWith('image/') || file.size > 5 * 1024 * 1024) {
      if (message) {
        message.textContent = file.size > 5 * 1024 * 1024 ? pt('profile.err_avatar_too_large','프로필 이미지는 5MB 이하만 사용할 수 있습니다.') : pt('profile.err_avatar_type','이미지 파일만 선택할 수 있습니다.');
        message.hidden = false;
      }
      event.target.value = '';
      return;
    }
    if (previewObjectUrl) URL.revokeObjectURL(previewObjectUrl);
    previewObjectUrl = URL.createObjectURL(file);
    selectedAvatarFile = file;
    selectedAvatar = 'custom';
    if (message) message.hidden = true;
    renderAvatarOptions();
  });
  document.getElementById('profile-year-select')?.addEventListener('change', (event) => loadUserProfile({ year: event.target.value }));
  translateProfileLabels(document.getElementById('user-profile-view'));
  onProfileLanguageChange(rerenderProfileText);
  loadAccountHeaderProfile();
}
