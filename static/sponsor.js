/* Sponsored local professionals: one card renderer shared by the map's report
   strip and the CMS preview, plus the strip with gentle rotation. */
(function () {
  const CAT = {
    lender: { label: 'Mortgage lender', icon: '<path d="M3 10 12 4l9 6"/><path d="M5 10v9h14v-9"/><path d="M9 19v-5h6v5"/>' },
    insurance: { label: 'Insurance', icon: '<path d="M12 3 4 6v6c0 4.5 3.4 8.3 8 9 4.6-.7 8-4.5 8-9V6l-8-3z"/><path d="m9 12 2 2 4-4"/>' },
    agent: { label: 'Real estate agent', icon: '<path d="M3 11 12 4l9 7"/><path d="M5 10v10h5v-6h4v6h5V10"/>' },
    other: { label: 'Home services', icon: '<path d="M14.7 6.3a4 4 0 0 0-5.4 5.4L3 18l3 3 6.3-6.3a4 4 0 0 0 5.4-5.4l-2.5 2.5-2.4-.6-.6-2.4 2.5-2.5z"/>' },
  };
  const ORDER = ['lender', 'insurance', 'agent', 'other'];
  const ROTATE_MS = 9000;
  const esc = (v) => String(v == null ? '' : v).replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  const svg = (inner, size = 14) => `<svg width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${inner}</svg>`;
  const ICON = {
    web: '<path d="M7 17 17 7"/><path d="M8 7h9v9"/>',
    phone: '<path d="M22 16.9v3a2 2 0 0 1-2.2 2 19.8 19.8 0 0 1-8.6-3.1 19.5 19.5 0 0 1-6-6A19.8 19.8 0 0 1 2.1 4.2 2 2 0 0 1 4.1 2h3a2 2 0 0 1 2 1.7c.1.9.4 1.8.7 2.7a2 2 0 0 1-.5 2.1L8 9.8a16 16 0 0 0 6 6l1.3-1.3a2 2 0 0 1 2.1-.4c.9.3 1.8.6 2.7.7a2 2 0 0 1 1.7 2z"/>',
    mail: '<rect x="2" y="4" width="20" height="16" rx="2"/><path d="m22 7-10 6L2 7"/>',
    pin: '<path d="M12 21s-7-6.1-7-11a7 7 0 0 1 14 0c0 4.9-7 11-7 11z"/><circle cx="12" cy="10" r="2.5"/>',
  };
  const telHref = (p) => 'tel:' + String(p).replace(/[^\d+]/g, '');
  const zipText = (zips, max = 3) => (zips.length <= max ? zips.join(', ') : `${zips.slice(0, max).join(', ')} +${zips.length - max}`);

  /** One professional's card. `opts.selectedZips` highlights the ZIPs they serve in the selection. */
  function card(ad, opts = {}) {
    const cat = CAT[ad.category] || CAT.other;
    const serves = (ad.servesSelected && ad.servesSelected.length) ? ad.servesSelected : (ad.zips || []);
    const area = serves.length ? `Serves ${esc(zipText(serves))}` : 'Serves all of Houston';
    const fit = ad.imageFit === 'contain' ? 'contain' : 'cover';
    const img = ad.mediaUrl
      ? `<img class="pro-img ${fit}" src="${esc(ad.mediaUrl)}" alt="" loading="lazy"/>`
      : `<span class="pro-img empty">${svg(cat.icon, 22)}</span>`;
    const actions = [];
    if (ad.website) actions.push(`<a class="pro-btn primary" href="${esc(ad.website)}" target="_blank" rel="noopener sponsored" data-pro-link="website" title="Visit website" aria-label="Visit ${esc(ad.title || '')} website"><span>Website</span> ${svg(ICON.web, 13)}</a>`);
    if (ad.phone) actions.push(`<a class="pro-btn" href="${esc(telHref(ad.phone))}" data-pro-link="phone" title="Call ${esc(ad.phone)}">${svg(ICON.phone, 13)}<span>${esc(ad.phone)}</span></a>`);
    if (ad.email) actions.push(`<a class="pro-btn icon" href="mailto:${esc(ad.email)}" target="_blank" rel="noopener" data-pro-link="email" title="Email ${esc(ad.email)}" aria-label="Email ${esc(ad.email)}">${svg(ICON.mail, 14)}</a>`);
    if (opts.row) {
      // Slim banner card for the strip above the map: picture · who · actions.
      const sub = [ad.contactName, area].filter(Boolean).map((x) => (x === area ? x : esc(x))).join(' · ');
      return `<div class="pro-card row" data-cat="${esc(ad.category || 'other')}" data-id="${esc(ad.id || '')}">
        ${img}
        <div class="pro-main">
          <h4 class="pro-name" title="${esc(ad.title || '')}">${esc(ad.title || 'Business name')}</h4>
          <p class="pro-line"><span class="pro-cat">${svg(cat.icon, 11)}${esc(cat.label)}</span>${ad.headline ? `<span class="pro-headline">${esc(ad.headline)}</span>` : ''}</p>
          <p class="pro-area">${svg(ICON.pin, 11)}${sub}</p>
        </div>
        <div class="pro-actions">${actions.join('') || '<span class="pro-none">Add a website, phone or email</span>'}</div>
      </div>`;
    }
    return `<div class="pro-card" data-cat="${esc(ad.category || 'other')}" data-id="${esc(ad.id || '')}">
      <div class="pro-top">
        ${img}
        <div class="pro-id">
          <span class="pro-cat">${svg(cat.icon, 12)}${esc(cat.label)}</span>
          <h4 class="pro-name">${esc(ad.title || 'Business name')}</h4>
          ${ad.contactName ? `<p class="pro-person">${esc(ad.contactName)}</p>` : ''}
        </div>
      </div>
      ${ad.headline ? `<p class="pro-headline">${esc(ad.headline)}</p>` : ''}
      <p class="pro-area">${svg(ICON.pin, 12)}${area}</p>
      <div class="pro-actions">${actions.join('') || '<span class="pro-none">Add a website, phone or email</span>'}</div>
    </div>`;
  }

  /** Group campaigns into at most `maxSlots` slots: one per category, area matches first. */
  function slots(ads, maxSlots = 3) {
    const by = {};
    ads.forEach((a) => { (by[a.category] = by[a.category] || []).push(a); });
    return ORDER.filter((c) => by[c]).slice(0, maxSlots).map((c) => {
      const area = by[c].filter((a) => a.match === 'area');
      return { category: c, pool: area.length ? area : by[c] };
    });
  }

  const reduced = () => window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;

  /** Fill `host` with the strip for `data` = {zips, ads}; hides it when there is nothing to show. */
  function strip(host, data, opts = {}) {
    stop(host);
    const row = opts.layout === 'row';
    const ads = (data && data.ads) || [];
    if (!ads.length) { host.hidden = true; host.innerHTML = ''; return; }
    const zips = (data.zips || []);
    const groups = slots(ads);
    host.innerHTML = `<div class="pros${row ? ' row' : ''}">
      <div class="pros-head">
        <span class="pros-title">Local professionals</span>
        <span class="pros-sub">${zips.length ? `for ${esc(zipText(zips, 4))}` : (row ? 'in Houston' : 'across Houston')}</span>
        <span class="pros-tag" title="These professionals pay to be listed here">Sponsored</span>
      </div>
      <div class="pros-grid">${groups.map((g, gi) => `
        <div class="pro-slot" data-slot="${gi}" data-cat="${g.category}">
          <div class="pro-stage">${card(g.pool[0], { row })}</div>
          ${g.pool.length > 1 ? `<div class="pro-dots" role="tablist" aria-label="More ${esc((CAT[g.category] || CAT.other).label.toLowerCase())}s">${g.pool.map((a, i) => `<button type="button" class="pro-dot${i ? '' : ' on'}" data-i="${i}" aria-label="Show ${esc(a.title)}"></button>`).join('')}</div>` : ''}
        </div>`).join('')}
      </div>
    </div>`;
    host.hidden = false;
    host.__pros = { timers: [], groups };
    groups.forEach((g, gi) => {
      if (g.pool.length < 2) return;
      const slot = host.querySelector(`[data-slot="${gi}"]`);
      const st = { i: 0, paused: false };
      const show = (i) => {
        st.i = (i + g.pool.length) % g.pool.length;
        const stage = slot.querySelector('.pro-stage');
        const swap = () => {
          stage.innerHTML = card(g.pool[st.i], { row });
          slot.querySelectorAll('.pro-dot').forEach((d, k) => d.classList.toggle('on', k === st.i));
          stage.classList.remove('out');
        };
        if (reduced()) swap();
        else { stage.classList.add('out'); setTimeout(swap, 260); }
      };
      slot.addEventListener('mouseenter', () => { st.paused = true; });
      slot.addEventListener('mouseleave', () => { st.paused = false; });
      slot.addEventListener('focusin', () => { st.paused = true; });
      slot.addEventListener('focusout', () => { st.paused = false; });
      slot.querySelectorAll('.pro-dot').forEach((d) => d.addEventListener('click', () => show(Number(d.dataset.i))));
      // Slots change one after another, never all at once.
      const start = setTimeout(() => {
        const t = setInterval(() => { if (!st.paused && !document.hidden) show(st.i + 1); }, ROTATE_MS);
        host.__pros.timers.push(t);
      }, gi * 1800);
      host.__pros.timers.push(start);
      slot.__show = show;
    });
  }

  function stop(host) {
    if (host && host.__pros) { host.__pros.timers.forEach((t) => { clearTimeout(t); clearInterval(t); }); host.__pros = null; }
  }

  window.ResdogsSponsor = { card, strip, stop, slots, CATEGORIES: CAT, ORDER, ROTATE_MS };
})();
