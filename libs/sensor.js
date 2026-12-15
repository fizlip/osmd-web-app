// Sensor tab for the bottom monitor: raw RGGB histogram (/api/histogram)
// and the blob mean vs exposure scatter (/api/blob-stats). Must load before
// libs/serial.js, which picks up any element marked data-monitor-tab.
(() => {
  const panel = document.createElement('div');
  panel.id = 'sensorView';
  panel.dataset.monitorTab = 'Sensor';
  panel.innerHTML = `
    <style>
      #sensorView {
        display: flex; gap: 1rem;
        height: min(16vh, 8rem); padding: 0 1rem .5rem;
      }
      #sensorView canvas { flex: 1 1 0; min-width: 0;
        background: var(--plot-canvas-bg, #fafafa); }
    </style>
    <canvas id="hist" width="512" height="140"></canvas>
    <canvas id="scatter" width="512" height="140"></canvas>`;
  document.body.append(panel);

  const cssVar = n =>
    getComputedStyle(document.documentElement).getPropertyValue(n).trim();
  const PLOT_FG = cssVar('--plot-fg') || '#888';
  const PLOT_LINE = cssVar('--plot-line') || '#ccc';
  const CH_R = cssVar('--ch-r') || '#d00';
  const CH_G = cssVar('--ch-g') || '#0a0';
  const CH_B = cssVar('--ch-b') || '#00d';

  const fmtExp = us =>
    us < 1000 ? us + ' \u00b5s' : (us / 1000).toFixed(2) + ' ms';

  // --- raw channel histogram, refreshed from /api/histogram ---
  const hist = panel.querySelector('#hist');
  const hctx = hist.getContext('2d');

  function drawHist(d) {
    const W = hist.width, H = hist.height, AXIS = 16;  // bottom strip for ticks
    hctx.clearRect(0, 0, W, H);
    hctx.fillStyle = PLOT_FG;
    hctx.font = '10px Roboto, system-ui, sans-serif';
    const n = d.r.length, clip = n - 1;
    hctx.fillText(`raw ${d.pattern}, ${d.bit_depth}-bit (log counts)`, 4, 10);
    hctx.fillStyle = CH_R;
    hctx.fillText(`clip ${clip}:  r=${d.r[clip]}  g=${d.g[clip]}  b=${d.b[clip]}`,
                  W - 200, 10);
    const max = Math.log10(1 + Math.max(...d.r, ...d.g, ...d.b));
    for (const [key, color] of [['r', CH_R], ['g', CH_G], ['b', CH_B]]) {
      const v = d[key];
      hctx.strokeStyle = color;
      hctx.beginPath();
      v.forEach((c, i) => {
        const x = i / (v.length - 1) * W;
        const y = H - AXIS - (c ? Math.log10(1 + c) / max * (H - AXIS - 16) : 0);
        i ? hctx.lineTo(x, y) : hctx.moveTo(x, y);
      });
      hctx.stroke();
    }
    // x axis: tick + label every quarter of the bin range
    hctx.strokeStyle = PLOT_LINE; hctx.fillStyle = PLOT_FG;
    hctx.beginPath();
    for (let t = 0; t <= 4; t++) {
      const bin = Math.round(t * clip / 4);
      const x = bin / clip * W;
      hctx.moveTo(x, H - AXIS); hctx.lineTo(x, H - AXIS + 3);
      hctx.fillText(bin, Math.min(x + 2, W - 24), H - 4);
    }
    hctx.stroke();
    // dashed guide at the clip bin
    hctx.strokeStyle = PLOT_LINE;
    hctx.setLineDash([3, 3]);
    hctx.beginPath();
    hctx.moveTo(W - 1, 12); hctx.lineTo(W - 1, H - AXIS);
    hctx.stroke();
    hctx.setLineDash([]);
  }

  // --- scatter: blob channel means vs. exposure, from /api/blob-stats ---
  const scatter = panel.querySelector('#scatter');
  const sctx = scatter.getContext('2d');
  const points = [];          // {exposure_us, r, g, b, bit_depth}
  const LOG_MIN = 2, LOG_SPAN = 4;  // x axis: 10^2..10^6 us

  function drawScatter() {
    const W = scatter.width, H = scatter.height;
    const LEFT = 34, TOP = 16, BOT = 16;
    const pw = W - LEFT - 4, ph = H - TOP - BOT;
    const xmax = points.length ? (1 << points[points.length-1].bit_depth) - 1
                               : 1023;
    sctx.clearRect(0, 0, W, H);
    sctx.font = '10px Roboto, system-ui, sans-serif';
    sctx.fillStyle = PLOT_FG;
    sctx.fillText('blob mean vs exposure (log x)', LEFT, 10);
    // frame + ticks: y = 0..xmax quarters, x = decades of us
    sctx.strokeStyle = PLOT_LINE; sctx.beginPath();
    for (let t = 0; t <= 4; t++) {
      const y = TOP + ph - t * ph / 4;
      sctx.moveTo(LEFT - 3, y); sctx.lineTo(LEFT, y);
      sctx.fillText(Math.round(t * xmax / 4), 2, y + 3);
      const x = LEFT + t * pw / 4;
      sctx.moveTo(x, TOP + ph); sctx.lineTo(x, TOP + ph + 3);
      const us = Math.pow(10, LOG_MIN + t * LOG_SPAN / 4);
      sctx.fillText(fmtExp(us), Math.min(x - 8, W - 40), H - 4);
    }
    sctx.stroke();
    for (const p of points) {
      const x = LEFT + (Math.log10(p.exposure_us) - LOG_MIN)
                     / LOG_SPAN * pw;
      if (x < LEFT || x > W) continue;
      for (const [key, color] of [['r', CH_R], ['g', CH_G], ['b', CH_B]]) {
        const y = TOP + ph - p[key] / xmax * ph;
        sctx.fillStyle = color;
        sctx.beginPath();
        sctx.arc(x, y, 2.2, 0, 2 * Math.PI);
        sctx.fill();
      }
    }
  }

  function pollHist() {
    if (panel.offsetParent !== null) {
      fetch('/api/histogram').then(r => r.ok ? r.json() : null)
        .then(d => { if (d) drawHist(d); }).catch(() => {});
      fetch('/api/blob-stats').then(r => r.ok ? r.json() : null)
        .then(d => {
          if (d && 'r' in d) {
            points.push(d);
            if (points.length > 400) points.shift();
            drawScatter();
          }
        }).catch(() => {});
    }
    setTimeout(pollHist, 1500);
  }
  pollHist();
})();
