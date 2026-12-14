// Board Scratchpad view inside #view-unreal: design review rounds & option variations (audio, renders, video, notes).
//
// Everything uses .bd-sc* / [data-bd-sc-*]; never reuse [data-act] or [data-date].
// Never call window.confirm() or window.prompt(). Every HTML insertion passes through esc().
import * as api from './api.js';
import { $, esc, ico, ago, toast } from './util.js';

const API = '/api/owner/board/scratch';

const STATUS_META = {
  request:   { label: 'Waiting for options', cls: '' },
  review:    { label: 'Ready for Mike',      cls: 'bd-pill--mike' },
  revisions: { label: 'More options asked',  cls: 'bd-pill--high' },
  decided:   { label: 'Decided',             cls: 'bd-pill--ok' },
  archived:  { label: 'Archived',            cls: '' },
};

const LOOP_HINT_RE = /\b(loop|engine|idle|rain|wind|tyre|tire|ambience|ambient|bed|hum|screech|drone)\b/i;

let roundsData = null;        // { rounds, counts }
let loading = false;
let loadError = null;
let selectedId = null;
let statusFilter = 'open';    // 'open' | 'review' | 'request' | 'revisions' | 'decided' | 'archived' | 'all'
let searchQuery = '';
let newFormOpen = false;
let newFormCardId = '';
let addOptOpen = false;
let uploading = false;
let delRoundArmed = null;
let delRoundTimer = 0;
let postToCard = true;
let lightboxOptId = null;     // image option id open in lightbox

const loopPrefs = new Map();          // optionId -> boolean
const optNoteDrafts = new Map();      // optionId -> string
const optNoteTimers = new Map();      // optionId -> timeout id
const roundFeedbackDrafts = new Map();// roundId -> string

let host = null;              // { root, getItems, openCard, renderMarkdown, onChange }

export function init(callbacks) {
  host = callbacks;
}

export function getCounts() {
  return roundsData?.counts || null;
}

export function getSelectedId() {
  return selectedId;
}

export function hasLightbox() {
  return Boolean(lightboxOptId);
}

export function closeLightbox() {
  if (!lightboxOptId) return false;
  lightboxOptId = null;
  renderLightbox();
  return true;
}

export function isTypingInScratch() {
  const el = document.activeElement;
  return Boolean(el && host?.root?.contains(el) && el.closest('.bd-sc') && el.matches('input, textarea, select'));
}

export async function load({ quiet = false, select = null } = {}) {
  if (!quiet) { loading = true; host?.onChange?.(); }
  try {
    roundsData = await api.get(`${API}?project=overland&archived=1`);
    loadError = null;
    if (select) selectedId = select;
    const list = roundsData?.rounds || [];
    if (selectedId && !list.some(r => r.id === selectedId)) selectedId = null;
    if (!selectedId && list.length) {
      const first = filteredRounds()[0] || list[0];
      if (first) selectedId = first.id;
    }
  } catch (err) {
    loadError = err.message || 'Could not load scratchpad.';
  } finally {
    loading = false;
    host?.onChange?.();
  }
}

export function openNewForCard(itemId = '') {
  newFormOpen = true;
  newFormCardId = itemId || '';
  addOptOpen = false;
  host?.onChange?.();
}

export function openRound(roundId) {
  selectedId = roundId;
  newFormOpen = false;
  addOptOpen = false;
  const r = findRound(roundId);
  if (r && r.status === 'archived') {
    statusFilter = 'archived';
  } else if (r && r.status === 'decided' && statusFilter === 'open') {
    statusFilter = 'all';
  } else if (r && r.status !== statusFilter && statusFilter !== 'all' && !(statusFilter === 'open' && ['request', 'review', 'revisions'].includes(r.status))) {
    statusFilter = 'all';
  }
  host?.onChange?.();
}

export function openForCard(itemId) {
  const list = (roundsData?.rounds || []).filter(r => r.item_id === itemId);
  if (list.length) {
    const pick = list.find(r => r.status === 'review')
      || list.find(r => !['decided', 'archived'].includes(r.status))
      || list.find(r => r.status !== 'archived')
      || list[0];
    openRound(pick.id);
  } else {
    openNewForCard(itemId);
  }
}

function allRounds() {
  return roundsData?.rounds || [];
}

function findRound(id) {
  return allRounds().find(r => r.id === id) || null;
}

function mergeRound(rnd) {
  if (!rnd) return;
  if (!roundsData) roundsData = { rounds: [rnd], counts: {} };
  const idx = roundsData.rounds.findIndex(r => r.id === rnd.id);
  if (idx >= 0) roundsData.rounds[idx] = rnd;
  else roundsData.rounds.unshift(rnd);
  recomputeCounts();
}

function recomputeCounts() {
  if (!roundsData) return;
  const c = { request: 0, review: 0, revisions: 0, decided: 0, archived: 0, open: 0 };
  for (const r of roundsData.rounds) {
    if (c[r.status] !== undefined) c[r.status]++;
  }
  c.open = c.request + c.review + c.revisions;
  roundsData.counts = c;
}

