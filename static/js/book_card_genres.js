const escape = value => String(value).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
// 화면 언어 문구. 사전이 없으면(노드 테스트, i18n 준비 전) 한국어 기본 문구를 쓴다.
function tr(key,fallback,vars){
  const value=typeof window!=='undefined'?window.i18n?.t?.(key,vars||{},fallback):null;
  return value&&value!==key?value:fallback;
}
export function genreNames(value) {
  const raw=Array.isArray(value)?value:String(value || '').split(/[,;|\n]+/);
  return [...new Set(raw.filter(v=>typeof v==='string').map(v=>v.trim().replace(/^[\s"'\[\]]+|[\s"'\[\]]+$/g,'')).filter(Boolean))];
}
export function genreBadgesHtml(value) {
  const names=genreNames(value);
  if (!names.length) return '';
  const visible=names.map(name=>`<span class="book-card-genre" title="${escape(name)}">${escape(name)}</span>`).join('');
  return `<div class="book-card-genres" tabindex="0" aria-label="${escape(tr('book_list.card_genres',`장르: ${names.join(', ')} (좌우로 이동)`,{genres:names.join(', ')}))}">${visible}</div>`;
}
