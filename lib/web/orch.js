// orch.js — Orchestration controls overlay.
(function (root) {
  'use strict';

  let orchInterval = null;
  const ORCH_TOGGLES = [
    ['enabled', 'Orchestration', true],
    ['auto_nudge', 'Auto-nudge', false],
    ['auto_spawn', 'Auto-spawn', false],
    ['auto_merge', 'Auto-merge', false],
  ];

  function esc(s) {
    if (typeof ClankerUtils !== 'undefined' && ClankerUtils.escapeHtml) return ClankerUtils.escapeHtml(s);
    if (s == null) return '';
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }
  function escJs(s) {
    if (typeof ClankerUtils !== 'undefined' && ClankerUtils.escapeJsSingle) return ClankerUtils.escapeJsSingle(s);
    return esc(s);
  }
  function _updateFab() {
    if (typeof ClankerUtils !== 'undefined' && ClankerUtils.updateFab) ClankerUtils.updateFab();
    else if (typeof updateFab === 'function') updateFab();
  }

  function openOrch() {
    const ov = document.getElementById('orch-overlay');
    if (ov) ov.classList.add('open');
    _updateFab();
    orchRefresh();
    if (orchInterval) clearInterval(orchInterval);
    orchInterval = setInterval(() => { if (!document.hidden) orchRefresh(); }, 4000);
  }

  function closeOrch() {
    const ov = document.getElementById('orch-overlay');
    if (ov) ov.classList.remove('open');
    _updateFab();
    if (orchInterval) { clearInterval(orchInterval); orchInterval = null; }
  }

  async function orchRefresh() {
    try {
      const r = await fetch('/api/orch');
      if (!r.ok) return;
      const d = await r.json();
      if (!d.available) {
        const el = document.getElementById('orch-toggles');
        if (el) el.innerHTML = '<span class="orch-hint">orchestration package unavailable</span>';
        return;
      }
      renderOrch(d);
    } catch (e) {}
  }

  function renderOrch(d) {
    const cfg = d.config || {};
    const togglesEl = document.getElementById('orch-toggles');
    if (togglesEl) {
      togglesEl.innerHTML = ORCH_TOGGLES.map(([k, label, master]) => {
        const on = !!cfg[k];
        return `<span class="orch-toggle ${master ? 'master' : ''} ${on ? 'on' : ''}" onclick="orchSet('${escJs(k)}', ${!on})">${esc(label)}: ${on ? 'ON' : 'off'}</span>`;
      }).join('')
        + ` <span class="orch-toggle">max <input class="orch-num" type="number" min="1" max="32" value="${parseInt(cfg.max_parallel, 10) || 4}" onchange="orchSet('max_parallel', parseInt(this.value, 10) || 4)"></span>`
        + ` <span class="orch-toggle">nudge risk≤ <select class="orch-num" style="width:auto" onchange="orchSet('nudge_risk_max', this.value)">${['allow', 'review', 'confirm', 'block'].map(o => `<option value="${o}" ${cfg.nudge_risk_max === o ? 'selected' : ''}>${o}</option>`).join('')}</select></span>`;
    }
    const hintEl = document.getElementById('orch-hint');
    if (hintEl) {
      hintEl.textContent = cfg.enabled
        ? (cfg.auto_nudge
            ? 'Auto-nudge ON: routine waiting sessions are auto-continued (risk-gated; never on confirm/block actions).'
            : 'Read-only supervision. Turn on auto-nudge / auto-spawn / auto-merge to let it act.')
        : 'Orchestration is OFF. Turn it on for read-only supervision; the act-on-sessions toggles stay off until you enable them.';
    }
    const sessions = (d.sessions || []).filter(s => ['pending', 'running', 'waiting', 'idle', 'stale'].includes(s.state));
    const fleetEl = document.getElementById('orch-fleet');
    if (fleetEl) {
      fleetEl.innerHTML = sessions.length ? sessions.map(s => `
        <div class="orch-row">
          <span class="session-badge ${esc(s.state)}" style="font-size:9px;padding:2px 7px">${esc(s.state)}</span>
          <span style="flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(String(s.id || '').slice(0, 8))} · ${esc(s.project || '-')} · ${esc(String(s.task || '').slice(0, 60))}</span>
          <button type="button" class="orch-toggle" onclick="orchStop('${escJs(s.id)}')">stop</button>
        </div>`).join('') : '<div class="orch-hint">no active sessions</div>';
    }
    const bl = d.backlog || [];
    const blEl = document.getElementById('orch-backlog');
    if (blEl) {
      blEl.innerHTML = bl.length ? bl.map(b =>
        `<div class="orch-row"><span style="flex:1">${esc(String(b.task || '').slice(0, 70))}</span><span class="orch-hint">${esc(b.project || '')}</span></div>`
      ).join('') : '<div class="orch-hint">empty</div>';
    }
  }

  async function orchSet(key, val) {
    try {
      const r = await fetch('/api/orch/config', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ [key]: val }),
      });
      if (r.ok) orchRefresh();
    } catch (e) {}
  }

  async function orchSpawn() {
    const taskEl = document.getElementById('orch-task');
    const projEl = document.getElementById('orch-project');
    const headEl = document.getElementById('orch-headless');
    const task = taskEl ? taskEl.value.trim() : '';
    if (!task) return;
    const project = projEl ? projEl.value.trim() : '';
    const headless = !!(headEl && headEl.checked);
    try {
      const r = await fetch('/api/orch/spawn', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ task, project, headless }),
      });
      const d = await r.json();
      if (d.error) alert('Spawn failed: ' + d.error);
      else {
        if (taskEl) taskEl.value = '';
        orchRefresh();
      }
    } catch (e) { alert('spawn error'); }
  }

  async function orchStop(id) {
    try {
      await fetch('/api/orch/session/' + encodeURIComponent(id) + '/stop', { method: 'POST' });
      orchRefresh();
    } catch (e) {}
  }

  if (typeof ClankerUtils !== 'undefined' && ClankerUtils.bindBackdropDismiss) {
    ClankerUtils.bindBackdropDismiss('orch-overlay', closeOrch);
  }

  if (root) {
    root.openOrch = openOrch;
    root.closeOrch = closeOrch;
    root.orchRefresh = orchRefresh;
    root.renderOrch = renderOrch;
    root.orchSet = orchSet;
    root.orchSpawn = orchSpawn;
    root.orchStop = orchStop;
  }
})(typeof window !== 'undefined' ? window : null);
