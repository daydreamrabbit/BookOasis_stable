// utils/safe_html.js – 앱 밖에서 온 HTML(플러그인·스크래퍼가 준 설명, 변경 이력 마크다운 결과)을
// 허용 목록으로 걸러 내는 공용 도구.
//
// 정규식으로 태그를 고치지 않는다. 브라우저 파서(<template>, 스크립트가 돌지 않고 이미지도 받지 않는
// 문서)로 읽은 뒤, 허용한 태그만 새 요소로 다시 만들고 허용한 속성만 옮긴다.
// - 이벤트 속성(on*), style, class, id 는 옮기지 않는다.
// - 링크는 http(s)와 같은 사이트 상대 주소만 남기고 새 탭에서 안전하게 연다(target=_blank, rel=noopener noreferrer).
// - script·style·iframe·object·svg·math 등은 내용째 버린다. 그 밖의 모르는 요소는 태그만 벗기고 글자를 남긴다.
// - 글자는 글자로만 다시 넣으므로 결과 문자열을 innerHTML에 넣어도 새 태그가 생기지 않는다.

const HTML_NS = 'http://www.w3.org/1999/xhtml';

// 내용까지 버리는 요소: 실행되거나, 외부 자원을 부르거나, 화면 글자가 아닌 것.
const DROP_WITH_CONTENT = new Set([
  'script', 'style', 'template', 'noscript', 'noembed', 'noframes', 'iframe', 'frame', 'frameset',
  'object', 'embed', 'applet', 'param', 'head', 'title', 'meta', 'link', 'base',
  'textarea', 'select', 'option', 'optgroup', 'datalist', 'audio', 'video', 'source', 'track',
  'canvas', 'picture', 'img', 'map', 'area', 'input',
]);

// 태그를 벗길 때 앞뒤 글이 붙어 버리지 않게 줄을 나누는 블록 요소.
const BLOCK_ELEMENTS = new Set([
  'address', 'article', 'aside', 'blockquote', 'dd', 'div', 'dl', 'dt', 'figcaption', 'figure', 'footer',
  'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'header', 'hr', 'li', 'main', 'nav', 'ol', 'p', 'pre', 'section',
  'table', 'tr', 'ul',
]);

const PROFILES = {
  // 플러그인 위젯 문구, 메타데이터 검색 설명: 예전 정화 함수가 허용하던 서식 그대로.
  plugin: new Set(['a', 'b', 'br', 'code', 'em', 'i', 'li', 'mark', 'ol', 'p', 'small', 'span', 'strong', 'ul']),
  // 변경 이력(marked 결과): 제목·문단·목록·코드·인용·강조·링크·구분선·표.
  markdown: new Set([
    'a', 'b', 'blockquote', 'br', 'code', 'del', 'em', 'h1', 'h2', 'h3', 'h4', 'h5', 'h6', 'hr', 'i',
    'li', 'ol', 'p', 'pre', 's', 'strong', 'table', 'tbody', 'td', 'tfoot', 'th', 'thead', 'tr', 'ul',
  ]),
};

const DATA_IMAGE_URL = /^data:image\/(?:png|jpe?g|gif|webp|avif|bmp);base64,[a-z0-9+/]+={0,2}$/i;
const CELL_ALIGN = new Set(['left', 'center', 'right']);

function resolveHttpUrl(value) {
  if (typeof value !== 'string') return null;
  const raw = value.trim();
  if (!raw || raw === '#') return null;
  let url;
  try {
    url = new URL(raw, document.baseURI);
  } catch {
    return null;
  }
  // 주소 안에 계정 정보를 넣은 링크(https://user@host)는 다른 사이트를 우리 사이트처럼 보이게 할 수 있다.
  if ((url.protocol !== 'http:' && url.protocol !== 'https:') || url.username || url.password) return null;
  return url;
}

/**
 * 링크로 써도 되는 주소면 절대 주소를, 아니면 ''를 돌려준다.
 * http(s)와 같은 사이트 상대 주소만 허용한다. javascript:, data:, vbscript: 등은 대소문자·앞뒤 공백·
 * 중간 탭/줄바꿈과 상관없이 막힌다(브라우저와 같은 URL 파서로 판단한다). '#'만 있는 값은 링크가 없는 것으로 본다.
 */
