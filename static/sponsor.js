/* Sponsored local professionals: the banner card (shared by the map and the
   CMS preview) and the strip above the map — two banners side by side; with
   more campaigns for the area, the row slides one banner to the left every
   few seconds. */
(function () {
  const CAT = {
    lender: { label: 'Mortgage lender', theme: 'blue', icon: '<path d="M3 10 12 4l9 6"/><path d="M5 10v9h14v-9"/><path d="M9 19v-5h6v5"/>' },
    insurance: { label: 'Insurance', theme: 'emerald', icon: '<path d="M12 3 4 6v6c0 4.5 3.4 8.3 8 9 4.6-.7 8-4.5 8-9V6l-8-3z"/><path d="m9 12 2 2 4-4"/>' },
    agent: { label: 'Real estate agent', theme: 'amber', icon: '<path d="M3 11 12 4l9 7"/><path d="M5 10v10h5v-6h4v6h5V10"/>' },
    other: { label: 'Home services', theme: 'plum', icon: '<path d="M14.7 6.3a4 4 0 0 0-5.4 5.4L3 18l3 3 6.3-6.3a4 4 0 0 0 5.4-5.4l-2.5 2.5-2.4-.6-.6-2.4 2.5-2.5z"/>' },
  };
  const THEMES = { blue: 'Ocean blue', emerald: 'Emerald', amber: 'Orange', plum: 'Plum', crimson: 'Crimson', teal: 'Teal', slate: 'Slate' };
  const ORDER = ['lender', 'insurance', 'agent', 'other'];
  const ROTATE_MS = 9000;
  const SLIDE_MS = 650;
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
  const themeOf = (ad) => (THEMES[ad.theme] ? ad.theme : (CAT[ad.category] || CAT.other).theme);

  // The geometric corner on the right of every banner (grey facets + a stripe in the banner colour).
  const ART = `<span class="pro-art" aria-hidden="true"><svg viewBox="0 0 100 100" preserveAspectRatio="none">
    <polygon class="f-dark" points="40,46 78,100 0,100"/>
    <polygon class="f-deep" points="66,100 100,50 100,100"/>
    <polygon class="f-stripe" points="36,100 100,22 100,50 66,100"/>
    <polygon class="f-white" points="0,0 6,0 40,46 0,100"/>
  </svg></span>`;

  /** One professional's banner: picture · name / headline / category · contact · area · buttons. */
  function card(ad) {
    const cat = CAT[ad.category] || CAT.other;
    const serves = (ad.servesSelected && ad.servesSelected.length) ? ad.servesSelected : (ad.zips || []);
    const area = serves.length ? `Serves ${esc(zipText(serves))}` : 'Serves all of Houston';
    const fit = ad.imageFit === 'contain' ? 'contain' : 'cover';
    const img = ad.mediaUrl
      ? `<img class="pro-img ${fit}" src="${esc(ad.mediaUrl)}" alt="" loading="lazy"/>`
      : `<span class="pro-img empty">${svg(cat.icon, 22)}</span>`;
    const actions = [];
    if (ad.website) actions.push(`<a class="pro-btn primary" href="${esc(ad.website)}" target="_blank" rel="noopener sponsored" data-pro-link="website" title="Visit website" aria-label="Visit ${esc(ad.title || '')} website"><span>Website</span> ${svg(ICON.web, 13)}</a>`);
    if (ad.phone) actions.push(`<a class="pro-btn icon" href="${esc(telHref(ad.phone))}" data-pro-link="phone" title="Call ${esc(ad.phone)}" aria-label="Call ${esc(ad.phone)}">${svg(ICON.phone, 14)}</a>`);
    if (ad.email) actions.push(`<a class="pro-btn icon" href="mailto:${esc(ad.email)}" target="_blank" rel="noopener" data-pro-link="email" title="Email ${esc(ad.email)}" aria-label="Email ${esc(ad.email)}">${svg(ICON.mail, 14)}</a>`);
    const sub = [ad.contactName ? esc(ad.contactName) : '', area].filter(Boolean).join(' · ');
    return `<div class="pro-card theme-${themeOf(ad)}" data-cat="${esc(ad.category || 'other')}" data-id="${esc(ad.id || '')}">
      ${ART}
      ${img}
      <div class="pro-main">
        <h4 class="pro-name" title="${esc(ad.title || '')}">${esc(ad.title || 'Business name')}</h4>
        ${ad.headline ? `<p class="pro-headline" title="${esc(ad.headline)}">${esc(ad.headline)}</p>` : ''}
        <p class="pro-line"><span class="pro-cat">${svg(cat.icon, 11)}${esc(cat.label)}</span><span class="pro-area">${svg(ICON.pin, 11)}${sub}</span></p>
      </div>
      <div class="pro-actions">${actions.join('') || '<span class="pro-none">Add a website, phone or email</span>'}</div>
    </div>`;
  }

  const reduced = () => window.matchMedia && matchMedia('(prefers-reduced-motion: reduce)').matches;

  /** Fill `host` with the strip for `data` = {zips, ads}; hides it when there is nothing to show. */
  function strip(host, data) {
    stop(host);
    const ads = ((data && data.ads) || []).slice();
    if (!ads.length) { host.hidden = true; host.innerHTML = ''; return; }
    const zips = data.zips || [];
    host.innerHTML = `<div class="pros">
      <div class="pros-head">
        <span class="pros-title">Local professionals</span>
        <span class="pros-sub">${zips.length ? `for ${esc(zipText(zips, 4))}` : 'in Houston'}</span>
        <span class="pros-tag" title="These professionals pay to be listed here">Sponsored</span>
      </div>
      <div class="pros-viewport"><div class="pros-track">${ads.map((a) => `<div class="pro-item">${card(a)}</div>`).join('')}</div></div>
    </div>`;
    host.hidden = false;
    const viewport = host.querySelector('.pros-viewport');
    const track = host.querySelector('.pros-track');
    const st = { paused: false, busy: false, timer: null };
    host.__pros = st;
    host.dataset.count = String(ads.length);
    // How many banners fit side by side: 2, or 1 on narrow screens (see sponsor.css).
    const perView = () => (viewport.clientWidth >= 560 ? 2 : 1);

    /** Slide one banner to the left; the one that left goes to the end of the row. */
    function next() {
      if (st.busy || ads.length <= perView()) return;
      const first = track.firstElementChild;
      const step = first.getBoundingClientRect().width + parseFloat(getComputedStyle(track).columnGap || '0');
      const finish = () => {
        track.style.transition = 'none';
        track.appendChild(first);
        track.style.transform = 'translateX(0)';
        void track.offsetWidth;                     // commit the jump before the next slide
        st.busy = false;
      };
      st.busy = true;
      if (reduced()) { finish(); return; }
      track.style.transition = `transform ${SLIDE_MS}ms cubic-bezier(.4, 0, .2, 1)`;
      track.style.transform = `translateX(${-step}px)`;
      setTimeout(finish, SLIDE_MS + 30);
    }
    const pause = (v) => () => { st.paused = v; };
    viewport.addEventListener('mouseenter', pause(true));
    viewport.addEventListener('mouseleave', pause(false));
    viewport.addEventListener('focusin', pause(true));
    viewport.addEventListener('focusout', pause(false));
    st.timer = setInterval(() => { if (!st.paused && !document.hidden) next(); }, ROTATE_MS);
    st.next = next;
  }

  function stop(host) {
    if (host && host.__pros) { clearInterval(host.__pros.timer); host.__pros = null; }
  }

  window.ResdogsSponsor = { card, strip, stop, CATEGORIES: CAT, THEMES, ORDER, ROTATE_MS, SLIDE_MS, themeOf };
})();
