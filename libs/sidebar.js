// Components checkboxes: the same tree sits in the left sidebar of every
// page; checked state is shared via localStorage so it survives navigation
// and reloads. On the controls page the scene reads the checked state at
// startup and reacts to 'change' events itself.
(() => {
  const KEY = 'componentShown';
  let saved = {};
  try { saved = JSON.parse(localStorage[KEY] || '{}'); } catch {}
  for (const cb of document.querySelectorAll('#sidebar input[data-comp]')) {
    if (cb.dataset.comp in saved) cb.checked = !!saved[cb.dataset.comp];
    cb.addEventListener('change', () => {
      saved[cb.dataset.comp] = cb.checked;
      try { localStorage[KEY] = JSON.stringify(saved); } catch {}
    });
  }
})();
