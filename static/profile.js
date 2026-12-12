// Draws the monthly-spend "ride profile" on the dashboard.
(function () {
  const el = document.getElementById('profile');
  if (!el) return;
  const data = JSON.parse(el.dataset.profile);
  const NS = 'http://www.w3.org/2000/svg';
  const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

  const inr = n => {
    const s = Math.round(n).toString();
    return '₹' + (s.length > 3 ? s.slice(0, -3).replace(/\B(?=(\d{2})+(?!\d))/g, ',') + ',' + s.slice(-3) : s);
  };
  const compact = v => v >= 1e5 ? (v / 1e5).toFixed(2).replace(/\.?0+$/, '') + 'L'
    : v >= 1000 ? (v / 1000).toFixed(1).replace(/\.0$/, '') + 'k'
    : v > 0 ? String(Math.round(v)) : '–';
  const mk = (tag, attrs, parent) => {
    const n = document.createElementNS(NS, tag);
    for (const k in attrs) n.setAttribute(k, attrs[k]);
    if (parent) parent.appendChild(n);
    return n;
  };

  const W = 1000, H = 300, padL = 14, padR = 14, top = 70, bottom = 56;
  const iw = W - padL - padR, ih = H - top - bottom, base = top + ih;
  const max = Math.max(...data.months, 1);
  const x = i => padL + iw * (i + 0.5) / 12;
  const y = v => top + ih * (1 - v / max);

  const svg = mk('svg', { viewBox: `0 0 ${W} ${H}`, role: 'img',
    'aria-label': 'Monthly spending for ' + data.year });
  const pts = [[padL, base], ...data.months.map((v, i) => [x(i), y(v)]), [W - padR, base]];

  // Smooth curve through the points (Catmull-Rom converted to Bezier), kept above the baseline.
  const clampY = v => Math.min(base, Math.max(top - 20, v));
  let d = `M${pts[0][0]},${pts[0][1]}`;
  for (let i = 0; i < pts.length - 1; i++) {
    const p0 = pts[Math.max(0, i - 1)], p1 = pts[i], p2 = pts[i + 1], p3 = pts[Math.min(pts.length - 1, i + 2)];
    const c1 = [p1[0] + (p2[0] - p0[0]) / 6, clampY(p1[1] + (p2[1] - p0[1]) / 6)];
    const c2 = [p2[0] - (p3[0] - p1[0]) / 6, clampY(p2[1] - (p3[1] - p1[1]) / 6)];
    d += ` C${c1[0].toFixed(1)},${c1[1].toFixed(1)} ${c2[0].toFixed(1)},${c2[1].toFixed(1)} ${p2[0].toFixed(1)},${p2[1].toFixed(1)}`;
  }
  mk('path', { d: d + ` L${W - padR},${base} L${padL},${base} Z`, class: 'pf-area', opacity: '.9' }, svg);
  mk('path', { d, class: 'pf-line' }, svg);
  mk('line', { x1: padL, x2: W - padR, y1: base, y2: base, class: 'pf-base' }, svg);

  // Month labels, amounts, and hover areas
  const peak = data.months.indexOf(max);
  data.months.forEach((v, i) => {
    const slot = iw / 12;
    const hit = mk('rect', { x: x(i) - slot / 2, y: top - 30, width: slot, height: ih + 30 + bottom, class: 'pf-hit' }, svg);
    mk('title', {}, hit).textContent = `${MONTHS[i]} ${data.year}: ${inr(v)}`;
    mk('text', { x: x(i), y: base + 22, class: 'pf-m' }, svg).textContent = MONTHS[i];
    mk('text', { x: x(i), y: base + 40, class: 'pf-v' }, svg).textContent = compact(v);
  });
  // Expedition flags
  data.trips.forEach(t => {
    const tx = padL + iw * (t.doy - 0.5) / data.days;
    const a = mk('a', { href: '/expeditions/' + t.id }, svg);
    mk('line', { x1: tx, x2: tx, y1: base, y2: 16, class: 'pf-flag-pole' }, a);
    mk('path', { d: `M${tx},16 l15,6 l-15,6 z`, class: t.planned ? 'pf-flag-plan' : 'pf-flag' }, a);
    mk('circle', { cx: tx, cy: base, r: 3.5, class: t.planned ? 'pf-flag-plan' : 'pf-flag' }, a);
    mk('title', {}, a).textContent = (t.planned ? 'Planned: ' : '') + t.name + ', ' + t.date + (t.km ? ', ' + t.km + ' km' : '');
  });

  if (data.months[peak] > 0) {
    const px = Math.min(Math.max(x(peak), 70), W - 70);
    mk('text', { x: px, y: Math.max(y(max) - 12, 50), class: 'pf-peak' }, svg).textContent =
      `${inr(max)} in ${MONTHS[peak]}`;
  }


  el.appendChild(svg);
})();
