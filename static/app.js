// Small helpers: photo previews, drag-and-drop, lightbox, photo delete.
(function () {
  // ---- photo previews + drop zone ----
  const input = document.getElementById('photos');
  const previews = document.getElementById('previews');
  const drop = document.querySelector('.drop');
  if (input && previews) {
    const render = () => {
      previews.innerHTML = '';
      Array.from(input.files).forEach(f => {
        const fig = document.createElement('figure');
        const img = new Image();
        img.alt = f.name;
        img.onerror = () => { fig.innerHTML = '<div class="file"></div>'; fig.firstChild.textContent = f.name; };
        img.src = URL.createObjectURL(f);
        fig.appendChild(img);
        previews.appendChild(fig);
      });
    };
    input.addEventListener('change', render);
    if (drop) {
      ['dragenter', 'dragover'].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.add('over'); }));
      ['dragleave', 'drop'].forEach(ev => drop.addEventListener(ev, e => { e.preventDefault(); drop.classList.remove('over'); }));
      drop.addEventListener('drop', e => {
        const dt = new DataTransfer();
        Array.from(input.files).forEach(f => dt.items.add(f));
        Array.from(e.dataTransfer.files).forEach(f => dt.items.add(f));
        input.files = dt.files;
        render();
      });
    }
  }

  // ---- delete an existing photo ----
  document.addEventListener('click', e => {
    const btn = e.target.closest('[data-delete-photo]');
    if (!btn) return;
    if (!confirm('Delete this photo?')) return;
    fetch('/photo/' + btn.dataset.deletePhoto + '/delete', {
      method: 'POST',
      headers: { 'X-CSRF-Token': document.querySelector('meta[name="csrf-token"]').content }
    })
      .then(response => {
        if (!response.ok) throw new Error('Photo deletion failed');
        btn.closest('figure').remove();
      })
      .catch(() => alert('Could not delete the photo. Reload the page and try again.'));
  });

  // ---- lightbox ----
  const lb = document.getElementById('lightbox');
  if (lb) {
    const img = lb.querySelector('img');
    let group = [], idx = 0;
    const show = i => { idx = (i + group.length) % group.length; img.src = group[idx].href; };
    const close = () => { lb.hidden = true; img.src = ''; };
    document.addEventListener('click', e => {
      const a = e.target.closest('a[data-lightbox]');
      if (!a) return;
      e.preventDefault();
      group = Array.from(document.querySelectorAll('a[data-lightbox="' + a.dataset.lightbox + '"]'));
      lb.hidden = false;
      show(group.indexOf(a));
      lb.querySelector('.lb-close').focus();
    });
    lb.querySelector('.lb-close').onclick = close;
    lb.querySelector('.lb-prev').onclick = () => show(idx - 1);
    lb.querySelector('.lb-next').onclick = () => show(idx + 1);
    lb.addEventListener('click', e => { if (e.target === lb) close(); });
    document.addEventListener('keydown', e => {
      if (lb.hidden) return;
      if (e.key === 'Escape') close();
      if (e.key === 'ArrowLeft') show(idx - 1);
      if (e.key === 'ArrowRight') show(idx + 1);
    });
  }
})();
