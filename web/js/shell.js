// Card chrome and behaviour: builds each card, keeps its content fresh without flicker, and handles the
// expand-to-full-view interaction (View Transitions morph, Esc / backdrop / button to close).
import { $, $$, esc, ico } from './util.js';
import * as motion from './motion.js';

function fopen(bar, on) {
  bar.classList.toggle('is-fopen', on);
  bar.querySelector('[data-fbtn]')?.setAttribute('aria-expanded', String(on));
}

const reduced = matchMedia('(prefers-reduced-motion: reduce)').matches;

export class Shell {
  /** @param defs card definitions; @param renderCard(id) asks the app to re-render one card */
  constructor(grid, defs, renderCard) {
    this.grid = grid;
    this.renderCard = renderCard;
    this.cards = new Map();
    this.open = null;          // the expanded card element, if any
    this.placeholder = null;   // keeps its slot in the grid while it is expanded
    this.lastLayoutKey = '';
    defs.forEach(def => this.#build(def));
    this.#bind();
  }

  /** Apply a profile's Home grid rows/spans and card visibility/order. */
  applyLayout(home) {
    if (!home?.rows?.length) return;
    const key = JSON.stringify(home);
    if (key === this.lastLayoutKey) return;
    this.lastLayoutKey = key;

    this.grid.style.setProperty('--grid-rows', home.rows.map(r => `minmax(0, ${Number(r.height) || 1}fr)`).join(' '));
    const placed = new Set();
    const mount = el => {
      if (this.open === el && this.placeholder) this.grid.append(this.placeholder, el);
      else this.grid.append(el);
    };

    home.rows.forEach((row, idx) => {
      const rNum = idx + 1;
      let colStart = 1;
      for (const slot of row.cards || []) {
        const c = this.cards.get(slot.id);
        if (!c || placed.has(slot.id)) continue;
        placed.add(slot.id);
        const span = Math.max(1, Math.min(12, Number(slot.computed_span ?? slot.span) || 4));
        c.el.hidden = false;
        c.el.classList.remove('card--popout', 'is-hidden-flow');
        c.el.style.setProperty('--g-row', String(rNum));
        c.el.style.setProperty('--g-col', `${colStart} / span ${span}`);
        if (span >= 8) c.el.dataset.wide = '1';
        else delete c.el.dataset.wide;
        mount(c.el);
        if (this.open === c.el && this.placeholder) {
          this.placeholder.style.setProperty('--g-row', String(rNum));
          this.placeholder.style.setProperty('--g-col', `${colStart} / span ${span}`);
        }
        colStart += span;
      }
    });

    for (const [id, c] of this.cards) {
      if (placed.has(id)) continue;
      c.el.style.removeProperty('--g-row');
      c.el.style.removeProperty('--g-col');
      delete c.el.dataset.wide;
      if (id === 'monitoring') {
        c.el.classList.add('card--popout');
        c.el.classList.toggle('is-hidden-flow', !home.show_monitoring_card);
        c.el.hidden = false;
      } else {
        if (this.open === c.el) this.toggle(c.el);
        c.el.hidden = true;
      }
      mount(c.el);
    }
    this.clip();
  }

  /** Visible numbered Home cards in visual order (for 1-9/0 keyboard shortcuts). */
  visibleCards() {
    return [...this.grid.children].filter(el => el.classList.contains('card') && !el.classList.contains('ph') && !el.hidden && !el.classList.contains('card--popout'));
  }

  #build(def) {
    const el = document.createElement('section');
    el.className = `card a-${def.area}${def.cls ? ` ${def.cls}` : ''}`;
    el.id = def.id;
    // phoneFilter: a card's starting filter on a phone, when it differs (Calendar shows 30 days there)
    const phone = def.phoneFilter && window.matchMedia('(max-width: 760px)').matches;
    const first = (phone ? def.phoneFilter : def.defaultFilter) ?? def.filters?.[0]?.value;
    const chips = (def.filters || []).map(f =>
      `<button class="fchip" data-filter="${esc(f.value)}" aria-pressed="${f.value === first}">${esc(f.label)}</button>`).join('');
    // Phones show one filter button (the funnel and the filter in use) that drops the choices down (dashboard.css .fchips)
    const firstLabel = def.filters?.find(f => f.value === first)?.label ?? '';
    const fpick = chips ? `<button class="fbtn" type="button" data-fbtn aria-expanded="false" aria-label="Filter: ${esc(firstLabel)}">${ico('filter')}<span data-flabel>${esc(firstLabel)}</span></button>` : '';
    const seen = def.markSeen ? `<button class="fchip fchip--action" data-mark-seen="${esc(def.markSeen)}">Mark all seen</button>` : '';
    const search = (seen ? seen : '') + (def.search ? '<input class="search" type="search" placeholder="Filter…" aria-label="Filter">' : '');
    // A small, always-visible shortcut next to Expand — e.g. Next gig's "Add a gig" — so a card with things in it
    // already isn't only reachable through Settings' empty-state link.
    const headerAction = def.headerAction
      ? `<a class="btn btn--icon" href="${esc(def.headerAction.href)}" aria-label="${esc(def.headerAction.label)}" title="${esc(def.headerAction.label)}">${ico(def.headerAction.icon)}</a>` : '';
    // pinnedOpen: a card mounted permanently full-detail (e.g. the News page) — no expand button (there's
    // nothing to expand into), and its filters/search start visible instead of hidden-until-expanded.
    const maxBtn = def.pinnedOpen ? '' : `<button class="btn btn--icon" data-max aria-label="Expand" aria-expanded="false">${ico('expand')}</button>`;
    el.innerHTML = `<div class="card__in">
      <div class="card__head"><span class="hud">${def.labelHtml ? def.label : esc(def.label)}</span><span class="card__tools"><span class="meta"></span>${headerAction}
        ${maxBtn}</span></div>
      ${chips || search ? `<div class="maxbar"${def.pinnedOpen ? '' : ' hidden'}>${fpick}${chips ? `<div class="fchips">${chips}</div>` : ''}${search}</div>` : ''}
      <div class="card__body${def.flush ? ' card__body--flush' : ''}"></div></div>`;
    this.grid.append(el);
    this.cards.set(def.id, { el, def, inner: $('.card__in', el), meta: $('.meta', el), body: $('.card__body', el), last: null,
      filter: first ?? null, search: '' });
  }