export function safeLinkUrl(value) {
  return resolveHttpUrl(value)?.href || '';
}

/**
 * 이미지 src로 써도 되는 주소면 그 주소를, 아니면 ''를 돌려준다.
 * http(s)·상대 주소, 그리고 base64로 된 래스터 이미지 data: 주소(png, jpeg, gif, webp, avif, bmp)만 허용한다.
 */
export function safeImageUrl(value) {
  if (typeof value === 'string' && DATA_IMAGE_URL.test(value.trim())) return value.trim();
  return resolveHttpUrl(value)?.href || '';
}

/**
 * 이미지를 받지 못하면 대체 주소를 차례로 시도하고, 다 실패하면 멈춘다(무한 재시도 없음).
 * 예: bindImageFallback(img, '/static/images/default_cover.jpg')
 */
export function bindImageFallback(img, ...fallbacks) {
  if (!img || typeof img.addEventListener !== 'function') return;
  const queue = fallbacks.filter((value) => typeof value === 'string' && value);
  const onError = () => {
    let next = queue.shift();
    while (next !== undefined && new URL(next, document.baseURI).href === img.src) next = queue.shift();
    if (next === undefined) {
      img.removeEventListener('error', onError);
      return;
    }
    img.src = next;
  };
  img.addEventListener('error', onError);
}

let inertDocument = null;
// 결과 요소는 화면 문서가 아니라 따로 만든 빈 문서에서 만든다(만드는 동안 아무것도 불러오지 않는다).
function outputDocument() {
  if (!inertDocument) inertDocument = document.implementation.createHTMLDocument('');
  return inertDocument;
}

function copyAllowedAttributes(source, target) {
  const name = target.localName;
  if (name === 'a') {
    const href = safeLinkUrl(source.getAttribute('href'));
    if (!href) return false; // 쓸 수 있는 주소가 없는 링크는 글자만 남긴다.
    target.setAttribute('href', href);
    target.setAttribute('target', '_blank');
    target.setAttribute('rel', 'noopener noreferrer');
    const title = source.getAttribute('title');
    if (title) target.setAttribute('title', title);
  } else if (name === 'ol') {
    const start = source.getAttribute('start');
    if (start && /^-?\d{1,6}$/.test(start)) target.setAttribute('start', start);
  } else if (name === 'th' || name === 'td') {
    const align = (source.getAttribute('align') || '').toLowerCase();
    if (CELL_ALIGN.has(align)) target.setAttribute('align', align);
  }
  return true;
}

// 이미 줄이 나뉘어 있으면(줄바꿈을 쓸 때는 <br>, 아니면 공백으로 끝나면) 구분자를 또 넣지 않는다.
function endsWithSeparator(target, useBreak) {
  const last = target.lastChild;
  if (!last) return true;
  if (useBreak) return last.nodeType === Node.ELEMENT_NODE && last.localName === 'br';
  return last.nodeType === Node.TEXT_NODE && /\s$/.test(last.data);
}

function cleanChildren(source, target, allowed, doc) {
  for (const node of source.childNodes) {
    if (node.nodeType === Node.TEXT_NODE) {
      target.appendChild(doc.createTextNode(node.data));
      continue;
    }
    // 주석·처리 명령, 그리고 SVG·MathML 같은 다른 이름공간의 요소는 통째로 버린다.
    if (node.nodeType !== Node.ELEMENT_NODE || node.namespaceURI !== HTML_NS) continue;
    const name = node.localName;
    if (DROP_WITH_CONTENT.has(name)) continue;
    const element = allowed.has(name) ? doc.createElement(name) : null;
    if (element && copyAllowedAttributes(node, element)) {
      cleanChildren(node, element, allowed, doc);
      target.appendChild(element);
      continue;
    }
    // 허용하지 않은 요소: 태그를 벗기고 안의 글자(와 허용된 서식)만 남긴다.
    // 블록 요소였으면 뒤에 줄바꿈 하나(줄바꿈을 허용하지 않으면 공백)를 둔다. 겹친 블록이 줄바꿈을 거듭 넣지 않는다.
    const before = target.childNodes.length;
    cleanChildren(node, target, allowed, doc);
    const useBreak = allowed.has('br');
    if (BLOCK_ELEMENTS.has(name) && target.childNodes.length > before && !endsWithSeparator(target, useBreak)) {
      target.appendChild(useBreak ? doc.createElement('br') : doc.createTextNode(' '));
    }
  }
}

