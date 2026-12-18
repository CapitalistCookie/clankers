// app.js — Historical analytics renderer with honest 7d/14d/30d/90d range filtering.
// Self-contained (no dependency on utils.js) so standalone dashboard.html works over file://.

// ─── State ───
let activeProject = null;
let dateRange = 30;
let projectSort = { col: 'cost', dir: -1 };

// ─── Escaping (XSS-safe HTML & JS attribute strings) ───
function escHtml(s) {
  if (s == null) return '';
  return String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function escJsStr(s) {
  if (s == null) return '';
  return String(s)
    .replace(/\\/g, '\\\\')
    .replace(/'/g, '\\x27')
    .replace(/"/g, '&quot;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/&/g, '&amp;')
    .replace(/\r/g, '\\r')
    .replace(/\n/g, '\\n');
}

// ─── Daily Rollup Normalization & Range Aggregation ───
function _addMap(dst, src) {
  if (!src || typeof src !== 'object') return;
  for (const [k, v] of Object.entries(src)) {
    const n = +v || 0;
    if (n) dst[k] = (dst[k] || 0) + n;
  }
}

function _tokensMOf(entry) {
  if (!entry || typeof entry !== 'object') return 0;
  if (typeof entry.tokens_m === 'number') return entry.tokens_m;
  const tt = entry.token_types || entry.tokens;
  if (tt && typeof tt === 'object') {
    let sum = 0;
    for (const v of Object.values(tt)) sum += (+v || 0);
    return sum / 1e6;
  }
  return (+entry.tokens || 0) / 1e6;
}

function _normalizeRollups(raw) {
  if (!raw) return null;
  const byDate = {};
  const ensureDay = (date) => {
    if (!byDate[date]) {
      byDate[date] = {
        date,
        sessions: 0, hours: 0, errors: 0, cost: 0, tokens_m: 0,
        tools: {}, by_hour: {}, token_types: {}, versions: {},
        projects: {},
      };
    }
    return byDate[date];
  };
  const mergeBucket = (dst, src) => {
    dst.sessions += (+src.sessions || 0);
    dst.hours += (typeof src.hours === 'number' ? src.hours : (+src.duration_s || 0) / 3600);
    dst.errors += (+src.errors || 0);
    dst.cost += (+src.cost || 0);
    dst.tokens_m += _tokensMOf(src);
    _addMap(dst.tools, src.tools || src.tool_uses);
    _addMap(dst.by_hour, src.by_hour || src.temporal);
    _addMap(dst.token_types, src.token_types || (typeof src.tokens === 'object' ? src.tokens : null));
    _addMap(dst.versions, src.versions || src.model_versions);
  };

  if (Array.isArray(raw)) {
    for (const item of raw) {
      if (!item || !item.date) continue;
      const day = ensureDay(String(item.date).slice(0, 10));
      if (item.project && !item.projects) {
        // Flat {date, project, ...} row
        if (!day.projects[item.project]) {
          day.projects[item.project] = {
            sessions: 0, hours: 0, errors: 0, cost: 0, tokens_m: 0,
            tools: {}, by_hour: {}, token_types: {}, versions: {},
          };
        }
        mergeBucket(day.projects[item.project], item);
        mergeBucket(day, item);
      } else {
        // Nested {date, ..., projects: {proj: {...}}}
        mergeBucket(day, item);
        const pm = item.projects || item.by_project;
        if (pm && typeof pm === 'object') {
          for (const [pname, pval] of Object.entries(pm)) {
            if (!day.projects[pname]) {
              day.projects[pname] = {
                sessions: 0, hours: 0, errors: 0, cost: 0, tokens_m: 0,
                tools: {}, by_hour: {}, token_types: {}, versions: {},
              };
            }
            mergeBucket(day.projects[pname], pval);
          }
          // If top-level totals weren't populated, sum from projects
          if (!day.sessions && Object.keys(day.projects).length) {
            for (const pval of Object.values(day.projects)) mergeBucket(day, pval);
          }
        }
      }
    }
  } else if (typeof raw === 'object') {
    // Dict keyed by YYYY-MM-DD
    for (const [dateKey, item] of Object.entries(raw)) {
      if (!item || !/^\d{4}-\d{2}-\d{2}/.test(dateKey)) continue;
      const day = ensureDay(dateKey.slice(0, 10));
      mergeBucket(day, item);
      const pm = item.projects || item.by_project;
      if (pm && typeof pm === 'object') {
        for (const [pname, pval] of Object.entries(pm)) {
          if (!day.projects[pname]) {
            day.projects[pname] = {
              sessions: 0, hours: 0, errors: 0, cost: 0, tokens_m: 0,
              tools: {}, by_hour: {}, token_types: {}, versions: {},
            };
          }
          mergeBucket(day.projects[pname], pval);
        }
        if (!day.sessions && Object.keys(day.projects).length) {
          for (const pval of Object.values(day.projects)) mergeBucket(day, pval);
        }
      }
    }
  }
  const list = Object.values(byDate).sort((a, b) => a.date.localeCompare(b.date));
  return list.length ? list : null;
}

const _ROLLUPS = _normalizeRollups(typeof D !== 'undefined' && D ? D.daily_rollups : null);
const _ARCH_BY_PROJ = {};
if (typeof D !== 'undefined' && D && Array.isArray(D.projects)) {
  D.projects.forEach(p => { if (p && p.name) _ARCH_BY_PROJ[p.name] = p.archetype || ''; });
}

function _anchorDateStr() {
  if (typeof D !== 'undefined' && D && D.generated_at) return String(D.generated_at).slice(0, 10);
  if (_ROLLUPS && _ROLLUPS.length) return _ROLLUPS[_ROLLUPS.length - 1].date;
  return new Date().toISOString().slice(0, 10);
}

function _shiftDate(isoDate, deltaDays) {
  const dt = new Date(isoDate + 'T00:00:00Z');
  dt.setUTCDate(dt.getUTCDate() + deltaDays);
  return dt.toISOString().slice(0, 10);
}

function _calcDelta(cur, prev) {
  if (!prev || prev <= 0) return null;
  return Math.round(((cur - prev) / prev) * 1000) / 10;
}

let _scopedCache = null;
function getScopedData() {
  if (_scopedCache && _scopedCache.range === dateRange && _scopedCache.project === activeProject) {
    return _scopedCache.data;
  }
  const anchor = _anchorDateStr();
  const curStart = _shiftDate(anchor, -(dateRange - 1));
  const prevEnd = _shiftDate(curStart, -1);
  const prevStart = _shiftDate(prevEnd, -(dateRange - 1));

  if (_ROLLUPS) {
    const curDays = _ROLLUPS.filter(d => d.date >= curStart && d.date <= anchor);
    const prevDays = _ROLLUPS.filter(d => d.date >= prevStart && d.date <= prevEnd);

    const aggWindow = (days, projFilter) => {
      const out = {
        sessions: 0, hours: 0, errors: 0, cost: 0, tokens_m: 0,
        tools: {}, by_hour: {}, token_types: {}, versions: {},
        timeline: [], projectsMap: {},
      };
      for (const day of days) {
        const src = projFilter ? (day.projects && day.projects[projFilter]) : day;
        if (src) {
          out.sessions += src.sessions;
          out.hours += src.hours;
          out.errors += src.errors;
          out.cost += src.cost;
          out.tokens_m += src.tokens_m;
          _addMap(out.tools, src.tools);
          _addMap(out.by_hour, src.by_hour);
          _addMap(out.token_types, src.token_types);
          _addMap(out.versions, src.versions);
          if (src.sessions > 0 || src.errors > 0 || src.hours > 0) {
            out.timeline.push({
              date: day.date,
              sessions: src.sessions,
              errors: src.errors,
              hours: Math.round(src.hours * 10) / 10,
              cost: Math.round(src.cost * 100) / 100,
            });
          }
        }
        // Always aggregate per-project table for the selected date range
        for (const [pname, pval] of Object.entries(day.projects || {})) {
          if (!out.projectsMap[pname]) {
            out.projectsMap[pname] = {
              name: pname,
              archetype: _ARCH_BY_PROJ[pname] || '',
              sessions: 0, hours: 0, errors: 0, cost: 0, tokens_m: 0,
            };
          }
          const pm = out.projectsMap[pname];
          pm.sessions += pval.sessions;
          pm.hours += pval.hours;
          pm.errors += pval.errors;
          pm.cost += pval.cost;
          pm.tokens_m += pval.tokens_m;
        }
      }
      return out;
    };

    const cur = aggWindow(curDays, activeProject);
    const prev = aggWindow(prevDays, activeProject);
    const hasPrev = prevDays.length > 0 && prev.sessions > 0;
    let versions = cur.versions;
    let versionsAllProjects = false;
    if (activeProject && !Object.keys(versions).length) {
      versions = {};
      for (const day of curDays) _addMap(versions, day.versions);
      versionsAllProjects = true;
    }

    const projects = Object.values(cur.projectsMap).map(p => ({
      name: p.name,
      archetype: p.archetype,
      sessions: p.sessions,
      errors: p.errors,
      error_rate: p.sessions > 0 ? Math.round((p.errors / p.sessions) * 10) / 10 : 0,
      hours: Math.round(p.hours * 10) / 10,
      cost: Math.round(p.cost * 100) / 100,
      tokens_m: Math.round(p.tokens_m * 10) / 10,
    }));

    const data = {
      hasRollups: true,
      curStart,
      summary: {
        sessions: cur.sessions,
        hours: Math.round(cur.hours * 10) / 10,
        errors: cur.errors,
        cost: Math.round(cur.cost * 100) / 100,
        tokens_m: Math.round(cur.tokens_m * 10) / 10,
        projects: activeProject ? 1 : projects.length,
        deltas: hasPrev ? {
          sessions: _calcDelta(cur.sessions, prev.sessions),
          hours: _calcDelta(cur.hours, prev.hours),
          errors: _calcDelta(cur.errors, prev.errors),
          cost: _calcDelta(cur.cost, prev.cost),
          tokens_m: _calcDelta(cur.tokens_m, prev.tokens_m),
        } : {},
        deltaWindow: dateRange + 'd',
      },
      projects,
      tools: cur.tools,
      timeline: cur.timeline,
      by_hour: cur.by_hour,
      token_types: cur.token_types,
      model_versions: versions,
      versionsAllProjects,
    };
    _scopedCache = { range: dateRange, project: activeProject, data };
    return data;
  }

  // Legacy fallback (snapshots without D.daily_rollups)
  const rawTl = activeProject && D.per_project_timeline && D.per_project_timeline[activeProject]
    ? D.per_project_timeline[activeProject]
    : (D.sessions_timeline || []);
  const timeline = rawTl.filter(d => d.date >= curStart);
  const p = activeProject ? (D.projects || []).find(x => x.name === activeProject) : null;
  const s = D.summary || {};
  const data = {
    hasRollups: false,
    curStart,
    summary: p ? {
      sessions: p.sessions || 0,
      hours: p.hours || 0,
      errors: p.errors || 0,
      cost: p.cost || 0,
      tokens_m: p.tokens_m || 0,
      projects: 1,
      deltas: {},
      deltaWindow: '7d',
    } : {
      sessions: s.total_sessions || 0,
      hours: s.total_hours || 0,
      errors: s.total_errors || 0,
      cost: s.total_cost || 0,
      tokens_m: s.total_tokens_m || 0,
      projects: s.projects || 0,
      deltas: s.deltas || {},
      deltaWindow: '7d',
    },
    projects: (D.projects || []).slice(),
    tools: (activeProject && D.per_project_tools && D.per_project_tools[activeProject])
      ? D.per_project_tools[activeProject]
      : (D.tool_breakdown || {}),
    timeline,
    by_hour: (activeProject && D.per_project_temporal && D.per_project_temporal[activeProject])
      ? D.per_project_temporal[activeProject]
      : ((D.temporal && D.temporal.by_hour) || {}),
    token_types: D.token_types || {},
    model_versions: D.model_versions || {},
  };
  _scopedCache = { range: dateRange, project: activeProject, data };
  return data;
}

// ─── Formatters ───
function fmtNum(n) { return (+n || 0).toLocaleString(undefined, { maximumFractionDigits: 0 }); }
function fmtHours(n) {
  n = +n || 0;
  return n >= 100 ? Math.round(n).toLocaleString() : n.toFixed(1);
}
function fmtMoney(n) {
  n = +n || 0;
  if (n >= 1e6) return '$' + (n / 1e6).toFixed(1) + 'M';
  if (n >= 1e3) return '$' + (n / 1e3).toFixed(1) + 'k';
  if (n >= 10 || n === 0) return '$' + n.toFixed(0);
  return '$' + n.toFixed(2);
}
function fmtTokM(m) {
  m = +m || 0;
  if (m >= 1e3) return (m / 1e3).toFixed(1) + 'B';
  if (m >= 1) return Math.round(m) + 'M';
  return Math.round(m * 1e3) + 'k';
}

// Polarity:
//  - 'lower-better' (ERRORS): rising is bad (red), falling is good (green)
//  - 'cost' (EST. COST): rising is warn (amber), falling is good (green)
//  - 'neutral' (SESSIONS, HOURS, TOKENS): informational neutral tone (never alarming red)
function formatDelta(d, polarity, winLabel) {
  if (d === null || d === undefined || isNaN(d)) return '';
  const sign = d > 0 ? '+' : '';
  let cls = 'delta-flat';
  if (d !== 0) {
    if (polarity === 'lower-better') cls = d > 0 ? 'delta-bad' : 'delta-good';
    else if (polarity === 'cost') cls = d > 0 ? 'delta-warn' : 'delta-good';
    else cls = 'delta-info';
  }
  const suffix = winLabel ? ' vs prior ' + escHtml(winLabel) : '';
  return `<span class="delta ${cls}">${sign}${d}%${suffix}</span>`;
}

// ─── Render: Meta ───
function renderMeta() {
  const el = document.getElementById('meta');
  if (!el) return;
  const gen = (D.generated_at || '').slice(0, 16).replace('T', ' ');
  const s = D.summary || {};
  el.innerHTML = `
    Generated ${escHtml(gen)} UTC<br>
    ${fmtNum(s.total_sessions)} sessions / ${fmtNum(s.projects)} projects (90d)
  `;
}

// ─── Render: Filter Bar ───
function renderFilterBar() {
  document.querySelectorAll('.filter-btn').forEach(btn => {
    const days = parseInt(btn.textContent, 10);
    btn.classList.toggle('active', days === dateRange);
  });
  const tag = document.getElementById('project-filter');
  if (!tag) return;
  if (activeProject) {
    tag.classList.add('visible');
    const fn = document.getElementById('filter-name');
    if (fn) fn.textContent = activeProject;
  } else {
    tag.classList.remove('visible');
  }
}

function _setRangeSub(id, text) {
  const el = document.getElementById(id);
  if (el) el.textContent = text;
}

// ─── Render: Stats ───
function renderStats() {
  const scoped = getScopedData();
  const s = scoped.summary;
  const d = s.deltas || {};
  const win = s.deltaWindow;
  const el = document.getElementById('stats');
  if (!el) return;
  el.innerHTML = [
    ['SESSIONS', fmtNum(s.sessions), '', d.sessions, 'neutral'],
    ['HOURS', fmtHours(s.hours), '', d.hours, 'neutral'],
    ['ERRORS', fmtNum(s.errors), s.errors > 100 ? 'alert' : '', d.errors, 'lower-better'],
    ['EST. COST', fmtMoney(s.cost), s.cost > 500 ? 'warn' : '', d.cost, 'cost'],
    ['TOKENS', fmtTokM(s.tokens_m), '', d.tokens_m, 'neutral'],
    ['PROJECTS', fmtNum(s.projects), activeProject ? '' : 'good', undefined, 'neutral'],
  ].map(([l, v, c, delta, pol]) => `
    <div class="stat-cell">
      <div class="label">${l}</div>
      <div class="value ${c}">${v}</div>
      ${delta !== undefined ? formatDelta(delta, pol, win) : ''}
    </div>
  `).join('');
}

// ─── Render: Projects Table (sortable) ───
function sortProjects(col) {
  if (projectSort.col === col) projectSort.dir *= -1;
  else { projectSort.col = col; projectSort.dir = col === 'name' || col === 'archetype' ? 1 : -1; }
  renderProjects();
}

function renderProjects() {
  const scoped = getScopedData();
  _setRangeSub('projects-range', scoped.hasRollups ? '(' + dateRange + 'd)' : '');
  const sorted = [...scoped.projects].sort((a, b) => {
    const av = a[projectSort.col], bv = b[projectSort.col];
    if (typeof av === 'string' || typeof bv === 'string') {
      return projectSort.dir * String(av || '').localeCompare(String(bv || ''));
    }
    return projectSort.dir * ((+av || 0) - (+bv || 0));
  });

  // Update header sort indicators (always shows active arrow on initial load too)
  document.querySelectorAll('#project-header th').forEach(th => {
    const col = th.dataset.col;
    if (!col) return;
    const arrow = col === projectSort.col ? (projectSort.dir > 0 ? ' \u25B4' : ' \u25BE') : '';
    th.textContent = th.dataset.label + arrow;
    th.setAttribute('aria-sort', col === projectSort.col ? (projectSort.dir > 0 ? 'ascending' : 'descending') : 'none');
  });

  const tbody = document.getElementById('projects');
  if (!tbody) return;
  tbody.innerHTML = sorted.map(p => `
    <tr class="clickable ${activeProject === p.name ? 'active-project' : ''}"
        onclick="setProject('${escJsStr(p.name)}')">
      <td style="color:var(--accent-cream)">${escHtml(p.name)}</td>
      <td style="color:var(--text-muted);font-size:10px">${escHtml(p.archetype)}</td>
      <td class="num">${fmtNum(p.sessions)}</td>
      <td class="num ${p.error_rate > 20 ? 'err' : p.error_rate > 10 ? 'wrn' : ''}">${p.error_rate}</td>
      <td class="num">${p.hours}</td>
      <td class="num ${p.cost > 500 ? 'err' : p.cost > 100 ? 'wrn' : ''}">${fmtMoney(p.cost)}</td>
    </tr>
  `).join('') || '<tr><td colspan="6" class="no-data">No project activity in range</td></tr>';
}

// ─── Render: Tool Usage ───
function renderTools() {
  const scoped = getScopedData();
  _setRangeSub('tools-range', scoped.hasRollups ? '(' + dateRange + 'd)' : '');
  const entries = Object.entries(scoped.tools || {}).sort((a, b) => b[1] - a[1]).slice(0, 10);
  const maxTool = entries.length ? entries[0][1] : 1;
  const el = document.getElementById('tools');
  if (!el) return;
  el.innerHTML = entries.map(([t, c]) => `
    <div class="bar-row">
      <div class="bar-label" title="${escHtml(t)}">${escHtml(t)}</div>
      <div class="bar-track"><div class="bar-fill tool" style="width:${(c / maxTool * 100).toFixed(1)}%"></div></div>
      <div class="bar-value">${fmtNum(c)}</div>
    </div>
  `).join('') || '<div class="no-data">No tool data</div>';
}

// ─── Render: Timeline (sqrt scaling) ───
function renderTimeline() {
  const scoped = getScopedData();
  const tl = scoped.timeline;
  _setRangeSub('timeline-range', '(' + dateRange + 'd)');
  const tlEl = document.getElementById('timeline');
  const lblEl = document.getElementById('timeline-labels');
  if (!tlEl || !lblEl) return;
  if (!tl.length) {
    tlEl.innerHTML = '<div class="no-data">No sessions in range</div>';
    lblEl.innerHTML = '';
    return;
  }
  const maxSess = Math.max(...tl.map(d => d.sessions), 1);
  const sqrtMax = Math.sqrt(maxSess);
  tlEl.innerHTML = tl.map(d => {
    const pct = (Math.sqrt(d.sessions) / sqrtMax) * 100;
    const tip = `${d.date}: ${d.sessions} sess, ${d.errors} err, ${d.hours}h`;
    return `<div class="timeline-bar" style="height:${Math.max(pct, 3).toFixed(1)}%"
         data-tip="${escHtml(tip)}"></div>`;
  }).join('');
  const step = Math.max(1, Math.ceil(tl.length / 7));
  lblEl.innerHTML = tl
    .filter((_, i) => i % step === 0 || i === tl.length - 1)
    .map(d => `<span>${escHtml(d.date.slice(5))}</span>`).join('');
}

// ─── Render: Error Trend (SVG) ───
function renderErrorTrend() {
  const scoped = getScopedData();
  const tl = scoped.timeline;
  _setRangeSub('error-range', '(' + dateRange + 'd)');
  const el = document.getElementById('error-trend');
  if (!el) return;
  if (tl.length < 2) {
    el.innerHTML = '<div class="no-data">Need 2+ days of data</div>';
    return;
  }

  const w = 600, h = 180;
  const pad = { t: 15, r: 10, b: 28, l: 42 };
  const pw = w - pad.l - pad.r;
  const ph = h - pad.t - pad.b;

  const errors = tl.map(d => d.errors);
  const maxErr = Math.max(...errors, 1);

  const points = tl.map((d, i) => ({
    x: pad.l + (i / (tl.length - 1)) * pw,
    y: pad.t + ph - (d.errors / maxErr) * ph,
  }));

  const linePath = points.map((p, i) => (i === 0 ? 'M' : 'L') + p.x.toFixed(1) + ',' + p.y.toFixed(1)).join(' ');
  const areaPath = linePath + ' L' + points[points.length - 1].x.toFixed(1) + ',' + (pad.t + ph) + ' L' + points[0].x.toFixed(1) + ',' + (pad.t + ph) + ' Z';

  const gridLines = [0, 0.25, 0.5, 0.75, 1].map(frac => {
    const y = pad.t + ph * (1 - frac);
    const val = Math.round(maxErr * frac);
    return `<line x1="${pad.l}" y1="${y}" x2="${w - pad.r}" y2="${y}" stroke="var(--border)" stroke-opacity="0.3" stroke-dasharray="${frac === 0 ? 'none' : '2,3'}"/>
      <text x="${pad.l - 5}" y="${y + 3}" text-anchor="end" fill="var(--text-muted)" font-size="9">${val}</text>`;
  }).join('');

  const step = Math.max(1, Math.ceil(tl.length / 6));
  const xLabels = tl.map((d, i) => {
    if (i % step !== 0 && i !== tl.length - 1) return '';
    const x = pad.l + (i / (tl.length - 1)) * pw;
    return `<text x="${x}" y="${h - 4}" text-anchor="middle" fill="var(--text-muted)" font-size="8">${escHtml(d.date.slice(5))}</text>`;
  }).join('');

  const dots = points.map((p, i) =>
    `<circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="2.5" fill="var(--accent-red)" opacity="0.75">
      <title>${escHtml(tl[i].date)}: ${tl[i].errors} errors</title>
    </circle>`
  ).join('');

  el.innerHTML = `
    <svg class="svg-chart" viewBox="0 0 ${w} ${h}">
      <defs>
        <linearGradient id="err-grad" x1="0" y1="0" x2="0" y2="1">
          <stop offset="0%" stop-color="var(--accent-red)" stop-opacity="0.35"/>
          <stop offset="100%" stop-color="var(--accent-red)" stop-opacity="0.03"/>
        </linearGradient>
      </defs>
      ${gridLines}
      <path d="${areaPath}" fill="url(#err-grad)"/>
      <path d="${linePath}" fill="none" stroke="var(--accent-red)" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"/>
      ${dots}
      ${xLabels}
    </svg>
  `;
}

// ─── Render: Cost Chart ───
function renderCostChart() {
  const scoped = getScopedData();
  _setRangeSub('cost-range', scoped.hasRollups ? '(' + dateRange + 'd)' : '');
  const projects = activeProject
    ? scoped.projects.filter(p => p.name === activeProject)
    : scoped.projects.filter(p => p.cost > 0).sort((a, b) => b.cost - a.cost).slice(0, 10);
  const maxCost = projects.length ? Math.max(...projects.map(p => p.cost), 0.01) : 1;
  const el = document.getElementById('cost-chart');
  if (!el) return;
  el.innerHTML = projects.map(p => `
    <div class="bar-row">
      <div class="bar-label" style="width:100px" title="${escHtml(p.name)}">${escHtml(p.name)}</div>
      <div class="bar-track"><div class="bar-fill cost" style="width:${(p.cost / maxCost * 100).toFixed(1)}%"></div></div>
      <div class="bar-value">${fmtMoney(p.cost)}</div>
    </div>
  `).join('') || '<div class="no-data">No cost data</div>';
}

// ─── Render: Proposals ───
function renderProposals() {
  const all = D.proposals || [];
  const filtered = activeProject
    ? all.filter(p => p.project === activeProject || (p.project && p.project.toLowerCase() === activeProject.toLowerCase()))
    : all;
  const el = document.getElementById('proposals');
  if (!el) return;
  const validStatus = s => (s === 'pending' || s === 'accepted' || s === 'rejected') ? s : 'pending';
  el.innerHTML = filtered.slice(0, 8).map(p => `
    <div class="proposal">
      <span class="proposal-status ${validStatus(p.status)}">${escHtml(p.status)}</span>
      <div>
        <div class="proposal-text">${escHtml(p.description)}</div>
        <div class="proposal-meta">${escHtml(p.project)} · ${escHtml(p.type)} · ${escHtml(p.timestamp)}</div>
      </div>
    </div>
  `).join('') || '<div class="no-data">No proposals</div>';
}

// ─── Render: Recent Sessions ───
function renderRecent() {
  const scoped = getScopedData();
  _setRangeSub('recent-range', '(' + dateRange + 'd)');
  const all = D.recent_sessions || [];
  const filtered = all.filter(s => {
    if (activeProject && s.project !== activeProject) return false;
    if (s.date && s.date.slice(0, 10) < scoped.curStart) return false;
    return true;
  });
  const el = document.getElementById('recent');
  if (!el) return;
  el.innerHTML = filtered.slice(0, 10).map(s => `
    <tr>
      <td style="font-size:10px">${escHtml((s.date || '').slice(5, 16))}</td>
      <td style="color:var(--accent-cream)">${escHtml(s.project)}</td>
      <td class="num">${fmtNum(s.duration_m)}m</td>
      <td class="num ${s.errors > 5 ? 'err' : ''}">${fmtNum(s.errors)}</td>
      <td style="font-size:10px;color:var(--text-muted)">${escHtml(s.outcome)}</td>
    </tr>
  `).join('') || '<tr><td colspan="5" class="no-data">No sessions in range</td></tr>';
}

// ─── Render: Temporal ───
function renderTemporal() {
  const scoped = getScopedData();
  _setRangeSub('temporal-range', scoped.hasRollups ? '(UTC · ' + dateRange + 'd)' : '(UTC)');
  const hours = scoped.by_hour || {};
  const vals = Object.values(hours).map(v => +v || 0);
  const maxH = Math.max(...vals, 1);
  const el = document.getElementById('temporal');
  if (!el) return;
  el.innerHTML = Array.from({ length: 24 }, (_, i) => {
    const c = hours[i] || hours[String(i)] || 0;
    return `<div class="bar-row">
      <div class="bar-label" style="width:24px">${String(i).padStart(2, '0')}</div>
      <div class="bar-track"><div class="bar-fill hour" style="width:${(c / maxH * 100).toFixed(1)}%"></div></div>
      <div class="bar-value">${fmtNum(c)}</div>
    </div>`;
  }).join('');
}

// ─── Render: Token Breakdown ───
function renderTokens() {
  const scoped = getScopedData();
  _setRangeSub('tokens-range', scoped.hasRollups ? '(' + dateRange + 'd)' : '');
  const tt = scoped.token_types || {};
  const entries = Object.entries(tt).filter(([, v]) => (+v || 0) > 0);
  const el = document.getElementById('tokens');
  if (!el) return;
  if (!entries.length) {
    el.innerHTML = '<div class="no-data">No token data in range</div>';
    return;
  }
  const labels = { input: 'Input', output: 'Output', cache_read: 'Cache Read', cache_create: 'Cache Create' };
  const sorted = entries.sort((a, b) => b[1] - a[1]);
  const maxVal = sorted[0][1] || 1;
  const total = sorted.reduce((sum, [, v]) => sum + v, 0);
  el.innerHTML = sorted.map(([k, v]) => {
    const pct = total > 0 ? (v / total * 100).toFixed(1) : '0.0';
    const label = labels[k] || k;
    const display = v >= 1e9 ? (v / 1e9).toFixed(1) + 'B'
      : v >= 1e6 ? (v / 1e6).toFixed(1) + 'M'
      : v >= 1e3 ? (v / 1e3).toFixed(1) + 'K'
      : String(v);
    return `<div class="bar-row">
      <div class="bar-label" style="width:90px">${escHtml(label)}</div>
      <div class="bar-track"><div class="bar-fill token" style="width:${(v / maxVal * 100).toFixed(1)}%"></div></div>
      <div class="bar-value" style="width:82px">${display} (${pct}%)</div>
    </div>`;
  }).join('');
}

// ─── Render: Versions ───
function renderVersions() {
  const scoped = getScopedData();
  _setRangeSub('versions-range', scoped.hasRollups
    ? (scoped.versionsAllProjects ? '(all · ' + dateRange + 'd)' : '(' + dateRange + 'd)')
    : '');
  const entries = Object.entries(scoped.model_versions || {}).sort((a, b) => b[1] - a[1]).slice(0, 8);
  const maxV = entries.length ? Math.max(...entries.map(e => e[1]), 1) : 1;
  const el = document.getElementById('versions');
  if (!el) return;
  el.innerHTML = entries.map(([v, c]) => `
    <div class="bar-row">
      <div class="bar-label" title="${escHtml(v)}">${escHtml(v)}</div>
      <div class="bar-track"><div class="bar-fill highlight" style="width:${(c / maxV * 100).toFixed(1)}%"></div></div>
      <div class="bar-value">${fmtNum(c)}</div>
    </div>
  `).join('') || '<div class="no-data">No version data</div>';
}

// ─── Render: Wiki ───
function renderWiki() {
  const w = D.wiki || { total_articles: 0, total_words: 0, sections: {} };
  const el = document.getElementById('wiki');
  if (!el) return;
  el.innerHTML = `
    <div style="font-family:var(--font-mono);font-size:13px;color:var(--text-secondary);line-height:2">
      Articles: <span style="color:var(--accent-cream)">${fmtNum(w.total_articles)}</span><br>
      Words: <span style="color:var(--accent-cream)">${fmtNum(w.total_words)}</span><br>
      ${Object.entries(w.sections || {}).map(([s, d]) =>
        `${escHtml(s)}: ${fmtNum(d.articles)} articles`
      ).join('<br>')}
    </div>
  `;
}

// ─── Animate bars ───
function animateBars() {
  setTimeout(() => {
    document.querySelectorAll('.bar-fill').forEach(el => {
      const w = el.style.width;
      el.style.width = '0%';
      requestAnimationFrame(() => { el.style.width = w; });
    });
  }, 50);
}

// ─── Event Handlers ───
function setProject(name) {
  activeProject = activeProject === name ? null : name;
  _scopedCache = null;
  renderAll();
}

function setDateRange(days) {
  dateRange = days;
  _scopedCache = null;
  renderAll();
}

// ─── Render All ───
function renderAll() {
  renderMeta();
  renderFilterBar();
  renderStats();
  renderProjects();
  renderTools();
  renderErrorTrend();
  renderCostChart();
  renderTimeline();
  renderProposals();
  renderRecent();
  renderTemporal();
  renderTokens();
  renderVersions();
  renderWiki();
  animateBars();
}

if (typeof D !== 'undefined' && D && typeof document !== 'undefined') {
  renderAll();
}
