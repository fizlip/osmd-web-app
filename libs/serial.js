(() => {
  const MOTORS = ['DET_POL', 'DET_AZ', 'LIGHT_POL', 'LIGHT_AZ'];
  const WINDOW_S = 60;

  const monitor = document.createElement('div');
  monitor.id = 'serial';
  monitor.innerHTML = `
    <style>
      body {
        height: auto; min-height: 100vh; padding-block: 3rem;
      }
      #serial {
        position: fixed; inset: auto 0 0; z-index: 2;
        background: var(--monitor-bg, #f7f9fc);
        border-top: 1px solid var(--monitor-border, #dce2ed);
        color: var(--monitor-fg, #354159); font-size: .85rem;
      }
      @media (min-width: 1024px) {
        #serial.with-sidebar { left: var(--sidebar-w, 9.5rem); }
        #serial.with-commands { right: var(--commands-w, 12.5rem); }
      }
      #serial .bar {
        display: flex; align-items: center; gap: .5rem; padding: .3rem 1rem;
        border-bottom: 1px solid var(--monitor-border, #dce2ed);
      }
      #serial .bar button {
        font: inherit; font-size: .8rem; padding: .1rem .8rem;
        border: none; border-radius: 12px; cursor: pointer;
        background: transparent; color: var(--monitor-fg-2, #888);
        box-shadow: 0 0 0 1px var(--monitor-btn-border, #d4dae6);
      }
      #serial .bar button.on {
        background: var(--accent, #4172ff);
        color: var(--accent-ink, #fff); box-shadow: none;
      }
      #serial .bar .spacer { flex: 1; }
      #serial [hidden] { display: none !important; }
      #serialStatus { color: var(--monitor-fg-2, #98a3b8); font-size: .75rem; }
      #collapse {
        box-shadow: none !important; color: var(--monitor-fg, #354159) !important;
        padding: .1rem .5rem !important; font-size: .9rem !important;
      }
      #serial.collapsed #collapse { transform: rotate(180deg); }
      #serial.collapsed > :not(.bar):not(style) { display: none; }
      #serial pre {
        height: min(16vh, 8rem); overflow: auto; margin: 0; padding: 0 1rem .5rem;
        white-space: pre-wrap; overflow-wrap: anywhere; font: 13px/1.5 monospace;
        -webkit-user-select: text; user-select: text;
      }
      #charts {
        display: grid; grid-template-columns: repeat(4, 1fr);
        grid-auto-rows: 1fr; gap: .1rem .75rem;
        height: min(16vh, 8rem); padding: 0 1rem .5rem;
      }
      #charts[hidden], #serial pre[hidden] { display: none !important; }
      .chart { display: flex; flex-direction: column; min-width: 0; }
      .chart .clabel { font-size: .7rem; font-weight: 600; }
      .chart .clabel i { font-style: normal; font-weight: 400; }
      .chart .clabel .s { color: var(--accent, #4172ff); }
      .chart .clabel .e { color: #e8890c; }
      .chart canvas { flex: 1 1 0; height: 0; min-height: 0; width: 100%; }
      @media (max-width: 700px) { #charts { grid-template-columns: 1fr 1fr; } }
    </style>
    <div class="bar">
      <span class="spacer"></span>
      <span id="serialStatus"></span>
      <button type="button" id="collapse" aria-label="Collapse monitor">▾</button>
    </div>
    <pre id="serialLog" tabindex="0" aria-label="Serial traffic"></pre>
    <div id="charts" hidden>` +
    MOTORS.map(m => `
      <div class="chart" data-motor="${m}">
        <div class="clabel">${m} <i class="s">— steps</i> <i class="e">— enc</i></div>
        <canvas></canvas>
      </div>`).join('') +
    `</div>`;
  if (document.getElementById('sidebar')) monitor.classList.add('with-sidebar');
  if (document.getElementById('commands')) monitor.classList.add('with-commands');
  document.body.append(monitor);
  const status = monitor.querySelector('#serialStatus');
  const log = monitor.querySelector('#serialLog');
  const charts = monitor.querySelector('#charts');
  const collapseBtn = monitor.querySelector('#collapse');

  // tabs: Serial + Charts built in; a page adds more by marking elements
  // data-monitor-tab="Label" — they move into the monitor as extra panels
  const panels = [{name: 'log', label: 'Serial', el: log},
                  {name: 'motors', label: 'Motors', el: charts}];
  for (const el of document.querySelectorAll('[data-monitor-tab]')) {
    panels.push({name: el.dataset.monitorTab, label: el.dataset.monitorTab,
                 el});
    monitor.append(el);
  }
  const bar = monitor.querySelector('.bar');
  for (const p of panels) {
    const b = document.createElement('button');
    b.type = 'button';
    b.dataset.tab = p.name;
    b.textContent = p.label;
    b.onclick = () => setTab(p.name);
    bar.querySelector('.spacer').before(b);
  }
  const tabs = monitor.querySelectorAll('.bar button[data-tab]');

  let tab = 'log', collapsed = false;
  try {
    tab = localStorage.serialTab === 'charts' ? 'charts' : 'log';
    collapsed = localStorage.serialCollapsed === '1';
  } catch {}
  function layout() {
    document.body.style.paddingBottom = `${monitor.offsetHeight + 48}px`;
  }
  function setTab(t) {
    if (t === 'charts') t = 'motors';  // tab renamed; upgrade saved state
    if (!panels.some(p => p.name === t)) t = 'log';
    tab = t;
    try { localStorage.serialTab = t; } catch {}
    for (const b of tabs) b.classList.toggle('on', b.dataset.tab === t);
    for (const p of panels) p.el.hidden = p.name !== t;
    layout();
  }
  function setCollapsed(c) {
    collapsed = c;
    try { localStorage.serialCollapsed = c ? '1' : '0'; } catch {}
    monitor.classList.toggle('collapsed', c);
    layout();
  }
  for (const b of tabs) b.onclick = () => setTab(b.dataset.tab);
  collapseBtn.onclick = () => setCollapsed(!collapsed);
  addEventListener('resize', layout);
  setCollapsed(collapsed);
  setTab(tab);

  const hist = Object.fromEntries(MOTORS.map(m => [m, []]));
  let lastT = 0;
  const cssVar = n =>
    getComputedStyle(document.documentElement).getPropertyValue(n).trim();
  const COL_GRID = cssVar('--chart-grid') || '#e3e8f2';
  const COL_FG = cssVar('--monitor-fg-2') || '#98a3b8';

  function draw(now) {
    const x0 = now - WINDOW_S;
    for (const div of charts.children) {
      const cv = div.querySelector('canvas');
      const dpr = devicePixelRatio || 1;
      const w = cv.clientWidth, h = cv.clientHeight;
      if (!w || !h) continue;
      if (cv.width !== Math.round(w * dpr)) { cv.width = Math.round(w * dpr); cv.height = Math.round(h * dpr); }
      const ctx = cv.getContext('2d');
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
      ctx.clearRect(0, 0, w, h);
      const pts = hist[div.dataset.motor];
      let lo = Infinity, hi = -Infinity;
      for (const p of pts) { lo = Math.min(lo, p[1], p[2]); hi = Math.max(hi, p[1], p[2]); }
      if (!isFinite(lo)) { lo = 0; hi = 1; }
      const pad = Math.max(2, (hi - lo) * 0.15);
      lo -= pad; hi += pad;
      const X = t => (t - x0) / WINDOW_S * w;
      const Y = v => h - 14 - (v - lo) / (hi - lo) * (h - 14);
      ctx.strokeStyle = COL_GRID;
      ctx.fillStyle = COL_FG;
      ctx.font = '9px Roboto, sans-serif';
      ctx.beginPath();
      for (let i = 0; i <= 2; i++) {
        const y = (h - 14) * i / 2;
        ctx.moveTo(0, y); ctx.lineTo(w, y);
        ctx.fillText(Math.round(hi - (hi - lo) * i / 2), 2, y + 9);
      }
      ctx.stroke();
      const minLabel = String(Math.round(lo));
      ctx.fillText('-60s', 6 + ctx.measureText(minLabel).width, h - 3);
      ctx.textAlign = 'right';
      ctx.fillText('now', w - 2, h - 3);
      ctx.textAlign = 'left';
      for (const [idx, color] of [[1, '#4172ff'], [2, '#e8890c']]) {
        ctx.strokeStyle = color;
        ctx.lineWidth = 1.5;
        ctx.beginPath();
        for (const p of pts) ctx.lineTo(X(p[0]), Y(p[idx]));
        ctx.stroke();
      }
    }
  }

  async function refresh() {
    try {
      if (!collapsed && !document.hidden) {
        if (tab === 'log') {
          const response = await fetch('/api/serial-log', {cache: 'no-store'});
          if (!response.ok) throw new Error();
          const {entries, simulate} = await response.json();
          status.textContent = simulate ? 'Simulation' : '';
          const text = entries.map(e => `${e.time}  ${e.direction.padEnd(3)}  ${e.text}`).join('\n')
            || 'Waiting for serial traffic...';
          if (text !== log.textContent) {
            const follow = log.scrollHeight - log.scrollTop - log.clientHeight < 2;
            log.textContent = text;
            if (follow) log.scrollTop = log.scrollHeight;
          }
        } else if (tab === 'motors') {
          const response = await fetch(`/api/telemetry?since=${lastT}`, {cache: 'no-store'});
          if (!response.ok) throw new Error();
          const {now, motors} = await response.json();
          for (const m of MOTORS) {
            const arr = hist[m];
            for (const p of motors[m] || []) { arr.push(p); lastT = Math.max(lastT, p[0]); }
            while (arr.length && arr[0][0] < now - WINDOW_S) arr.shift();
          }
          draw(now);
        }  // other tabs are page-owned panels that poll for themselves
      }
    } catch {
      status.textContent = 'Monitor offline';
    } finally {
      setTimeout(refresh, 750);
    }
  }
  refresh();
})();