function buildFragment(html, profile) {
  const allowed = PROFILES[profile];
  if (!allowed) throw new Error(`unknown safe_html profile: ${profile}`);
  const template = document.createElement('template');
  template.innerHTML = html == null ? '' : String(html);
  const doc = outputDocument();
  const fragment = doc.createDocumentFragment();
  cleanChildren(template.content, fragment, allowed, doc);
  return fragment;
}

function serialize(fragment) {
  const holder = outputDocument().createElement('div');
  holder.appendChild(fragment);
  return holder.innerHTML;
}

/**
 * 허용한 태그·속성만 남긴 HTML 문자열을 돌려준다. innerHTML이나 템플릿 문자열에 그대로 넣어도 된다.
 * options.profile: 'plugin'(기본: b, i, em, strong, br, span, a, ul, ol, li, p, small, mark, code)
 *                  | 'markdown'(제목, 문단, 목록, 코드, pre, 인용, 강조, 링크, hr, 표).
 */
export function sanitizeHtml(html, { profile = 'plugin' } = {}) {
  return serialize(buildFragment(html, profile));
}

/** sanitizeHtml과 같은 규칙으로 걸러 target의 내용을 바꾼다. */
export function setSafeHtml(target, html, { profile = 'plugin' } = {}) {
  if (!target) return;
  target.replaceChildren(document.importNode(buildFragment(html, profile), true));
}

/** 걸러 낸 HTML의 보이는 글자만 돌려준다(<br>은 줄바꿈). 접근성 이름, 툴팁, 글자 수 계산용. */
export function htmlToText(html, { profile = 'plugin' } = {}) {
  const fragment = buildFragment(html, profile);
  for (const br of fragment.querySelectorAll('br')) br.replaceWith('\n');
  return fragment.textContent;
}

// 서로게이트 쌍(이모지 등) 가운데에서 자르지 않는다.
function cutText(text, length) {
  let end = Math.max(0, length);
  const code = text.charCodeAt(end - 1);
  if (end > 0 && end < text.length && code >= 0xd800 && code <= 0xdbff) end -= 1;
  return text.slice(0, end);
}

/** 글자 기준으로 자른다. 잘렸으면 ellipsis를 붙인다. */
export function truncateText(text, maxChars, ellipsis = '...') {
  const value = text == null ? '' : String(text);
  return value.length > maxChars ? cutText(value, maxChars) + ellipsis : value;
}

/**
 * HTML을 걸러 낸 뒤 보이는 글자 maxChars자까지만 남긴다. 태그 중간에서 자르지 않으므로 결과는 항상
 * 닫힌 HTML이고, 서식(굵게, 링크 등)은 잘린 자리까지 유지된다. 잘렸으면 마지막 글자 뒤에 ellipsis를 붙인다.
 * pre 밖의 연속 공백·줄바꿈은 화면처럼 한 칸으로 세어, 소스의 들여쓰기가 글자 수를 잡아먹지 않게 한다.
 */
export function truncateHtml(html, maxChars, { profile = 'plugin', ellipsis = '...' } = {}) {
  const fragment = buildFragment(html, profile);
  const walker = outputDocument().createTreeWalker(fragment, NodeFilter.SHOW_TEXT);
  const texts = [];
  let total = 0;
  while (walker.nextNode()) {
    const node = walker.currentNode;
    if (!node.parentElement?.closest('pre')) node.data = node.data.replace(/\s+/g, ' ');
    texts.push(node);
    total += node.data.length;
  }
  if (total <= maxChars) return serialize(fragment);

  let remaining = maxChars;
  for (const node of texts) {
    if (node.data.length < remaining) {
      remaining -= node.data.length;
      continue;
    }
    node.data = cutText(node.data, remaining).trimEnd() + ellipsis;
    // 자른 자리 뒤의 모든 노드(다음 글자, <br>, 빈 서식 요소)를 지운다.
    for (let current = node; current && current !== fragment; current = current.parentNode) {
      while (current.nextSibling) current.nextSibling.remove();
    }
    break;
  }
  return serialize(fragment);
}