  /** What a card's render function needs to know about its own UI state. */
  ctx(id) {
    const c = this.cards.get(id);
    return { expanded: c.def.pinnedOpen || c.el.classList.contains('is-max'), filter: c.filter, search: c.search };
  }

  /** Replace a card's content — only touching the DOM if something actually changed. `fresh`: it comes from new data. */
  update(id, { meta = '', body = '' }, { fresh = false } = {}) {
    const c = this.cards.get(id);
    const key = `${meta}\u0000${body}`;
    if (key === c.last) return;
    const first = c.last === null;
    c.last = key;
    const top = c.body.scrollTop, snap = first ? null : motion.before(c.body);
    c.meta.innerHTML = meta;
    c.body.innerHTML = body;
    motion.after(c.el, c.body, snap, { ack: fresh });
    const on = c.def.pinnedOpen || c.el.classList.contains('is-max');
    $$('.more', c.body).forEach(e => { e.hidden = !on; });     // expanded-only content
    c.body.scrollTop = top;
    this.clip(c);
  }

  /** Update a card's DOM in place if its definition provides `patch`; returns true when handled. */
  patch(id, state) {
    const c = this.cards.get(id);
    if (!c?.def.patch || !c.def.patch(c.meta, c.body, state, this.ctx(id))) return false;
    c.last = null;                      // DOM changed in place, so the next full update() won't match stale cached HTML
    motion.syncGauges(c.body);
    return true;
  }

  // ---- expand / collapse -----------------------------------------------------------------------

