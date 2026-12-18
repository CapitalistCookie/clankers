// sysmon.js — Native System Monitor overlay with in-place DOM patching,
// balanced responsive grid, aligned bars, sortable process table, filter clear,
// stale-socket guards, and visibilitychange auto-reconnect.
(function (root) {
  'use strict';

  let sysmonWs = null;
  let sysmonSort = 'cpu';
  let sysmonSortDir = -1;
  let sysmonFilter = '';
  let sysmonReconnect = null;
  let _sysmonLast = null;
  let _sysmonNeedsReconnect = false;
  let _smBuilt = false;
  let _smCoreCount = 0;

  function esc(s) {
    if (typeof ClankerUtils !== 'undefined' && ClankerUtils.escapeHtml) {
      return ClankerUtils.escapeHtml(s);
    }
    if (s == null) return '';
    return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;');
  }

  function _updateFab() {
    if (typeof ClankerUtils !== 'undefined' && ClankerUtils.updateFab) ClankerUtils.updateFab();
    else if (typeof updateFab === 'function') updateFab();
  }

  function smBytes(n) {
    if (n == null) return '—';
    const u = ['B', 'K', 'M', 'G', 'T', 'P'];
    let i = 0;
    n = Math.abs(n);
    while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; }
    return (n >= 100 || i === 0 ? Math.round(n) : n.toFixed(1)) + u[i];
  }
  function smRate(n) { return smBytes(n) + '/s'; }
  function smCls(pct) { return pct >= 85 ? 'crit' : pct >= 60 ? 'warn' : ''; }
  function smDur(s) {
    s = Math.floor(s || 0);
    const d = Math.floor(s / 86400);
    const h = Math.floor((s % 86400) / 3600);
    const m = Math.floor((s % 3600) / 60);
    return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : `${m}m`;
  }

  function clampPct(p) {
    return Math.max(0, Math.min(100, +p || 0)).toFixed(1) + '%';
  }

  function openSysmon() {
    const ov = document.getElementById('sysmon-overlay');
    if (ov) ov.classList.add('open');
    _updateFab();
    connectSysmon();
  }

  function closeSysmon() {
    const ov = document.getElementById('sysmon-overlay');
    if (ov) ov.classList.remove('open');
    _updateFab();
    _sysmonNeedsReconnect = false;
    if (sysmonReconnect) { clearTimeout(sysmonReconnect); sysmonReconnect = null; }
    const ws = sysmonWs;
    sysmonWs = null;
    if (ws) { try { ws.close(); } catch (e) {} }
  }

  function connectSysmon() {
    _sysmonNeedsReconnect = false;
    if (sysmonReconnect) { clearTimeout(sysmonReconnect); sysmonReconnect = null; }
    const prev = sysmonWs;
    sysmonWs = null;
    if (prev) { try { prev.close(); } catch (e) {} }

    const proto = location.protocol === 'https:' ? 'wss:' : 'ws:';
    const ws = new WebSocket(`${proto}//${location.host}/ws/sysmon`);
    sysmonWs = ws;

    ws.onopen = () => {
      if (sysmonWs !== ws) return;
      const age = document.getElementById('sm-age');
      if (age) age.textContent = '● connecting';
    };
    ws.onmessage = (e) => {
      if (sysmonWs !== ws) return;
      let d;
      try { d = JSON.parse(e.data); } catch (err) { return; }
      if (d.error) { renderSysmonError(d.error); return; }
      renderSysmon(d);
    };
    ws.onclose = () => {
      if (sysmonWs !== ws) return; // stale socket guard
      const ov = document.getElementById('sysmon-overlay');
      if (!ov || !ov.classList.contains('open')) return;
      const age = document.getElementById('sm-age');
      if (age) age.textContent = '○ reconnecting';
      if (document.hidden) {
        _sysmonNeedsReconnect = true;
        return;
      }
      if (sysmonReconnect) clearTimeout(sysmonReconnect);
      sysmonReconnect = setTimeout(() => {
        sysmonReconnect = null;
        if (document.hidden) { _sysmonNeedsReconnect = true; return; }
        const openNow = document.getElementById('sysmon-overlay');
        if (openNow && openNow.classList.contains('open')) connectSysmon();
      }, 1500);
    };
    ws.onerror = () => {
      if (sysmonWs !== ws) return;
    };
  }

  function buildSkeleton() {
    const body = document.getElementById('sysmon-body');
    if (!body) return;
    body.innerHTML = `
      <div class="sm-card" id="sm-card-cpu">
        <h4>CPU <span class="sm-sub" id="sm-cpu-sub"></span></h4>
        <div class="sm-chips" id="sm-cpu-chips"></div>
        <div class="sm-bar-row">
          <span class="sm-lbl">all</span>
          <span class="sm-bar" id="sm-cpu-bar"><span id="sm-cpu-bar-fill" style="width:0%"></span></span>
          <span class="sm-val" id="sm-cpu-val">0%</span>
        </div>
        <div class="sm-cores" id="sm-cores"></div>
      </div>

      <div class="sm-card" id="sm-card-mem">
        <h4>Memory <span class="sm-sub" id="sm-mem-sub"></span></h4>
        <div class="sm-bar-row">
          <span class="sm-lbl">RAM</span>
          <span class="sm-bar" id="sm-ram-bar"><span id="sm-ram-bar-fill" style="width:0%"></span></span>
          <span class="sm-val" id="sm-ram-val">—</span>
        </div>
        <div class="sm-chips" id="sm-mem-chips" style="margin-top:6px"></div>
        <div class="sm-bar-row" id="sm-swap-row">
          <span class="sm-lbl">swap</span>
          <span class="sm-bar" id="sm-swap-bar"><span id="sm-swap-bar-fill" style="width:0%"></span></span>
          <span class="sm-val" id="sm-swap-val">none</span>
        </div>
      </div>

      <div class="sm-card" id="sm-card-gpu" style="display:none">
        <h4><span id="sm-gpu-title">GPU</span> <span class="sm-sub" id="sm-gpu-sub"></span></h4>
        <div id="sm-gpu-body"></div>
      </div>

      <div class="sm-card" id="sm-card-net">
        <h4>Network</h4>
        <div id="sm-net-body"></div>
      </div>

      <div class="sm-card" id="sm-card-disk">
        <h4>Disk</h4>
        <div id="sm-disk-io-wrap" style="display:none">
          <div class="sm-sec-lbl">I/O</div>
          <div id="sm-disk-io"></div>
        </div>
        <div id="sm-disk-fs-wrap" style="display:none">
          <div class="sm-sec-lbl" style="margin-top:8px">Filesystems</div>
          <div id="sm-disk-fs"></div>
        </div>
      </div>

      <div class="sm-card wide" id="sm-card-proc">
        <h4>Processes <span class="sm-sub" id="sm-proc-sub"></span></h4>
        <div class="sm-proc-ctl">
          <div class="sm-filter-wrap">
            <input id="sm-filter" type="text" placeholder="filter pid, user, cmd…" autocomplete="off" autocapitalize="off" spellcheck="false">
            <button type="button" id="sm-filter-clear" class="sm-filter-clear" title="Clear filter" aria-label="Clear process filter" style="display:none">&times;</button>
          </div>
          <button type="button" class="sm-sort-btn active" data-sm-sort="cpu" onclick="sysmonSetSort('cpu')">CPU</button>
          <button type="button" class="sm-sort-btn" data-sm-sort="mem" onclick="sysmonSetSort('mem')">MEM</button>
        </div>
        <div class="sm-proc-wrap" id="sm-proc-wrap">
          <table class="sm-proc">
            <thead>
              <tr id="sm-proc-head">
                <th data-col="pid" data-label="PID" class="sortable">PID</th>
                <th data-col="user" data-label="USER" class="sortable">USER</th>
                <th data-col="cpu" data-label="CPU%" class="num sortable">CPU%</th>
                <th data-col="mem" data-label="MEM%" class="num sortable">MEM%</th>
                <th data-col="rss" data-label="RSS" class="num sortable">RSS</th>
                <th data-col="cmd" data-label="COMMAND" class="sortable">COMMAND</th>
              </tr>
            </thead>
            <tbody id="sm-proc-tbody"></tbody>
          </table>
        </div>
      </div>
    `;

    const inp = document.getElementById('sm-filter');
    const clr = document.getElementById('sm-filter-clear');
    if (inp) {
      inp.value = sysmonFilter;
      inp.addEventListener('input', () => sysmonOnFilter(inp.value));
    }
    if (clr) {
      clr.style.display = sysmonFilter ? '' : 'none';
      clr.addEventListener('click', sysmonClearFilter);
    }
    const head = document.getElementById('sm-proc-head');
    if (head) {
      head.querySelectorAll('th[data-col]').forEach(th => {
        th.addEventListener('click', () => sysmonToggleColSort(th.dataset.col));
      });
    }
    _smBuilt = true;
    _smCoreCount = 0;
    updateSortUI();
  }

  function setBar(barId, fillId, valId, pct, valText) {
    const barEl = document.getElementById(barId);
    const fillEl = document.getElementById(fillId);
    const valEl = document.getElementById(valId);
    if (barEl) barEl.className = 'sm-bar ' + smCls(pct);
    if (fillEl) fillEl.style.width = clampPct(pct);
    if (valEl) valEl.textContent = valText;
  }

  function patchBarList(container, items, rowClass, labelClass) {
    if (!container) return;
    // Keyed in-place bar list so CSS bar transitions stay smooth
    const existing = {};
    Array.from(container.children).forEach(ch => {
      if (ch.dataset && ch.dataset.smKey) existing[ch.dataset.smKey] = ch;
    });
    const wanted = new Set();
    items.forEach(item => {
      wanted.add(item.key);
      let row = existing[item.key];
      if (!row) {
        row = document.createElement('div');
        row.className = 'sm-bar-row ' + (rowClass || '');
        row.dataset.smKey = item.key;
        const lbl = document.createElement('span');
        lbl.className = 'sm-lbl ' + (labelClass || '');
        const bar = document.createElement('span');
        bar.className = 'sm-bar';
        const fill = document.createElement('span');
        bar.appendChild(fill);
        const val = document.createElement('span');
        val.className = 'sm-val';
        row.appendChild(lbl);
        row.appendChild(bar);
        row.appendChild(val);
        container.appendChild(row);
      }
      const lbl = row.children[0];
      const bar = row.children[1];
      const fill = bar.firstElementChild;
      const val = row.children[2];
      lbl.textContent = item.label;
      if (item.title) lbl.title = item.title;
      bar.className = 'sm-bar ' + smCls(item.pct);
      fill.style.width = clampPct(item.pct);
      val.textContent = item.val;
    });
    Array.from(container.children).forEach(ch => {
      if (!ch.dataset || !wanted.has(ch.dataset.smKey)) ch.remove();
    });
  }

  function renderSysmon(d) {
    _sysmonLast = d;
    if (typeof window !== 'undefined') window._sysmonLast = d;
    if (document.hidden) return;

    const hostEl = document.getElementById('sm-host');
    const ageEl = document.getElementById('sm-age');
    if (hostEl) hostEl.textContent = (d.host || '') + (d.model ? ' · ' + d.model : '');
    if (ageEl) ageEl.textContent = '● live';

    if (!_smBuilt || !document.getElementById('sm-card-cpu')) buildSkeleton();

    // ── CPU ──
    const cpuSub = document.getElementById('sm-cpu-sub');
    if (cpuSub) cpuSub.textContent = (d.ncpu || 0) + ' threads';
    const cpuChips = document.getElementById('sm-cpu-chips');
    if (cpuChips) {
      cpuChips.innerHTML =
        `<span class="sm-chip"><b>${d.cpu}%</b> total</span>`
        + (d.temp != null ? `<span class="sm-chip" style="${d.temp >= 85 ? 'border-color:var(--accent-red)' : ''}"><b>${d.temp}°C</b></span>` : '')
        + (d.freq != null ? `<span class="sm-chip"><b>${(d.freq / 1000).toFixed(2)}</b>GHz</span>` : '')
        + `<span class="sm-chip">load <b>${(d.load[0] || 0).toFixed(2)}</b> ${(d.load[1] || 0).toFixed(2)} ${(d.load[2] || 0).toFixed(2)}</span>`
        + `<span class="sm-chip">tasks <b>${esc(d.tasks)}</b></span>`
        + `<span class="sm-chip">up <b>${smDur(d.uptime)}</b></span>`;
    }
    setBar('sm-cpu-bar', 'sm-cpu-bar-fill', 'sm-cpu-val', d.cpu, d.cpu + '%');

    const coresEl = document.getElementById('sm-cores');
    if (coresEl && Array.isArray(d.cores)) {
      if (_smCoreCount !== d.cores.length) {
        coresEl.innerHTML = d.cores.map((_, i) =>
          `<div class="sm-core">${i}<div class="sm-cbar"><span style="width:0%"></span></div></div>`
        ).join('');
        _smCoreCount = d.cores.length;
      }
      for (let i = 0; i < d.cores.length; i++) {
        const c = d.cores[i];
        const cell = coresEl.children[i];
        if (!cell) continue;
        const cbar = cell.firstElementChild;
        if (cbar) {
          cbar.className = 'sm-cbar ' + smCls(c);
          if (cbar.firstElementChild) cbar.firstElementChild.style.width = clampPct(c);
        }
      }
    }

    // ── Memory ──
    const memPct = d.mem && d.mem.total ? (100 * d.mem.used / d.mem.total) : 0;
    const swapPct = d.swap && d.swap.total ? (100 * d.swap.used / d.swap.total) : 0;
    const memSub = document.getElementById('sm-mem-sub');
    if (memSub) memSub.textContent = memPct.toFixed(0) + '% used';
    setBar('sm-ram-bar', 'sm-ram-bar-fill', 'sm-ram-val', memPct, `${smBytes(d.mem.used)} / ${smBytes(d.mem.total)}`);
    const memChips = document.getElementById('sm-mem-chips');
    if (memChips) {
      memChips.innerHTML =
        `<span class="sm-chip">avail <b>${smBytes(d.mem.avail)}</b></span>`
        + `<span class="sm-chip">cached <b>${smBytes(d.mem.cached)}</b></span>`
        + `<span class="sm-chip">buffers <b>${smBytes(d.mem.buffers)}</b></span>`;
    }
    const swapBar = document.getElementById('sm-swap-bar');
    if (d.swap && d.swap.total) {
      if (swapBar) swapBar.style.display = '';
      setBar('sm-swap-bar', 'sm-swap-bar-fill', 'sm-swap-val', swapPct, `${smBytes(d.swap.used)} / ${smBytes(d.swap.total)}`);
    } else {
      if (swapBar) swapBar.style.display = 'none';
      const sv = document.getElementById('sm-swap-val');
      if (sv) sv.textContent = 'none';
    }

    // ── GPU (and balanced 2-col grid span for Disk!) ──
    const gpuCard = document.getElementById('sm-card-gpu');
    const diskCard = document.getElementById('sm-card-disk');
    const hasGpuCard = !!(d.gpus && d.gpus.length) || !!d.gpu_error || !!d.gpu_configured;
    if (gpuCard) gpuCard.style.display = hasGpuCard ? '' : 'none';
    // 5 cards (CPU, Mem, GPU, Net, Disk) -> Disk spans full width to eliminate orphan grid hole!
    // 4 cards (CPU, Mem, Net, Disk) -> balanced 2x2 grid.
    if (diskCard) diskCard.classList.toggle('wide', hasGpuCard);

    if (hasGpuCard) {
      const gTitle = document.getElementById('sm-gpu-title');
      const gSub = document.getElementById('sm-gpu-sub');
      const gBody = document.getElementById('sm-gpu-body');
      if (d.gpus && d.gpus.length) {
        if (gTitle) gTitle.textContent = 'GPU' + (d.gpus.length > 1 ? 's' : '');
        if (gSub) gSub.textContent = d.gpus[0].name || '';
        const items = [];
        d.gpus.forEach((g, i) => {
          const vramPct = g.mem_total ? 100 * g.mem_used / g.mem_total : 0;
          items.push({ key: 'u-' + i, label: d.gpus.length > 1 ? `${i}·util` : 'util', pct: g.util, val: `${Math.round(g.util)}%` });
          items.push({ key: 'm-' + i, label: 'vram', pct: vramPct, val: `${(g.mem_used / 1024).toFixed(1)} / ${(g.mem_total / 1024).toFixed(1)} GiB` });
        });
        let barsWrap = gBody && gBody.querySelector('.sm-gpu-bars');
        let chipsWrap = gBody && gBody.querySelector('.sm-gpu-chips');
        if (gBody && (!barsWrap || !chipsWrap)) {
          gBody.innerHTML = '';
          barsWrap = document.createElement('div');
          barsWrap.className = 'sm-gpu-bars';
          chipsWrap = document.createElement('div');
          chipsWrap.className = 'sm-chips sm-gpu-chips';
          chipsWrap.style.marginTop = '6px';
          gBody.appendChild(barsWrap);
          gBody.appendChild(chipsWrap);
        }
        patchBarList(barsWrap, items, 'sm-gpu-row');
        if (chipsWrap) {
          chipsWrap.innerHTML = d.gpus.map((g, i) =>
            (g.temp != null ? `<span class="sm-chip" style="${g.temp >= 85 ? 'border-color:var(--accent-red)' : ''}"><b>${Math.round(g.temp)}°C</b></span>` : '')
            + (g.power != null ? `<span class="sm-chip"><b>${Math.round(g.power)}W</b>${g.plimit ? ' / ' + Math.round(g.plimit) + 'W' : ''}</span>` : '')
          ).join('');
        }
      } else if (d.gpu_error) {
        if (gTitle) gTitle.textContent = 'GPU';
        if (gSub) gSub.textContent = 'unavailable';
        if (gBody) gBody.innerHTML = `<div class="sm-err">${esc(d.gpu_error)}</div>`;
      } else {
        if (gTitle) gTitle.textContent = 'GPU';
        if (gSub) gSub.textContent = 'reading…';
        if (gBody) gBody.innerHTML = '';
      }
    }

    // ── Network ──
    const netBody = document.getElementById('sm-net-body');
    if (netBody) {
      if (d.net && d.net.length) {
        netBody.innerHTML = d.net.map(n =>
          `<div class="sm-bar-row"><span class="sm-lbl sm-net-lbl">${esc(n.iface)}</span>`
          + `<span class="sm-val" style="margin-left:0">↓ ${smRate(n.rx)}</span>`
          + `<span class="sm-val">↑ ${smRate(n.tx)}</span></div>`
        ).join('');
      } else {
        netBody.innerHTML = '<div class="no-data">no active interfaces</div>';
      }
    }

    // ── Disk I/O + Aligned Filesystem Bars ──
    const ioWrap = document.getElementById('sm-disk-io-wrap');
    const ioEl = document.getElementById('sm-disk-io');
    if (ioWrap && ioEl) {
      if (d.disk_io && d.disk_io.length) {
        ioWrap.style.display = '';
        ioEl.innerHTML = d.disk_io.map(x =>
          `<div class="sm-bar-row"><span class="sm-lbl sm-io-lbl">${esc(x.dev)}</span>`
          + `<span class="sm-val" style="margin-left:0">r ${smRate(x.read)}</span>`
          + `<span class="sm-val">w ${smRate(x.write)}</span></div>`
        ).join('');
      } else {
        ioWrap.style.display = 'none';
      }
    }
    const fsWrap = document.getElementById('sm-disk-fs-wrap');
    const fsEl = document.getElementById('sm-disk-fs');
    if (fsWrap && fsEl) {
      if (d.fs && d.fs.length) {
        fsWrap.style.display = '';
        const items = d.fs.map(f => ({
          key: f.mount,
          label: f.mount.length > 18 ? '…' + f.mount.slice(-17) : f.mount,
          title: f.mount,
          pct: f.pct,
          val: `${smBytes(f.used)}/${smBytes(f.total)} (${f.pct}%)`,
        }));
        patchBarList(fsEl, items, 'sm-fs-row', 'sm-fs-lbl');
      } else {
        fsWrap.style.display = 'none';
      }
    }

    // ── Processes (in-place tbody patch; preserves scroll, focus & active selection) ──
    const procSub = document.getElementById('sm-proc-sub');
    if (procSub) procSub.textContent = (d.top ? d.top.length : 0) + ' shown';
    patchProcTable(d.top || []);
  }

  function hasSelectionInTable() {
    try {
      const sel = window.getSelection && window.getSelection();
      if (!sel || sel.isCollapsed) return false;
      const tbl = document.getElementById('sm-proc-tbody');
      return !!(tbl && sel.anchorNode && tbl.contains(sel.anchorNode));
    } catch (e) { return false; }
  }

  function patchProcTable(rows, force) {
    const tbody = document.getElementById('sm-proc-tbody');
    if (!tbody) return;
    if (!force && hasSelectionInTable()) return;

    const wrap = document.getElementById('sm-proc-wrap');
    const prevScroll = wrap ? wrap.scrollTop : 0;

    let list = rows.slice();
    const f = sysmonFilter.trim().toLowerCase();
    if (f) {
      list = list.filter(p =>
        (p.cmd || '').toLowerCase().includes(f) ||
        String(p.pid).includes(f) ||
        (p.user || '').toLowerCase().includes(f)
      );
    }
    list.sort((a, b) => {
      const col = sysmonSort;
      if (col === 'user' || col === 'cmd') {
        return sysmonSortDir * String(a[col] || '').localeCompare(String(b[col] || ''));
      }
      return sysmonSortDir * ((+a[col] || 0) - (+b[col] || 0));
    });

    const procSub = document.getElementById('sm-proc-sub');
    if (procSub) {
      procSub.textContent = f ? `${list.length} / ${rows.length} shown` : `${rows.length} shown`;
    }

    tbody.innerHTML = list.map(p =>
      `<tr><td>${p.pid}</td><td>${esc(p.user)}</td>`
      + `<td class="num ${p.cpu >= 50 ? 'hot' : ''}">${(+p.cpu || 0).toFixed(1)}</td>`
      + `<td class="num ${p.mem >= 20 ? 'hot' : ''}">${(+p.mem || 0).toFixed(1)}</td>`
      + `<td class="num">${smBytes(p.rss)}</td><td class="cmd" title="${esc(p.cmd)}">${esc(p.cmd)}</td></tr>`
    ).join('') || '<tr><td colspan="6" class="no-data">No matching processes</td></tr>';

    if (wrap) wrap.scrollTop = prevScroll;
  }

  function updateSortUI() {
    document.querySelectorAll('.sm-sort-btn[data-sm-sort]').forEach(b => {
      b.classList.toggle('active', b.dataset.smSort === sysmonSort);
    });
    document.querySelectorAll('#sm-proc-head th[data-col]').forEach(th => {
      const col = th.dataset.col;
      const arrow = col === sysmonSort ? (sysmonSortDir > 0 ? ' \u25B4' : ' \u25BE') : '';
      th.textContent = th.dataset.label + arrow;
      th.classList.toggle('sorted', col === sysmonSort);
    });
  }

  function sysmonSetSort(s) {
    sysmonSort = s;
    sysmonSortDir = -1;
    updateSortUI();
    if (_sysmonLast) patchProcTable(_sysmonLast.top || [], true);
  }

  function sysmonToggleColSort(col) {
    if (sysmonSort === col) sysmonSortDir *= -1;
    else { sysmonSort = col; sysmonSortDir = (col === 'user' || col === 'cmd') ? 1 : -1; }
    updateSortUI();
    if (_sysmonLast) patchProcTable(_sysmonLast.top || [], true);
  }

  function sysmonOnFilter(v) {
    sysmonFilter = v;
    const clr = document.getElementById('sm-filter-clear');
    if (clr) clr.style.display = v ? '' : 'none';
    if (_sysmonLast) patchProcTable(_sysmonLast.top || [], true);
  }

  function sysmonClearFilter() {
    sysmonFilter = '';
    const inp = document.getElementById('sm-filter');
    if (inp) { inp.value = ''; inp.focus(); }
    const clr = document.getElementById('sm-filter-clear');
    if (clr) clr.style.display = 'none';
    if (_sysmonLast) patchProcTable(_sysmonLast.top || [], true);
  }

  function renderSysmonError(msg) {
    _smBuilt = false;
    const body = document.getElementById('sysmon-body');
    if (body) body.innerHTML = `<div class="sm-card wide"><div class="sm-err">monitor unavailable: ${esc(msg)}</div></div>`;
  }

  function onSysmonVisibilityChange() {
    if (document.hidden) return;
    const ov = document.getElementById('sysmon-overlay');
    if (!ov || !ov.classList.contains('open')) return;
    if (_sysmonNeedsReconnect || !sysmonWs || sysmonWs.readyState > 1) {
      connectSysmon();
    } else if (_sysmonLast) {
      renderSysmon(_sysmonLast);
    }
  }

  if (typeof document !== 'undefined') {
    document.addEventListener('visibilitychange', onSysmonVisibilityChange);
  }
  if (typeof ClankerUtils !== 'undefined' && ClankerUtils.bindBackdropDismiss) {
    ClankerUtils.bindBackdropDismiss('sysmon-overlay', closeSysmon);
  }

  if (root) {
    root.openSysmon = openSysmon;
    root.closeSysmon = closeSysmon;
    root.connectSysmon = connectSysmon;
    root.renderSysmon = renderSysmon;
    root.renderSysmonError = renderSysmonError;
    root.sysmonSetSort = sysmonSetSort;
    root.sysmonToggleColSort = sysmonToggleColSort;
    root.sysmonOnFilter = sysmonOnFilter;
    root.sysmonClearFilter = sysmonClearFilter;
    root.onSysmonVisibilityChange = onSysmonVisibilityChange;
  }
})(typeof window !== 'undefined' ? window : null);
