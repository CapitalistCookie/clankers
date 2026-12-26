// foreign.js — the page on a device that is not yours: it writes nothing to the browser, and it signs out by itself.
// lib/webpage.py puts it before each other script, with FOREIGN = {left, idle} in seconds (lib/signin.py).
(function () {
  'use strict';
  for (const name of ['localStorage', 'sessionStorage']) {
    const m = new Map();
    Object.defineProperty(window, name, { value: {
      getItem: (k) => m.has(String(k)) ? m.get(String(k)) : null,
      setItem: (k, v) => { m.set(String(k), String(v)); },
      removeItem: (k) => { m.delete(String(k)); },
      clear: () => m.clear(),
    } });
  }
  const end = Date.now() + FOREIGN.left * 1000;
  let last = Date.now(), gone = false;
  for (const e of ['pointerdown', 'pointermove', 'keydown', 'wheel', 'input']) {
    window.addEventListener(e, () => { last = Date.now(); }, { capture: true, passive: true });
  }
  const look = () => {
    const secs = (Math.min(last + FOREIGN.idle * 1000, end) - Date.now()) / 1000;
    const btn = document.getElementById('signout-btn');
    if (btn) btn.textContent = 'Sign out · ' + Math.max(0, Math.ceil(secs / 60)) + ' min';
    if (secs > 0 || gone) return;
    gone = true;
    const f = document.createElement('form');
    f.method = 'post';
    f.action = '/auth/logout';
    f.innerHTML = '<input type="hidden" name="how" value="erase">';
    document.body.append(f);
    f.submit();
  };
  setInterval(look, 5000);
  document.addEventListener('visibilitychange', look);
  document.addEventListener('DOMContentLoaded', look);
})();