function matchesSearch(r) {
  const words = searchQuery.trim().toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return true;
  const hay = `${r.title} ${r.id} ${r.prompt} ${r.item_title} ${r.item_task_id} ${r.assignee} ${r.feedback} ${(r.options || []).map(o => `${o.label} ${o.file_name} ${o.notes} ${o.feedback}`).join(' ')}`.toLowerCase();
  return words.every(w => hay.includes(w));
}

function filteredRounds() {
  return allRounds().filter(r => {
    if (statusFilter === 'open' && !['request', 'review', 'revisions'].includes(r.status)) return false;
    if (statusFilter === 'all' && r.status === 'archived') return false;
    if (!['open', 'all'].includes(statusFilter) && r.status !== statusFilter) return false;
    return matchesSearch(r);
  });
}

function fmtBytes(n) {
  if (!n) return '';
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(1)} MB`;
}

function defaultLoopFor(opt) {
  if (loopPrefs.has(opt.id)) return loopPrefs.get(opt.id);
  return LOOP_HINT_RE.test(`${opt.label} ${opt.file_name}`);
}

// ---- Filter bar inside #bd-filters ----

export function renderFilterBar(chipsEl, searchEl) {
  if (searchEl && searchEl.placeholder !== 'Find in scratchpad…') {
    searchEl.placeholder = 'Find in scratchpad…';
    searchEl.value = searchQuery;
  }
  const c = roundsData?.counts || { open: 0, review: 0, request: 0, revisions: 0, decided: 0, archived: 0 };
  const activeTotal = allRounds().filter(r => r.status !== 'archived').length;
  const pill = (id, label, count, cls = '') =>
    `<button class="bd-btn bd-btn--sm bd-chip${cls}${statusFilter === id ? ' bd-btn--on' : ''}" type="button" data-bd-sc-filter="${id}" aria-pressed="${statusFilter === id}">${esc(label)} <span class="bd-cnt">${count}</span></button>`;
  chipsEl.innerHTML = `
    <span class="bd-chips__set">
      ${pill('open', 'Open', c.open || 0)}
      ${pill('review', 'Ready for Mike', c.review || 0, ' bd-btn--warn')}
      ${pill('request', 'Waiting', c.request || 0)}
      ${pill('revisions', 'More options', c.revisions || 0)}
      ${pill('decided', 'Decided', c.decided || 0)}
      ${pill('all', 'All', activeTotal)}
      ${pill('archived', 'Archive', c.archived || 0)}
    </span>
    <button class="bd-btn bd-btn--primary bd-btn--sm bd-sc-new-btn" type="button" data-bd-sc-new-toggle>
      ${ico(newFormOpen ? 'x' : 'plus')}<span>${newFormOpen ? 'Cancel' : 'Request options'}</span>
    </button>
  `;
}

// ---- Main view ----

export function renderMainHtml() {
  if (loading && !roundsData) return `<div class="bd-col__empty">Loading scratchpad…</div>`;
  if (loadError) return `<div class="bd-callout"><strong>Could not load scratchpad</strong>${esc(loadError)}</div>`;

  const list = filteredRounds();
  const current = selectedId ? findRound(selectedId) : null;

  return `
    <div class="bd-sc">
      ${newFormOpen ? renderNewRoundForm() : ''}
      <div class="bd-sc-layout">
        <aside class="bd-sc-list" aria-label="Scratchpad rounds">
          ${!list.length
            ? `<div class="bd-col__empty">${allRounds().length ? 'No rounds match this filter.' : 'No scratchpad rounds yet. Ask for options on any task, or let an agent pitch variations here.'}</div>`
            : list.map(renderRoundRow).join('')}
        </aside>
        <section class="bd-sc-detail" aria-label="Active review round">
          ${current ? renderRoundDetail(current) : `<div class="bd-sc-empty">${ico('spark')}<p>Select a scratchpad round to compare options, play audio loops, or leave feedback.</p></div>`}
        </section>
      </div>
    </div>
  `;
}

function renderNewRoundForm() {
  const items = (host?.getItems?.() || []).filter(i => i.stage !== 'done');
  const cardOptions = items.map(i =>
    `<option value="${esc(i.id)}"${newFormCardId === i.id ? ' selected' : ''}>${esc(i.title)} (${esc(i.stage)})</option>`
  ).join('');
  return `
    <form class="bd-sc-new" data-bd-sc-create>
      <div class="bd-sc-new__head">
        <strong>Request design or audio options</strong>
        <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-new-toggle>${ico('x')}<span>Cancel</span></button>
      </div>
      <div class="bd-sc-new__grid">
        <label class="bd-prop">
          <span>Topic</span>
          <input class="bd-input" name="title" placeholder="e.g. Car engine loop &amp; UK horn variations" maxlength="160" required>
        </label>
        <label class="bd-prop">
          <span>Linked card (optional)</span>
          <select class="bd-select" name="item_id">
            <option value="">None (standalone)</option>
            ${cardOptions}
          </select>
        </label>
        <label class="bd-prop">
          <span>Ask</span>
          <select class="bd-select" name="assignee">
            <option value="unassigned">Either agent</option>
            <option value="claude">Claude</option>
            <option value="gemini">Gemini</option>
            <option value="mike">Mike</option>
          </select>
        </label>
        <label class="bd-prop bd-sc-new__wide">
          <span>What you want to compare</span>
          <textarea class="bd-textarea" name="prompt" rows="2" placeholder="Describe the vibe, variations, or problem (e.g. 3 warmer UK 4-cyl engine loops and 2 less harsh horns)"></textarea>
        </label>
      </div>
      <div class="bd-sc-new__foot">
        <button class="bd-btn bd-btn--primary bd-btn--sm" type="submit">${ico('plus')}<span>Create scratchpad round</span></button>
      </div>
    </form>
  `;
}

function renderRoundRow(r) {
  const meta = STATUS_META[r.status] || { label: r.status, cls: '' };
  const active = r.id === selectedId;
  const picks = r.pick_count ? `<span class="bd-pill bd-pill--ok">${r.pick_count} picked</span>` : '';
  return `
    <article class="bd-sc-row${active ? ' is-selected' : ''}" data-bd-sc-round="${esc(r.id)}" tabindex="0">
      <div class="bd-sc-row__top">
        <span class="bd-pill ${meta.cls}">${esc(meta.label)}</span>
        ${picks}
        <time>${esc(ago(r.updated_at))}</time>
      </div>
      <div class="bd-sc-row__title">${esc(r.title)}</div>
      <div class="bd-sc-row__meta">
        <span>${r.option_count} option${r.option_count === 1 ? '' : 's'}</span>
        ${r.assignee && r.assignee !== 'unassigned' ? `<b class="bd-agent bd-agent--${esc(r.assignee)}">${esc(r.assignee)}</b>` : ''}
        ${r.item_title ? `<span class="bd-sc-row__link">${ico('link')}${esc(r.item_title)}</span>` : ''}
      </div>
    </article>
  `;
}

function renderRoundDetail(r) {
  const meta = STATUS_META[r.status] || { label: r.status, cls: '' };
  const md = host?.renderMarkdown || (s => `<p>${esc(s)}</p>`);
  const fb = roundFeedbackDrafts.has(r.id) ? roundFeedbackDrafts.get(r.id) : (r.feedback || '');
  const opts = r.options || [];

  return `
    <header class="bd-sc-head">
      <div class="bd-sc-head__main">
        <div class="bd-sc-head__badges">
          <span class="bd-pill ${meta.cls}">${esc(meta.label)}</span>
          <span class="bd-card__id">${esc(r.id)}</span>
          ${r.item_id ? `<button class="bd-btn bd-btn--sm" type="button" data-bd-sc-open-card="${esc(r.item_id)}">${ico('link')}<span>${esc(r.item_title || r.item_id)}</span></button>` : ''}
        </div>
        <h2 class="bd-title-static">${esc(r.title)}</h2>
      </div>
      <div class="bd-sc-head__acts">
        <select class="bd-select" data-bd-sc-assignee="${esc(r.id)}" aria-label="Assignee">
          <option value="unassigned"${r.assignee === 'unassigned' ? ' selected' : ''}>Unassigned</option>
          <option value="claude"${r.assignee === 'claude' ? ' selected' : ''}>Claude</option>
          <option value="gemini"${r.assignee === 'gemini' ? ' selected' : ''}>Gemini</option>
          <option value="mike"${r.assignee === 'mike' ? ' selected' : ''}>Mike</option>
        </select>
        <button class="bd-btn bd-btn--sm${addOptOpen ? ' bd-btn--on' : ''}" type="button" data-bd-sc-addopt-toggle>
          ${ico('upload')}<span>Add option</span>
        </button>
        <button class="bd-btn bd-btn--sm bd-btn--bad${delRoundArmed === r.id ? ' is-armed' : ''}" type="button" data-bd-sc-del-round="${esc(r.id)}">
          ${delRoundArmed === r.id ? 'Confirm delete' : 'Delete'}
        </button>
      </div>
    </header>

    ${r.prompt ? `<div class="bd-sc-prompt">${md(r.prompt)}</div>` : ''}

    ${addOptOpen ? renderAddOptionForm(r) : ''}

    <div class="bd-sc-dropzone" data-bd-sc-dropzone="${esc(r.id)}">
      ${!opts.length
        ? `<div class="bd-sc-empty-opts">
            <p>No options uploaded yet. Drop audio, images, or video files here, click <strong>Add option</strong>, or let an agent upload them via <code>board scratch add-option ${esc(r.id)}</code>.</p>
          </div>`
        : `<div class="bd-sc-grid">${opts.map((o, idx) => renderOptionCard(o, idx)).join('')}</div>`}
      ${uploading ? '<div class="bd-sc-uploading">Uploading option…</div>' : ''}
    </div>

    <section class="bd-sc-decide">
      <label class="bd-prop">
        <span>Overall feedback or mix-and-match decision</span>
        <textarea class="bd-textarea" rows="2" data-bd-sc-round-fb="${esc(r.id)}" placeholder="e.g. Use Option B for the engine idle, try two deeper UK horns…">${esc(fb)}</textarea>
      </label>
      <div class="bd-sc-decide__foot">
        ${r.item_id ? `<label class="bd-sc-chk">
          <input type="checkbox" data-bd-sc-post-card${postToCard ? ' checked' : ''}>
          <span>Post summary to <strong>${esc(r.item_title || r.item_id)}</strong> comments</span>
        </label>` : '<span></span>'}
        <div class="bd-sc-decide__btns">
          ${r.status === 'request' ? `<button class="bd-btn bd-btn--sm" type="button" data-bd-sc-set-status="review" data-bd-sc-id="${esc(r.id)}">Mark ready for review</button>` : ''}
          ${r.status === 'decided' || r.status === 'archived' ? `<button class="bd-btn bd-btn--sm" type="button" data-bd-sc-set-status="review" data-bd-sc-id="${esc(r.id)}">${r.status === 'archived' ? 'Restore' : 'Reopen'}</button>` : ''}
          ${r.status !== 'archived' ? `<button class="bd-btn bd-btn--sm" type="button" data-bd-sc-set-status="archived" data-bd-sc-id="${esc(r.id)}">Archive</button>` : ''}
          <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-incorporate="revisions" data-bd-sc-id="${esc(r.id)}">Ask for more options</button>
          <button class="bd-btn bd-btn--primary bd-btn--sm" type="button" data-bd-sc-incorporate="decided" data-bd-sc-id="${esc(r.id)}">${ico('check')}<span>Approve picks${r.pick_count ? ` (${r.pick_count})` : ''}</span></button>
        </div>
      </div>
    </section>
  `;
}

function renderAddOptionForm(r) {
  return `
    <form class="bd-sc-addopt" data-bd-sc-addopt-form="${esc(r.id)}">
      <div class="bd-sc-addopt__grid">
        <label class="bd-prop">
          <span>Option label</span>
          <input class="bd-input" name="label" placeholder="e.g. Option A — Warm hatchback idle" maxlength="160">
        </label>
        <label class="bd-prop">
          <span>Media file (audio, image, video, or leave empty for text)</span>
          <input class="bd-input" type="file" name="file" accept="audio/*,image/*,video/*,.wav,.ogg,.flac,.mp3,.png,.jpg,.webp,.mp4,.webm">
        </label>
        <label class="bd-prop bd-sc-new__wide">
          <span>Notes / source attribution (optional)</span>
          <input class="bd-input" name="notes" placeholder="e.g. Freesound CC0 · clean 4 s seamless loop">
        </label>
      </div>
      <div class="bd-sc-new__foot">
        <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-addopt-toggle>Cancel</button>
        <button class="bd-btn bd-btn--primary bd-btn--sm" type="submit" ${uploading ? 'disabled' : ''}>${ico('upload')}<span>${uploading ? 'Uploading…' : 'Add option'}</span></button>
      </div>
    </form>
  `;
}

function renderOptionCard(o, idx) {
  const letter = String.fromCharCode(65 + (idx % 26));
  const v = o.verdict || 'none';
  const noteVal = optNoteDrafts.has(o.id) ? optNoteDrafts.get(o.id) : (o.feedback || '');
  const isLoop = defaultLoopFor(o);
  const kindIcon = o.kind === 'audio' ? 'wave' : o.kind === 'image' ? 'image' : o.kind === 'video' ? 'film' : o.kind === 'file' ? 'file' : 'note';

  let mediaHtml = '';
  if (o.kind === 'audio' && o.file_url) {
    mediaHtml = `
      <div class="bd-sc-audio" data-bd-sc-audio-wrap="${esc(o.id)}">
        <div class="bd-sc-audio__bar">
          <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-play="${esc(o.id)}" title="Play / Pause">${ico('play')}<span>Play</span></button>
          <button class="bd-btn bd-btn--sm${isLoop ? ' bd-btn--on' : ''}" type="button" data-bd-sc-loop="${esc(o.id)}" aria-pressed="${isLoop}" title="Loop playback">${ico('repeat')}<span>Loop</span></button>
          <a class="bd-btn bd-btn--sm" href="${esc(o.file_url)}?download=1" download="${esc(o.file_name)}" title="Download">${ico('download')}</a>
        </div>
        <audio class="bd-sc-audio__el" controls preload="metadata"${isLoop ? ' loop' : ''} data-bd-sc-media="${esc(o.id)}" src="${esc(o.file_url)}"></audio>
      </div>
    `;
  } else if (o.kind === 'image' && o.file_url) {
    mediaHtml = `
      <button class="bd-sc-imgbtn" type="button" data-bd-sc-zoom="${esc(o.id)}" title="Click to zoom &amp; compare">
        <img class="bd-sc-img" src="${esc(o.file_url)}" alt="${esc(o.label)}" loading="lazy">
        <span class="bd-sc-imgbtn__hint">${ico('expand')}</span>
      </button>
    `;
  } else if (o.kind === 'video' && o.file_url) {
    mediaHtml = `
      <div class="bd-sc-video">
        <video class="bd-sc-video__el" controls playsinline preload="metadata"${isLoop ? ' loop' : ''} data-bd-sc-media="${esc(o.id)}" src="${esc(o.file_url)}"></video>
        <div class="bd-sc-audio__bar">
          <button class="bd-btn bd-btn--sm${isLoop ? ' bd-btn--on' : ''}" type="button" data-bd-sc-loop="${esc(o.id)}" aria-pressed="${isLoop}">${ico('repeat')}<span>Loop</span></button>
          <a class="bd-btn bd-btn--sm" href="${esc(o.file_url)}?download=1" download="${esc(o.file_name)}">${ico('download')}<span>Download</span></a>
        </div>
      </div>
    `;
  } else if (o.kind === 'file' && o.file_url) {
    mediaHtml = `
      <div class="bd-sc-file">
        <a class="bd-btn bd-btn--sm" href="${esc(o.file_url)}?download=1" download="${esc(o.file_name)}">${ico('download')}<span>${esc(o.file_name)}</span></a>
      </div>
    `;
  }

  return `
    <article class="bd-sc-opt is-v-${esc(v)}" data-bd-sc-opt="${esc(o.id)}">
      <header class="bd-sc-opt__head">
        <span class="bd-sc-opt__letter">${esc(letter)}</span>
        <div class="bd-sc-opt__titles">
          <div class="bd-sc-opt__label">${ico(kindIcon)}<span>${esc(o.label)}</span></div>
          <div class="bd-sc-opt__sub">
            ${o.file_name ? `<span>${esc(o.file_name)}</span>` : ''}
            ${o.size_bytes ? `<span>${esc(fmtBytes(o.size_bytes))}</span>` : ''}
            <span>by ${esc(o.added_by)}</span>
          </div>
        </div>
        <button class="bd-btn bd-btn--sm bd-btn--bad" type="button" data-bd-sc-del-opt="${esc(o.id)}" title="Remove option">×</button>
      </header>
      ${mediaHtml}
      ${o.notes ? `<div class="bd-sc-opt__notes">${(host?.renderMarkdown || (s => `<p>${esc(s)}</p>`))(o.notes)}</div>` : ''}
      <div class="bd-sc-opt__verdict" role="group" aria-label="Verdict for ${esc(o.label)}">
        <button class="bd-btn bd-btn--sm bd-sc-v bd-sc-v--pick${v === 'pick' ? ' is-on' : ''}" type="button" data-bd-sc-verdict="pick" data-bd-sc-oid="${esc(o.id)}" aria-pressed="${v === 'pick'}">${ico('check')}<span>Pick</span></button>
        <button class="bd-btn bd-btn--sm bd-sc-v bd-sc-v--maybe${v === 'maybe' ? ' is-on' : ''}" type="button" data-bd-sc-verdict="maybe" data-bd-sc-oid="${esc(o.id)}" aria-pressed="${v === 'maybe'}"><span>Maybe</span></button>
        <button class="bd-btn bd-btn--sm bd-sc-v bd-sc-v--reject${v === 'reject' ? ' is-on' : ''}" type="button" data-bd-sc-verdict="reject" data-bd-sc-oid="${esc(o.id)}" aria-pressed="${v === 'reject'}">${ico('x')}<span>Reject</span></button>
      </div>
      <input class="bd-input bd-sc-opt__fb" type="text" data-bd-sc-opt-fb="${esc(o.id)}" value="${esc(noteVal)}" placeholder="Note on this option…">
    </article>
  `;
}

// ---- Image lightbox for rapid A/B visual comparison ----

export function renderLightbox() {
  const bg = $('#bd-lightbox-bg', host?.root);
  if (!bg) return;
  const r = selectedId ? findRound(selectedId) : null;
  const images = (r?.options || []).filter(o => o.kind === 'image' && o.file_url);
  const idx = images.findIndex(o => o.id === lightboxOptId);
  if (idx < 0) {
    lightboxOptId = null;
    bg.hidden = true;
    bg.innerHTML = '';
    return;
  }
  const o = images[idx];
  const v = o.verdict || 'none';
  bg.hidden = false;
  bg.innerHTML = `
    <div class="bd-lightbox" role="dialog" aria-label="${esc(o.label)}">
      <header class="bd-modal__head">
        <div class="bd-drawer__head-l">
          <strong>${esc(o.label)}</strong>
          <span class="bd-stat">${idx + 1} of ${images.length}</span>
        </div>
        <div class="bd-drawer__head-r">
          <button class="bd-btn bd-btn--sm bd-sc-v bd-sc-v--pick${v === 'pick' ? ' is-on' : ''}" type="button" data-bd-sc-verdict="pick" data-bd-sc-oid="${esc(o.id)}">${ico('check')}<span>Pick</span></button>
          <button class="bd-btn bd-btn--sm bd-sc-v bd-sc-v--maybe${v === 'maybe' ? ' is-on' : ''}" type="button" data-bd-sc-verdict="maybe" data-bd-sc-oid="${esc(o.id)}"><span>Maybe</span></button>
          <button class="bd-btn bd-btn--sm bd-sc-v bd-sc-v--reject${v === 'reject' ? ' is-on' : ''}" type="button" data-bd-sc-verdict="reject" data-bd-sc-oid="${esc(o.id)}">${ico('x')}<span>Reject</span></button>
          ${images.length > 1 ? `
            <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-lb-step="-1" title="Previous (Left arrow)">${ico('prev')}</button>
            <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-lb-step="1" title="Next (Right arrow)">${ico('next')}</button>` : ''}
          <button class="bd-btn bd-btn--sm" type="button" data-bd-sc-lb-close>${ico('x')}<span>Close</span></button>
        </div>
      </header>
      <div class="bd-lightbox__stage">
        <img src="${esc(o.file_url)}" alt="${esc(o.label)}">
      </div>
      ${o.notes ? `<div class="bd-lightbox__foot">${esc(o.notes)}</div>` : ''}
    </div>
  `;
}

export function stepLightbox(delta) {
  const r = selectedId ? findRound(selectedId) : null;
  const images = (r?.options || []).filter(o => o.kind === 'image' && o.file_url);
  if (images.length < 2) return;
  const idx = images.findIndex(o => o.id === lightboxOptId);
  if (idx < 0) return;
  lightboxOptId = images[(idx + delta + images.length) % images.length].id;
  renderLightbox();
}

// ---- Audio A/B coordination (auto-pause other players so comparing clips is instant) ----

function pauseOtherMedia(exceptEl) {
  if (!host?.root) return;
  host.root.querySelectorAll('audio[data-bd-sc-media], video[data-bd-sc-media]').forEach(el => {
    if (el !== exceptEl && !el.paused) el.pause();
  });
}

function syncAudioUi(mediaEl) {
  const oid = mediaEl?.dataset?.bdScMedia;
  if (!oid || !host?.root) return;
  const playing = !mediaEl.paused && !mediaEl.ended;
  const card = host.root.querySelector(`[data-bd-sc-opt="${CSS.escape(oid)}"]`);
  card?.classList.toggle('is-playing', playing);
  const btn = host.root.querySelector(`[data-bd-sc-play="${CSS.escape(oid)}"]`);
  if (btn) {
    btn.classList.toggle('bd-btn--on', playing);
    btn.innerHTML = `${ico(playing ? 'pause' : 'play')}<span>${playing ? 'Pause' : 'Play'}</span>`;
  }
}

// ---- Upload helper (raw streaming POST, matches PADD) ----

async function uploadFile(roundId, file, { label = '', notes = '' } = {}) {
  const res = await fetch(`${API}/${encodeURIComponent(roundId)}/options/upload`, {
    method: 'POST',
    credentials: 'same-origin',
    headers: {
      'X-Hub': '1',
      'X-Filename': encodeURIComponent(file.name || 'upload.bin'),
      'X-Label': encodeURIComponent(label),
      'X-Notes': encodeURIComponent(notes),
      'X-Author': 'mike',
      'Content-Type': file.type || 'application/octet-stream',
    },
    body: file,
  });
  if (res.status === 403) { location.reload(); throw new Error('Forbidden'); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `Upload failed (${res.status})`);
  return data;
}

// ---- Event bindings (delegated from #view-unreal) ----

export function bindEvents(root) {
  // Capture play/pause/ended on audio & video elements (media events do not bubble)
  root.addEventListener('play', e => {
    if (e.target.matches?.('[data-bd-sc-media]')) {
      pauseOtherMedia(e.target);
      syncAudioUi(e.target);
    }
  }, true);
  root.addEventListener('pause', e => {
    if (e.target.matches?.('[data-bd-sc-media]')) syncAudioUi(e.target);
  }, true);
  root.addEventListener('ended', e => {
    if (e.target.matches?.('[data-bd-sc-media]')) syncAudioUi(e.target);
  }, true);

  root.addEventListener('click', async e => {
    const flt = e.target.closest('[data-bd-sc-filter]');
    if (flt) {
      statusFilter = flt.dataset.bdScFilter;
      const list = filteredRounds();
      if (!list.some(r => r.id === selectedId)) selectedId = list[0]?.id || null;
      host?.onChange?.();
      return;
    }

    if (e.target.closest('[data-bd-sc-new-toggle]')) {
      newFormOpen = !newFormOpen;
      if (!newFormOpen) newFormCardId = '';
      host?.onChange?.();
      return;
    }

    if (e.target.closest('[data-bd-sc-addopt-toggle]')) {
      addOptOpen = !addOptOpen;
      host?.onChange?.();
      return;
    }

    const row = e.target.closest('[data-bd-sc-round]');
    if (row) {
      openRound(row.dataset.bdScRound);
      return;
    }

    const openCardBtn = e.target.closest('[data-bd-sc-open-card]');
    if (openCardBtn) {
      host?.openCard?.(openCardBtn.dataset.bdScOpenCard);
      return;
    }

    const playBtn = e.target.closest('[data-bd-sc-play]');
    if (playBtn) {
      const oid = playBtn.dataset.bdScPlay;
      const audio = root.querySelector(`audio[data-bd-sc-media="${CSS.escape(oid)}"]`);
      if (!audio) return;
      if (audio.paused) {
        pauseOtherMedia(audio);
        audio.play().catch(() => toast('Could not play audio'));
      } else {
        audio.pause();
      }
      return;
    }

    const loopBtn = e.target.closest('[data-bd-sc-loop]');
    if (loopBtn) {
      const oid = loopBtn.dataset.bdScLoop;
      const media = root.querySelector(`[data-bd-sc-media="${CSS.escape(oid)}"]`);
      const next = !(media ? media.loop : loopPrefs.get(oid));
      loopPrefs.set(oid, next);
      if (media) media.loop = next;
      loopBtn.classList.toggle('bd-btn--on', next);
      loopBtn.setAttribute('aria-pressed', String(next));
      return;
    }

    const zoomBtn = e.target.closest('[data-bd-sc-zoom]');
    if (zoomBtn) {
      lightboxOptId = zoomBtn.dataset.bdScZoom;
      renderLightbox();
      return;
    }

    if (e.target.closest('[data-bd-sc-lb-close]') || e.target.id === 'bd-lightbox-bg') {
      closeLightbox();
      return;
    }

    const stepBtn = e.target.closest('[data-bd-sc-lb-step]');
    if (stepBtn) {
      stepLightbox(Number(stepBtn.dataset.bdScLbStep));
      return;
    }

    const vBtn = e.target.closest('[data-bd-sc-verdict]');
    if (vBtn) {
      const oid = vBtn.dataset.bdScOid;
      const wanted = vBtn.dataset.bdScVerdict;
      const r = findRound(selectedId);
      const cur = r?.options?.find(o => o.id === oid)?.verdict || 'none';
      const next = cur === wanted ? 'none' : wanted;
      try {
        const res = await api.patch(`${API}/options/${encodeURIComponent(oid)}`, { verdict: next });
        mergeRound(res.round);
        host?.onChange?.();
        if (lightboxOptId) renderLightbox();
      } catch (err) { toast(err.message || 'Could not update verdict'); }
      return;
    }

    const delOpt = e.target.closest('[data-bd-sc-del-opt]');
    if (delOpt) {
      try {
        const res = await api.del(`${API}/options/${encodeURIComponent(delOpt.dataset.bdScDelOpt)}`);
        mergeRound(res.round);
        host?.onChange?.();
      } catch (err) { toast(err.message || 'Could not remove option'); }
      return;
    }

    const delRound = e.target.closest('[data-bd-sc-del-round]');
    if (delRound) {
      const rid = delRound.dataset.bdScDelRound;
      if (delRoundArmed !== rid) {
        delRoundArmed = rid;
        clearTimeout(delRoundTimer);
        delRoundTimer = setTimeout(() => { delRoundArmed = null; host?.onChange?.(); }, 3500);
        host?.onChange?.();
        return;
      }
      clearTimeout(delRoundTimer);
      delRoundArmed = null;
      try {
        await api.del(`${API}/${encodeURIComponent(rid)}`);
        selectedId = null;
        await load({ quiet: true });
        toast('Scratchpad round deleted');
      } catch (err) { toast(err.message || 'Could not delete round'); }
      return;
    }

    const setSt = e.target.closest('[data-bd-sc-set-status]');
    if (setSt) {
      const rid = setSt.dataset.bdScId;
      const nextStatus = setSt.dataset.bdScSetStatus;
      try {
        const res = await api.patch(`${API}/${encodeURIComponent(rid)}`, { status: nextStatus });
        mergeRound(res.round);
        if (nextStatus === 'archived' && statusFilter !== 'archived') {
          const nextVis = filteredRounds()[0];
          selectedId = nextVis ? nextVis.id : null;
        }
        host?.onChange?.({ reloadBoard: true });
        if (nextStatus === 'archived') toast('Moved to Scratchpad Archive');
        else if (nextStatus === 'review') toast('Restored to Ready for Mike');
      } catch (err) { toast(err.message || 'Could not update status'); }
      return;
    }

    const incBtn = e.target.closest('[data-bd-sc-incorporate]');
    if (incBtn) {
      const rid = incBtn.dataset.bdScId;
      const status = incBtn.dataset.bdScIncorporate;
      const fb = roundFeedbackDrafts.has(rid) ? roundFeedbackDrafts.get(rid) : (findRound(rid)?.feedback || '');
      try {
        const res = await api.post(`${API}/${encodeURIComponent(rid)}/incorporate`, {
          status,
          feedback: fb,
          post_to_card: postToCard,
        });
        roundFeedbackDrafts.delete(rid);
        mergeRound(res.round);
        host?.onChange?.({ reloadBoard: Boolean(res.comment) });
        toast(res.comment ? 'Decision saved and posted to card' : (status === 'decided' ? 'Picks approved' : 'Asked for more options'));
      } catch (err) { toast(err.message || 'Could not save decision'); }
      return;
    }
  });

  root.addEventListener('input', e => {
    if (e.target.id === 'bd-search' && host?.isScratchActive?.()) {
      searchQuery = e.target.value;
      host?.onChange?.();
      return;
    }
    if (e.target.matches('[data-bd-sc-round-fb]')) {
      roundFeedbackDrafts.set(e.target.dataset.bdScRoundFb, e.target.value);
      return;
    }
    if (e.target.matches('[data-bd-sc-opt-fb]')) {
      const oid = e.target.dataset.bdScOptFb;
      const val = e.target.value;
      optNoteDrafts.set(oid, val);
      clearTimeout(optNoteTimers.get(oid));
      optNoteTimers.set(oid, setTimeout(async () => {
        try {
          const res = await api.patch(`${API}/options/${encodeURIComponent(oid)}`, { feedback: val });
          mergeRound(res.round);
          if (optNoteDrafts.get(oid) === val) optNoteDrafts.delete(oid);
        } catch { /* keep draft */ }
      }, 650));
    }
  });

  root.addEventListener('change', async e => {
    if (e.target.matches('[data-bd-sc-post-card]')) {
      postToCard = e.target.checked;
      return;
    }
    const asg = e.target.closest('[data-bd-sc-assignee]');
    if (asg) {
      try {
        const res = await api.patch(`${API}/${encodeURIComponent(asg.dataset.bdScAssignee)}`, { assignee: asg.value });
        mergeRound(res.round);
        host?.onChange?.();
      } catch (err) { toast(err.message || 'Could not update assignee'); }
    }
  });

  root.addEventListener('submit', async e => {
    const createForm = e.target.closest('[data-bd-sc-create]');
    if (createForm) {
      e.preventDefault();
      const fd = new FormData(createForm);
      const title = String(fd.get('title') || '').trim();
      if (!title) return;
      try {
        const res = await api.post(API, {
          project_slug: 'overland',
          title,
          item_id: String(fd.get('item_id') || ''),
          assignee: String(fd.get('assignee') || 'unassigned'),
          prompt: String(fd.get('prompt') || '').trim(),
          status: 'request',
          created_by: 'mike',
        });
        newFormOpen = false;
        newFormCardId = '';
        mergeRound(res.round);
        selectedId = res.round.id;
        host?.onChange?.({ reloadBoard: Boolean(res.round.item_id) });
        toast('Scratchpad round created');
      } catch (err) { toast(err.message || 'Could not create round'); }
      return;
    }

    const optForm = e.target.closest('[data-bd-sc-addopt-form]');
    if (optForm) {
      e.preventDefault();
      const rid = optForm.dataset.bdScAddoptForm;
      const fd = new FormData(optForm);
      const label = String(fd.get('label') || '').trim();
      const notes = String(fd.get('notes') || '').trim();
      const fileInput = optForm.querySelector('input[type="file"]');
      const file = fileInput?.files?.[0] || null;
      if (!file && !label) { toast('Add a file or a label'); return; }
      uploading = true;
      host?.onChange?.();
      try {
        const res = file
          ? await uploadFile(rid, file, { label, notes })
          : await api.post(`${API}/${encodeURIComponent(rid)}/options`, { label, notes, added_by: 'mike' });
        mergeRound(res.round);
        addOptOpen = false;
        toast('Option added');
      } catch (err) {
        toast(err.message || 'Could not add option');
      } finally {
        uploading = false;
        host?.onChange?.();
      }
    }
  });

  // Drag-and-drop local files onto the options grid
  root.addEventListener('dragover', e => {
    const dz = e.target.closest('[data-bd-sc-dropzone]');
    if (!dz || !e.dataTransfer?.types?.includes('Files')) return;
    e.preventDefault();
    dz.classList.add('is-drop-over');
  });
  root.addEventListener('dragleave', e => {
    const dz = e.target.closest('[data-bd-sc-dropzone]');
    if (dz && !dz.contains(e.relatedTarget)) dz.classList.remove('is-drop-over');
  });
  root.addEventListener('drop', async e => {
    const dz = e.target.closest('[data-bd-sc-dropzone]');
    if (!dz || !e.dataTransfer?.files?.length) return;
    e.preventDefault();
    dz.classList.remove('is-drop-over');
    const rid = dz.dataset.bdScDropzone;
    const files = [...e.dataTransfer.files];
    uploading = true;
    host?.onChange?.();
    let added = 0;
    try {
      for (const f of files) {
        const res = await uploadFile(rid, f);
        mergeRound(res.round);
        added++;
      }
      if (added) toast(`Added ${added} option${added === 1 ? '' : 's'}`);
    } catch (err) {
      toast(err.message || 'Upload failed');
    } finally {
      uploading = false;
      host?.onChange?.();
    }
  });
}
