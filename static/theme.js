/* theme.js — day / night theme. Load it in <head>, before any stylesheet
 * paints, so the page never flashes the wrong theme.
 *
 *   RESDOGS_THEME.get()          -> "day" | "night"
 *   RESDOGS_THEME.set("day")     -> saves it and repaints every open tab
 *   RESDOGS_THEME.bind(root)     -> wires every .theme-switch inside root
 */
(function () {
  var KEY = 'resdogs-theme';
  function stored() {
    try { var v = localStorage.getItem(KEY); return v === 'day' || v === 'night' ? v : null; }
    catch (e) { return null; }
  }
  function get() { return stored() || 'night'; }   // night: the original look
  function apply(theme) {
    document.documentElement.setAttribute('data-theme', theme);
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute('content', theme === 'day' ? '#eef1f5' : '#0a0c10');
    document.querySelectorAll('.theme-switch button[data-theme-value]').forEach(function (b) {
      b.setAttribute('aria-pressed', String(b.getAttribute('data-theme-value') === theme));
    });
    window.dispatchEvent(new CustomEvent('resdogs:theme', { detail: theme }));
  }
  function set(theme) {
    try { localStorage.setItem(KEY, theme); } catch (e) { /* private mode: this tab only */ }
    apply(theme);
  }
  function bind(root) {
    (root || document).querySelectorAll('.theme-switch button[data-theme-value]').forEach(function (b) {
      if (b.__themeBound) return;
      b.__themeBound = true;
      b.addEventListener('click', function () { set(b.getAttribute('data-theme-value')); });
    });
    apply(get());
  }
  // Another tab changed it.
  window.addEventListener('storage', function (e) { if (e.key === KEY) apply(get()); });
  document.documentElement.setAttribute('data-theme', get());
  document.addEventListener('DOMContentLoaded', function () { bind(document); });
  window.RESDOGS_THEME = { get: get, set: set, bind: bind };
})();
