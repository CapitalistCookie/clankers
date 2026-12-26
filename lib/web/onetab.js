// onetab.js — a tap on a ping shows its session, and leaves one clanker tab, not one more.
// A browser opens each ping in a new tab, and a page cannot bring an older tab to the front.
//   Installed app: the browser gives the link to the open window (launch_handler in the
//     manifest), and the window shows the session without a reload.
//   Plain tab: the new tab stays, takes the drafts of the older clanker tabs, and they close.
//     A page may close its own tab only while the tab has one history entry (tested 2026-12-24,
//     Chrome 149 on Android). So live.js adds no entry in such a tab: a CloseWatcher gives Back
//     its work there, and without one (desktop) the X closes the session.
(function () {
  'use strict';
  const mq = (q) => window.matchMedia(q).matches;
  const app = mq('(display-mode: standalone)') || navigator.standalone === true;
  const linked = (!!_urlSession() || location.hash === '#signout') && !history.state;         // opened by a ping, not a reload or Back
  const me = Date.now() + '-' + Math.random();
  let watcher = null;

  // ── Back without a history entry ──
  // Chrome on Android also skips an entry that a page adds before you touch it: Back would leave the app.
  const backWorks = () => 'CloseWatcher' in window && isTouch();   // with a keyboard, Esc would close it too
  const single = () => history.length === 1 && (linked || backWorks());
  function sessionOpens() {
    if (watcher || !single() || !backWorks()) return;
    try { watcher = new CloseWatcher(); } catch (e) { return; }
    watcher.onclose = () => { watcher = null; if (liveName) closeTerminal(); };
  }
  function sessionCloses() { const w = watcher; watcher = null; if (w) w.destroy(); }
  // True: put the session into the entry that is there.
  const keepEntry = () => single() && (!location.hash || !!_urlSession());
  window.oneTab = { sessionOpens, sessionCloses, keepEntry };

  // ── Installed app: the link of a ping arrives here ──
  let firstLaunch = true;
  if ('launchQueue' in window) launchQueue.setConsumer((launch) => {
    const first = firstLaunch; firstLaunch = false;
    const target = String((launch && launch.targetURL) || '');
    if (/#signout$/.test(target)) { openSignOut(); return; }
    const m = /#s=([^&]+)$/.exec(target) || /[?&]s=([^&#]+)/.exec(target);
    let name = '';
    try { name = m ? decodeURIComponent(m[1]) : ''; } catch (e) { return; }
    if (name && (first ? name !== _urlSession() : name !== liveName)) openTerminal(name);
  });

  // ── Plain tabs ──
  if (app || !('BroadcastChannel' in window)) return;
  const others = new BroadcastChannel('clanker-tabs');
  const drafts = () => Object.entries(boxes).filter(([, b]) => b.draft).map(([n, b]) => [n, b.draft]);
  const unfinished = () => (uplink && uplink.pending() > 0) || Object.values(boxes).some(b => b.failed || b.stash);
  others.onmessage = (e) => {
    const m = e.data || {};
    if (m.is === 'new') {
      if (document.hidden && history.length === 1 && !unfinished()) others.postMessage({ is: 'drafts', to: m.from, from: me, drafts: drafts() });
    } else if (m.to !== me) {
      return;
    } else if (m.is === 'drafts') {
      m.drafts.forEach(([n, text]) => {
        const mine = _box(n).draft;
        if (mine !== text) _setDraft(n, mine ? text + String.fromCharCode(10) + mine : text);
      });
      others.postMessage({ is: 'taken', to: m.from });
    } else if (m.is === 'taken' && document.hidden) window.close();
  };
  if (linked) others.postMessage({ is: 'new', from: me });
})();