  #apply(card, on) {
    const c = this.cards.get(card.id);
    if (on) {
      this.placeholder = card.cloneNode(false);                 // holds the grid cell (same classes -> same area)
      this.placeholder.classList.add('ph');
      this.placeholder.removeAttribute('id');
      this.placeholder.style.viewTransitionName = '';
      this.placeholder.style.height = `${card.offsetHeight}px`;
      card.after(this.placeholder);
      card.classList.add('is-max');
      document.body.classList.add('has-max');
    } else {
      card.classList.remove('is-max');
      document.body.classList.remove('has-max');
      this.placeholder?.remove();
      this.placeholder = null;
    }
    $$('.more, .maxbar', card).forEach(e => { e.hidden = !on; });
    $$('.maxbar.is-fopen', card).forEach(b => fopen(b, false));
    const btn = $('[data-max]', card);
    btn.setAttribute('aria-expanded', on);
    btn.setAttribute('aria-label', on ? 'Collapse' : 'Expand');
    btn.innerHTML = ico(on ? 'shrink' : 'expand');
    c.body.scrollTop = 0;
    this.open = on ? card : null;
    this.renderCard(card.id);                                   // some cards render differently when expanded
    this.clip();
    document.dispatchEvent(new CustomEvent('card:max', { detail: { id: card.id, on } }));
  }

  toggle(card) {
    const on = !card.classList.contains('is-max');
    if (on && this.open) return;
    if (document.startViewTransition && !reduced) {
      card.style.viewTransitionName = 'maxcard';
      document.startViewTransition(() => this.#apply(card, on)).finished.finally(() => { card.style.viewTransitionName = ''; });
    } else {
      this.#apply(card, on);
    }
  }

  // ---- events ---------------------------------------------------------------------------------

  #bind() {
    document.addEventListener('click', e => {
      $$('.maxbar.is-fopen').forEach(b => { if (!b.contains(e.target)) fopen(b, false); });   // a tap elsewhere closes the phone filter list
      if (this.open && !e.target.closest('.is-max')) { this.toggle(this.open); return; }       // backdrop click
      const card = e.target.closest('.card');
      const c = card && this.cards.get(card.id);
      if (!c) return;

      const fbtn = e.target.closest('[data-fbtn]');
      if (fbtn) { const bar = fbtn.closest('.maxbar'); fopen(bar, !bar.classList.contains('is-fopen')); return; }
      const chip = e.target.closest('.fchip:not(.fchip--action)');
      if (chip) {
        $$('.fchip', chip.parentElement).forEach(x => x.setAttribute('aria-pressed', x === chip));
        const bar = chip.closest('.maxbar'), label = bar && $('[data-flabel]', bar);
        if (label) { label.textContent = chip.textContent; $('[data-fbtn]', bar).setAttribute('aria-label', `Filter: ${chip.textContent}`); fopen(bar, false); }
        c.filter = chip.dataset.filter;
        this.renderCard(card.id);
        return;
      }
      if (e.target.closest('a, input, button:not([data-max]), [data-act], [data-select]')) return;
      if (!c.def.pinnedOpen && (e.target.closest('[data-max]') || e.target.closest('.card__head'))) this.toggle(card);
    });

    let timer;
    document.addEventListener('input', e => {
      const box = e.target.closest('.search');
      const c = box && this.cards.get(box.closest('.card')?.id);
      if (!c) return;
      clearTimeout(timer);
      timer = setTimeout(() => { c.search = box.value.trim().toLowerCase(); this.renderCard(c.el.id); }, 120);
    });

    document.addEventListener('keydown', e => { if (e.key === 'Escape' && this.open) this.toggle(this.open); });

    for (const c of this.cards.values()) c.body.addEventListener('scroll', () => this.clip(c), { passive: true });
    addEventListener('resize', () => this.clip());
    document.fonts?.ready.then(() => this.clip());
  }

  /** Fade the bottom edge of any card whose content is clipped. */
  clip(only = null) {
    const list = only ? [only] : this.cards.values();
    for (const { inner, body } of list) {
      const clipped = body.scrollHeight > body.clientHeight + 2;
      const atEnd = body.scrollTop + body.clientHeight >= body.scrollHeight - 2;
      body.classList.toggle('is-clipped', clipped);
      body.classList.toggle('at-end', atEnd);
      inner?.classList.toggle('is-fade', clipped && !atEnd);
    }
  }
}
