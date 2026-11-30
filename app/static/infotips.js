// Info-Modus: Neben jedem Knopf/Link mit Erklärung (title) erscheint ein kleines ⓘ. Antippen oder Drüberfahren zeigt
// die Erklärung als Sprechblase – auch am Handy, wo es kein „Drüberfahren“ gibt. Ein-/Ausschalten über „ⓘ“ oben,
// die Wahl merkt sich der Browser.
(() => {
  const KEY = 'info-mode';
  const SELECTOR = 'main button[title], main a.button[title], main summary[title], main a.small[title], main .rc-actions a[title], nav .info-nav[title]';
  let bubble = null;

  const on = () => document.body.classList.contains('info-mode');

  function hide() { if (bubble) { bubble.remove(); bubble = null; } }

  function show(dot) {
    hide();
    bubble = document.createElement('div');
    bubble.className = 'info-bubble';
    bubble.setAttribute('role', 'tooltip');
    bubble.textContent = dot.dataset.info;
    document.body.appendChild(bubble);
    const r = dot.getBoundingClientRect(), w = Math.min(320, window.innerWidth - 24);
    bubble.style.maxWidth = w + 'px';
    const left = Math.max(12, Math.min(window.scrollX + r.left - w / 2 + r.width / 2, window.scrollX + window.innerWidth - w - 12));
    bubble.style.left = left + 'px';
    const below = r.bottom + 8 + bubble.offsetHeight < window.innerHeight;
    bubble.style.top = (window.scrollY + (below ? r.bottom + 8 : r.top - bubble.offsetHeight - 8)) + 'px';
  }

  function decorate(root) {
    if (!on()) return;
    (root || document).querySelectorAll(SELECTOR).forEach((el) => {
      if (el.dataset.infoDone || !el.title || el.closest('.info-bubble')) return;
      el.dataset.infoDone = '1';
      const dot = document.createElement('span');
      dot.className = 'info-dot';
      dot.textContent = 'ⓘ';
      dot.tabIndex = 0;
      dot.setAttribute('role', 'button');
      dot.setAttribute('aria-label', 'Erklärung: ' + el.title);
      dot.dataset.info = el.title;
      el.appendChild(dot);  // im Knopf selbst: bricht nicht in eine eigene Zeile um; Antippen des ⓘ löst den Knopf nicht aus
    });
  }

  function undecorate() {
    document.querySelectorAll('.info-dot').forEach(d => d.remove());
    document.querySelectorAll('[data-info-done]').forEach(el => delete el.dataset.infoDone);
    hide();
  }

  function set(value) {
    document.body.classList.toggle('info-mode', value);
    try { localStorage.setItem(KEY, value ? '1' : '0'); } catch (e) { /* privates Fenster */ }
    document.querySelectorAll('.info-toggle').forEach(b => b.setAttribute('aria-pressed', value ? 'true' : 'false'));
    if (value) decorate(); else undecorate();
  }

  document.addEventListener('click', (e) => {
    const dot = e.target.closest('.info-dot');
    if (dot) {
      e.preventDefault(); e.stopPropagation(); e.stopImmediatePropagation();
      if (bubble && bubble.dataset.pinned && bubble.textContent === dot.dataset.info) { hide(); return; }
      show(dot); bubble.dataset.pinned = '1'; return;  // angeheftet: bleibt, bis man woanders hin tippt
    }
    if (e.target.closest('.info-toggle')) { e.preventDefault(); set(!on()); return; }
    if (!e.target.closest('.info-bubble')) hide();
  }, true);
  document.addEventListener('mouseover', (e) => {
    const dot = e.target.closest('.info-dot');
    if (dot && !(bubble && bubble.dataset.pinned)) show(dot);
  });
  document.addEventListener('mouseout', (e) => { if (e.target.closest('.info-dot') && bubble && !bubble.dataset.pinned) hide(); });
  document.addEventListener('focusin', (e) => {
    const dot = e.target.closest('.info-dot');
    if (dot && !(bubble && bubble.dataset.pinned)) show(dot);
  });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape') hide();
    const dot = e.target.closest && e.target.closest('.info-dot');
    if (dot && (e.key === 'Enter' || e.key === ' ')) { e.preventDefault(); show(dot); }
  });

  let stored = '0';
  try { stored = localStorage.getItem(KEY) || '0'; } catch (e) { /* egal */ }
  const start = () => {
    set(stored === '1');
    // nachgeladene Inhalte (Suchtreffer, Belegliste ohne Neuladen) ebenfalls versehen
    new MutationObserver((list) => { if (on()) list.forEach(m => m.addedNodes.forEach(n => n.nodeType === 1 && decorate(n.parentNode || n))); })
      .observe(document.querySelector('main') || document.body, {childList: true, subtree: true});
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start); else start();
})();
