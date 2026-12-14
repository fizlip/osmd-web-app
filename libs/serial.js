(() => {
  const monitor = document.createElement('details');
  monitor.id = 'serial';
  monitor.open = true;
  monitor.innerHTML = `
    <style>
      body {
        height: auto; min-height: 100vh; padding-block: 3rem;
      }
      body:has(#serial[open]) { padding-bottom: calc(3rem + min(16vh, 8rem)); }
      #serial {
        position: fixed; inset: auto 0 0; z-index: 2;
        background: #f7f9fc; border-top: 1px solid #dce2ed;
        color: #354159; font-size: .85rem;
      }
      @media (min-width: 1024px) { #serial { left: 9.5rem; } }
      #serial summary { cursor: pointer; padding: 0 1rem; line-height: 2rem; font-weight: 600; }
      #serial span { float: right; font-weight: 400; }
      #serial pre {
        height: min(16vh, 8rem); overflow: auto; margin: 0; padding: 0 1rem .5rem;
        white-space: pre-wrap; overflow-wrap: anywhere; font: 13px/1.5 monospace;
        -webkit-user-select: text; user-select: text;
      }
    </style>
    <summary>Serial monitor <span></span></summary>
    <pre tabindex="0" aria-label="Serial traffic"></pre>`;
  document.body.append(monitor);
  const status = monitor.querySelector('span');
  const log = monitor.querySelector('pre');

  async function refresh() {
    try {
      if (!monitor.open || document.hidden) return;
      const response = await fetch('/api/serial-log', {cache: 'no-store'});
      if (!response.ok) throw new Error();
      const {entries, simulate} = await response.json();
      status.textContent = simulate ? 'Simulation' : '';
      const text = entries.map(e => `${e.time}  ${e.direction.padEnd(3)}  ${e.text}`).join('\n')
        || 'Waiting for serial traffic...';
      if (text === log.textContent) return;
      const follow = log.scrollHeight - log.scrollTop - log.clientHeight < 2;
      log.textContent = text;
      if (follow) log.scrollTop = log.scrollHeight;
    } catch {
      status.textContent = 'Monitor offline';
    } finally {
      setTimeout(refresh, 750);
    }
  }
  refresh();
})();
