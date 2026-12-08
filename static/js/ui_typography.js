(() => {
  const keys = { family: 'kiwiki.ui.font.family', size: 'kiwiki.ui.font.size' };
  const allowedFamilies = ['default', 'sans', 'serif'];
  const allowedSizes = ['14', '16', '18', '20'];
  function bind(id, key, values, fallback) {
    const input = document.getElementById(id);
    if (!input) return;
    let saved;
    try { saved = localStorage.getItem(keys[key]); } catch {}
    input.value = values.includes(saved) ? saved : fallback;
    function apply() {
      document.documentElement.dataset[key === 'family' ? 'uiFontFamily' : 'uiFontSize'] = input.value;
    }
    apply();
    input.addEventListener('change', () => {
      apply();
      try { localStorage.setItem(keys[key], input.value); } catch {}
    });
  }
  bind('ui-font-family', 'family', allowedFamilies, 'default');
  bind('ui-font-size', 'size', allowedSizes, '16');
})();
