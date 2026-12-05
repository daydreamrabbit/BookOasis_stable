// readable_ink.js – 채운 바탕 위에 쓸 글자색과, 사용자가 고른 색을 글자로 쓸 때의 색
//
// 사용자가 고른 프로필 색이나 차트 계열 색 위의 글자는 흰색과 짙은 남색 중 바탕과 대비가 큰 쪽을 쓴다
// (WCAG 상대 휘도). 밝은 바탕(하늘색·노랑·연두)에 흰 글자를 쓰면 4.5:1에 못 미치기 때문이다.
// 고른 색을 글자로 쓸 때는 그 색을 될 수 있는 한 살리되, 테마 글자색 쪽으로 필요한 만큼만 섞어
// 놓일 바탕 모두와 4.5:1 이상이 되게 한다(밝은 테마의 노랑·흰색, 어두운 테마의 검정·남색).
// #rgb·#rrggbb·rgb()·rgba()만 읽는다. 읽을 수 없는 값이면 null을 돌려주어 부르는 쪽이 CSS 기본값을 쓰게 한다.

export const DARK_INK = '#0f172a';
export const LIGHT_INK = '#ffffff';

export function parseColor(color) {
  const value = String(color ?? '').trim();
  const hex = /^#([0-9a-f]{3}|[0-9a-f]{6})$/i.exec(value);
  if (hex) {
    const full = hex[1].length === 3 ? hex[1].replace(/./g, c => c + c) : hex[1];
    return [0, 2, 4].map(i => Number.parseInt(full.slice(i, i + 2), 16));
  }
  const rgb = /^rgba?\(\s*([\d.]+)[\s,]+([\d.]+)[\s,]+([\d.]+)\s*(?:[,/]\s*([\d.]+%?)\s*)?\)$/i.exec(value);
  if (!rgb) return null;
  if (rgb[4] !== undefined && Number.parseFloat(rgb[4]) < (rgb[4].endsWith('%') ? 100 : 1)) return null;
  const channels = rgb.slice(1, 4).map(Number);
  return channels.every(v => v >= 0 && v <= 255) ? channels : null;
}

function channel(value) {
  const v = value / 255;
  return v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4;
}

export function relativeLuminance(color) {
  const rgb = parseColor(color);
  if (!rgb) return null;
  const [r, g, b] = rgb;
  return 0.2126 * channel(r) + 0.7152 * channel(g) + 0.0722 * channel(b);
}

export function contrastRatio(a, b) {
  const x = relativeLuminance(a);
  const y = relativeLuminance(b);
  if (x === null || y === null) return null;
  return (Math.max(x, y) + 0.05) / (Math.min(x, y) + 0.05);
}

export function readableInk(background) {
  if (relativeLuminance(background) === null) return null;
  return contrastRatio(LIGHT_INK, background) >= contrastRatio(DARK_INK, background) ? LIGHT_INK : DARK_INK;
}

// CSS color-mix(in srgb, a share, b)와 같은 섞기. 결과는 #rrggbb.
export function mixColors(a, b, share) {
  const x = parseColor(a);
  const y = parseColor(b);
  if (!x || !y) return null;
  return `#${x.map((v, i) => Math.round(v * share + y[i] * (1 - share)).toString(16).padStart(2, '0')).join('')}`;
}

// 고른 색(accent)을 글자로 쓸 때의 색: 테마 글자색(text) 쪽으로 5%씩 더 섞어 가며, 바탕(surfaces) 모두와
// minimum 이상이 되는 첫 색. 테마 글자색 자체도 못 미치면 테마 글자색을 돌려준다.
export function accentTextColor(accent, text, surfaces, minimum = 4.5) {
  if (!parseColor(accent) || !parseColor(text) || !surfaces.every(parseColor)) return null;
  for (let step = 20; step > 0; step -= 1) {
    const candidate = mixColors(accent, text, step / 20);
    if (surfaces.every(surface => contrastRatio(candidate, surface) >= minimum)) return candidate;
  }
  return mixColors(text, text, 1);
}
