(() => {
  const root = document.documentElement;
  const fonts = new Map([
    ['pretendard', '"Pretendard", "Malgun Gothic", sans-serif'],
    ['gothic', '"Nanum Gothic", "Malgun Gothic", sans-serif'],
    ['batang', '"Batang", "Noto Serif KR", serif'],
    ['monospace', 'ui-monospace, "Malgun Gothic", monospace'],
  ]);
  function read(key) {
    try { return localStorage.getItem('kiwiki.ui.font.' + key); } catch { return null; }
  }
  function save(key, value) {
    try { localStorage.setItem('kiwiki.ui.font.' + key, value); } catch {}
  }
  for (const part of ['body', 'title']) {
    const select = document.getElementById('ui-font-' + part);
    const size = document.getElementById('ui-font-' + part + '-size');
    const saved = read(part + '.family');
    const savedSize = Number(read(part + '.size') || (part === 'body' ? read('size') : null));
    function applyFont(value) {
      const key = '--ui-' + part + '-family';
      if (fonts.has(value)) root.style.setProperty(key, fonts.get(value));
      else root.style.removeProperty(key);
    }
    function applySize(value) {
      const key = '--ui-' + part + '-scale';
      if (Number.isInteger(value) && value >= 12 && value <= 32 && value !== 16) {
        root.style.setProperty(key, String(value / 16));
        root.dataset['ui' + (part === 'body' ? 'Body' : 'Title') + 'Size'] = 'custom';
      } else {
        root.style.removeProperty(key);
        delete root.dataset['ui' + (part === 'body' ? 'Body' : 'Title') + 'Size'];
      }
    }
    applyFont(saved);
    applySize(savedSize);
    if (select) {
      select.value = fonts.has(saved) ? saved : 'default';
      select.addEventListener('change', () => {
        applyFont(select.value);
        save(part + '.family', select.value);
      });
    }
    if (size) {
      if (Number.isInteger(savedSize) && savedSize >= 12 && savedSize <= 32) size.value = savedSize;
      size.addEventListener('change', () => {
        if (!size.checkValidity() || !size.value) return;
        applySize(size.valueAsNumber);
        save(part + '.size', size.value);
      });
    }
  }
})();
