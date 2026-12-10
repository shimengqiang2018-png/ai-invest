(() => {
  'use strict';
  const key = 'ai-invest-theme';
  const choices = new Set(['auto', 'light', 'dark']);
  const root = document.documentElement;
  const system = window.matchMedia('(prefers-color-scheme: dark)');
  let preference = 'auto';
  try {
    const saved = window.localStorage.getItem(key);
    if (choices.has(saved)) preference = saved;
  } catch (_) { /* Appearance remains usable when browser storage is unavailable. */ }

  function apply() {
    const theme = preference === 'auto' ? (system.matches ? 'dark' : 'light') : preference;
    root.dataset.theme = theme;
    root.dataset.themePreference = preference;
    root.style.colorScheme = theme;
    document.querySelectorAll('[data-theme-select]').forEach(select => { select.value = preference; });
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.content = theme === 'dark' ? '#0e1521' : '#f5f7fb';
    window.dispatchEvent(new CustomEvent('ai-theme-change', { detail: { theme, preference } }));
  }

  function set(value) {
    if (!choices.has(value)) return;
    preference = value;
    try { window.localStorage.setItem(key, value); } catch (_) { /* Keep the current session choice. */ }
    apply();
  }

  apply(); // Blocking head script sets the theme before the stylesheet and first paint.
  document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('[data-theme-select]').forEach(select => {
      select.value = preference;
      select.addEventListener('change', () => set(select.value));
    });
    apply();
  });
  if (system.addEventListener) system.addEventListener('change', () => { if (preference === 'auto') apply(); });
  else system.addListener(() => { if (preference === 'auto') apply(); });
  window.addEventListener('storage', event => {
    if (event.key !== key) return;
    preference = choices.has(event.newValue) ? event.newValue : 'auto';
    apply();
  });
  window.aiInvestTheme = { set, get: () => preference };
})();
