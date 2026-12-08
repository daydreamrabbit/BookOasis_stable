(() => {
  const root = document.documentElement;
  function read(key) {
    try { return localStorage.getItem('kiwiki.ui.font.' + key); } catch { return null; }
  }
  function save(key, value) {
    try { localStorage.setItem('kiwiki.ui.font.' + key, value); } catch {}
  }
  const family = document.getElementById('ui-font-family');
  const size = document.getElementById('ui-font-size');
  if (family) {
    const saved = read('family');
    if (['default', 'sans', 'serif'].includes(saved)) family.value = saved;
    root.dataset.uiFontFamily = family.value;
    family.addEventListener('change', () => {
      root.dataset.uiFontFamily = family.value;
      save('family', family.value);
    });
  }
  if (size) {
    function applySize() {
      if (!size.valueAsNumber || !size.checkValidity()) return;
      const value = size.valueAsNumber;
      if (value === 16) root.style.removeProperty('--ui-type-scale');
      else root.style.setProperty('--ui-type-scale', String(value / 16));
      save('size', String(value));
    }
    const saved = Number(read('size'));
    if (Number.isInteger(saved) && saved >= 12 && saved <= 32) size.value = String(saved);
    applySize();
    size.addEventListener('change', applySize);
  }
  const status = document.getElementById('ui-font-status');
  for (const part of ['body', 'title']) {
    const input = document.getElementById('ui-' + part + '-font-url');
    if (!input) continue;
    let current = null;
    let request = 0;
    async function applyFont() {
      const generation = ++request;
      const value = input.value.trim();
      const property = '--ui-custom-' + part + '-font';
      if (status) status.textContent = '';
      if (!value) {
        if (current) document.fonts.delete(current);
        current = null;
        root.style.removeProperty(property);
        save(part, '');
        return;
      }
      try {
        const url = new URL(value);
        if (url.protocol !== 'https:' || url.username || url.password) throw new Error();
        const name = 'KiwikiCustom' + part + generation;
        const face = new FontFace(name, 'url(' + JSON.stringify(url.href) + ')');
        await face.load();
        if (request !== generation) return;
        if (current) document.fonts.delete(current);
        current = face;
        document.fonts.add(face);
        root.style.setProperty(property, name + ', var(--ui-body-font, system-ui), sans-serif');
        save(part, url.href);
      } catch {
        if (request === generation && status) status.textContent = '외부 글꼴을 불러오지 못했습니다. HTTPS 주소와 제공처의 접근 허용 설정을 확인해 주세요.';
      }
    }
    input.value = read(part) || '';
    if (input.value) void applyFont();
    input.addEventListener('change', applyFont);
  }
})();
