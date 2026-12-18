(function () {
  const theme = localStorage.getItem('nexora_theme') || 'light';
  if (theme === 'dark') document.documentElement.classList.add('dark');
  document.documentElement.lang = 'ar';
  document.documentElement.dir = 'rtl';

  document.addEventListener('DOMContentLoaded', function () {
    document.querySelectorAll('[data-ar]').forEach(el => {
      el.textContent = el.getAttribute('data-ar');
    });
    const themeSel = document.getElementById('theme-select') || document.getElementById('admin-theme');
    if (themeSel) themeSel.value = localStorage.getItem('nexora_theme') || 'light';
  });

  window.setNexoraTheme = function (t) {
    localStorage.setItem('nexora_theme', t);
    document.documentElement.classList.toggle('dark', t === 'dark');
  };

  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/static/sw.js').catch(() => {});
  }
})();
