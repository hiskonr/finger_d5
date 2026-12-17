(function () {
  const theme = localStorage.getItem('nexora_theme') || 'light';
  const lang = localStorage.getItem('nexora_lang') || 'en';
  if (theme === 'dark') document.documentElement.classList.add('dark');
  document.documentElement.lang = lang;
  document.documentElement.dir = lang === 'ar' ? 'rtl' : 'ltr';

  function applyTranslations() {
    const l = localStorage.getItem('nexora_lang') || 'en';
    document.querySelectorAll('[data-en][data-ar]').forEach(el => {
      el.textContent = l === 'ar' ? el.getAttribute('data-ar') : el.getAttribute('data-en');
    });
    const themeSel = document.getElementById('theme-select') || document.getElementById('admin-theme');
    const langSel = document.getElementById('lang-select') || document.getElementById('admin-lang');
    if (themeSel) themeSel.value = localStorage.getItem('nexora_theme') || 'light';
    if (langSel) langSel.value = l;
  }

  document.addEventListener('DOMContentLoaded', applyTranslations);

  window.setNexoraTheme = function (t) {
    localStorage.setItem('nexora_theme', t);
    document.documentElement.classList.toggle('dark', t === 'dark');
  };
  window.setNexoraLang = function (l) {
    localStorage.setItem('nexora_lang', l);
    document.documentElement.lang = l;
    document.documentElement.dir = l === 'ar' ? 'rtl' : 'ltr';
    applyTranslations();
  };
})();
