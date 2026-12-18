// Unreal / Project Board (#view-unreal): Overland task overview, feature specs, and live tools/studio sync.
//
// Everything uses .bd* / [data-bd-*]; never reuse [data-act] or [data-date].
// Never call window.confirm() or window.prompt() (inline armed buttons & forms instead).
import * as api from './api.js';
import * as scratch from './board-scratch.js';
import * as agents from './board-agents.js';
import * as usage from './board-usage.js';
import { $, esc, ico, safeUrl, ago, toast } from './util.js';

const API = '/api/owner/board';
const root = $('#view-unreal');
const STORAGE_MOBILE_STAGE = 'unreal-board-stage';

const STAGES = [
  { id: 'idea', label: 'Ideas' },
  { id: 'spec', label: 'Specs' },
  { id: 'ready', label: 'Ready' },
  { id: 'in_progress', label: 'In progress' },
  { id: 'review', label: 'Review' },
  { id: 'done', label: 'Completed' },
];
const STAGE_LABELS = Object.fromEntries(STAGES.map(s => [s.id, s.label]));
const AREAS = ['World', 'Gameplay', 'Vehicles', 'Characters', 'Zombies', 'Interface', 'Audio', 'Core', 'Project'];
const AGENTS = [['claude', 'Claude'], ['gemini', 'Gemini'], ['codex', 'Codex'], ['mike', 'Mike'], ['unassigned', 'Nobody yet']];
const AGENT_LABELS = Object.fromEntries(AGENTS);
const SPEC_TEMPLATE = `## Goal
What this feature achieves and why.

## Rules
- Key constraints or design choices.

## Files
- Expected folders or files to touch.

## Done when
- [ ] First check
- [ ] Tested in the editor

## Open questions
- None.
`;

let active = false, started = false, mounted = false;
let viewMode = 'board';         // 'board' | 'scratch' | 'agents' | 'completed'
let mobileStage = loadPref(STORAGE_MOBILE_STAGE, STAGES.map(s => s.id), 'idea');

let boardData = null;
let loading = false;
let loadError = null;

// Filters
let query = '';
const areaFilter = new Set(), agentFilter = new Set();
let needsMikeOnly = false;
let doneQuery = '', doneGroup = 'area', doneUnticked = false;
let locksOpen = false;

// Drawer
let selectedId = null;
let specTab = 'preview';        // 'edit' | 'preview'
let promoteOpen = false;
let deleteArmedId = null;
let deleteArmTimer = 0;
let saveTimer = 0;
let dirtyBody = null;           // unsaved body string while typing
let dirtyTitle = null;
const unsaved = new Map();      // item id -> { body, title } a save failed on after its card was left; back when it is opened
let saving = false;
let draggingId = null;
let fullSpecOpen = false;       // Review panel: the spec is folded away until asked for
const drafts = new Map();       // item id -> note being written, so a refresh of the board never loses it

// Review modal
let reviewModal = null;         // { name, body, loading, error }

function loadPref(key, allowed, fallback) {
  try {
    const v = localStorage.getItem(key);
    return allowed.includes(v) ? v : fallback;
  } catch { return fallback; }
}
function savePref(key, val) { try { localStorage.setItem(key, val); } catch { /* ignore */ } }

// ---- safe Markdown renderer (every text node passes through esc() + safeUrl()) ----

function inlineFmt(text) {
  const parts = [];
  let i = 0;
  const src = String(text ?? '');
  const codeRe = /`([^`\n]+)`/g;
  let m;
  while ((m = codeRe.exec(src))) {
    if (m.index > i) parts.push(fmtLinks(src.slice(i, m.index)));
    parts.push(`<code>${esc(m[1])}</code>`);
    i = m.index + m[0].length;
  }
  if (i < src.length) parts.push(fmtLinks(src.slice(i)));
  return parts.join('');
}

function fmtLinks(text) {
  let out = esc(text);
  out = out.replace(/\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g, (_, label, url) => {
    return `<a href="${safeUrl(url)}" target="_blank" rel="noopener noreferrer">${label}</a>`;      // `out` is escaped already
  });
  out = out.replace(/\*\*([^*\n]+)\*\*/g, '<strong>$1</strong>');
  out = out.replace(/\*([^*\n]+)\*/g, '<em>$1</em>');
  return out;
}

function renderMarkdown(body, { interactive = false } = {}) {
  const lines = String(body || '').split('\n');
  const out = [];
  let inList = false;
  let inCode = false;
  let codeBuf = [];

  const closeList = () => { if (inList) { out.push('</ul>'); inList = false; } };

  lines.forEach((raw, idx) => {
    if (raw.trim().startsWith('```')) {
      closeList();
      if (!inCode) { inCode = true; codeBuf = []; }
      else { out.push(`<pre><code>${esc(codeBuf.join('\n'))}</code></pre>`); inCode = false; }
      return;
    }
    if (inCode) { codeBuf.push(raw); return; }

    const h = raw.match(/^(#{1,3})\s+(.*)$/);
    if (h) {
      closeList();
      const lvl = h[1].length;
      out.push(`<h${lvl}>${inlineFmt(h[2])}</h${lvl}>`);
      return;
    }

    const chk = raw.match(/^\s*[-*]\s+\[([ xX])\]\s+(.*)$/);
    if (chk) {
      if (!inList) { out.push('<ul>'); inList = true; }
      const checked = chk[1].toLowerCase() === 'x';
      const dis = interactive ? '' : ' disabled';
      out.push(
        `<li class="bd-check-row${checked ? ' is-done' : ''}">` +
        `<input type="checkbox" data-bd-check="${idx}"${checked ? ' checked' : ''}${dis}>` +
        `<span>${inlineFmt(chk[2])}</span></li>`
      );
      return;
    }

    const li = raw.match(/^\s*[-*]\s+(.*)$/);
    if (li) {
      if (!inList) { out.push('<ul>'); inList = true; }
      out.push(`<li>${inlineFmt(li[1])}</li>`);
      return;
    }

    closeList();
    if (raw.trim()) out.push(`<p>${inlineFmt(raw)}</p>`);
  });

  if (inCode) out.push(`<pre><code>${esc(codeBuf.join('\n'))}</code></pre>`);
  closeList();
  return out.join('') || '<p class="bd-col__empty">No spec details yet.</p>';
}

// ---- lifecycle & data ----

export function onView(v) {
  const was = active;
  active = v === 'unreal';
  if (active && !started) {
    started = true;
    mountShell();
    scratch.init({
      root,
      getItems: itemsList,
      isScratchActive: () => viewMode === 'scratch',
      openCard: id => {
        const item = findItem(id);
        viewMode = item?.stage === 'done' ? 'completed' : 'board';
        selectItem(id);
      },
      renderMarkdown,
      onChange: ({ reloadBoard = false } = {}) => {
        renderBar();
        if (viewMode === 'scratch') {
          renderFilters();
          renderMain();
          scratch.renderLightbox();
        }
        if (reloadBoard) loadBoard({ quiet: true });
      },
    });
    agents.init({
      getItems: itemsList,
      isActive: () => active && viewMode === 'agents',
      openCard: id => {
        const item = findItem(id);
        viewMode = item?.stage === 'done' ? 'completed' : 'board';
        selectItem(id);
      },
      renderMarkdown,
      onChange: () => {
        renderBar();
        if (viewMode === 'agents') { renderFilters(); renderMain(); }
      },
    });
    bindEvents();
    scratch.bindEvents(root);
    agents.bindEvents(root);
    api.subscribe(() => {
      if (active) {
        loadBoard({ quiet: true });
        if (viewMode === 'scratch' && !scratch.isTypingInScratch()) scratch.load({ quiet: true });
      }
    }, ok => {
      if (ok && active) {
        loadBoard({ quiet: true });
        if (viewMode === 'scratch' && !scratch.isTypingInScratch()) scratch.load({ quiet: true });
      }
    }, '/api/owner/events', ['board']);
    api.subscribe(() => {
      if (active && viewMode === 'agents') agents.load({ quiet: true });
    }, () => {}, '/api/owner/events', ['agents']);
  }
  if (active && !was) {
    loadBoard();
    if (viewMode === 'scratch') scratch.load();
    if (viewMode === 'agents') agents.load();
  }
  if (!active && was) agents.onHidden();
  usage.onView(active);
}

function isEditingInView() {
  const el = document.activeElement;
  return Boolean(draggingId || dirtyBody !== null || dirtyTitle !== null || scratch.isTypingInScratch()
    || (el && root.contains(el) && el.matches('input, textarea, select') && !el.closest('#bd-filters')));
}

// The board comes without completed cards' specs and notes (there will be hundreds); one is fetched whole when opened.
async function fillSelected() {
  const id = selectedId;
  if (!findItem(id)?.trimmed) return;
  try { mergeUpdatedItem((await api.get(`${API}/items/${encodeURIComponent(id)}`)).item); }
  catch (err) { toast(err.message || 'Could not open the card'); }
}

async function loadBoard({ quiet = false } = {}) {
  if (!quiet) { loading = true; render(); }
  try {
    boardData = await api.get(`${API}?project=overland&lite=1`);
    loadError = null;
    await fillSelected();
  } catch (err) {
    loadError = err.message || 'Could not load board.';
  } finally {
    loading = false;
    if (quiet && isEditingInView()) renderBar();
    else render();
  }
}

function itemsList() {
  return boardData?.items || [];
}

function findItem(id) {
  return itemsList().find(i => i.id === id) || null;
}

function isLandedStudio(item) {
  return Boolean(item?.studio && item.studio.status === 'landed');
}

// Mike moved it back from Review and no agent has claimed it yet, so he can still change his mind.
function isSentBack(item) {
  return Boolean(item?.studio?.sent_back);
}

function allowedStudioStages(item) {
  const st = item?.studio;
  if (!st) return [];
  const linked = item.source === 'linked';
  if (st.status === 'landed') return ['in_progress', 'review', 'done'];
  if (st.status === 'dropped') return ['done'];
  if (st.sent_back) return ['ready', 'in_progress', 'review'];
  if (st.status === 'open' || st.status === 'active') return [...(linked ? ['idea', 'spec'] : []), 'ready', 'in_progress', 'done'];
  if (st.status === 'review') return ['ready', 'review', 'done'];
  return [item.stage];
}

function canReassignStudio(item) {
  return Boolean(item?.studio && (item.studio.status === 'open' || item.studio.status === 'active'));
}

function canDragItem(item) {
  return Boolean(item && (item.source === 'board' || allowedStudioStages(item).length > 1));
}

function canDropInStage(item, stage) {
  if (!item || item.stage === stage) return false;
  if (item.source === 'board') return true;
  return allowedStudioStages(item).includes(stage);
}

const needsMike = item => item.needs_mike && item.stage !== 'done';
const agentOf = item => (AGENT_LABELS[item.assignee] ? item.assignee : 'unassigned');
const untickedCount = item => Math.max(0, item.check_total - item.check_done);

function matchesText(item, text) {
  const words = text.trim().toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return true;
  const hay = `${item.title} ${item.id} ${item.linked_task_id} ${item.area} ${item.assignee} ${item.body} ${(item.tags || []).join(' ')} ${item.files_hint}`.toLowerCase();
  return words.every(w => hay.includes(w));
}

/** What is still open, filtered. `skip` leaves one group of filters out, for the counts on that group's own buttons. */
function openItems(skip = '') {
  return itemsList().filter(item => item.stage !== 'done'
    && (skip === 'mike' || !needsMikeOnly || needsMike(item))
    && (skip === 'area' || !areaFilter.size || areaFilter.has(item.area))
    && (skip === 'agent' || !agentFilter.size || agentFilter.has(agentOf(item)))
    && matchesText(item, query));
}
const isFiltered = () => Boolean(query.trim() || areaFilter.size || agentFilter.size || needsMikeOnly);

// ---- DOM shell ----

function mountShell() {
  if (mounted) return;
  mounted = true;
  root.innerHTML = `
    <div class="bd" id="bd-root">
      <div class="bd-bar" id="bd-bar"></div>
      <div class="bd-filters" id="bd-filters"></div>
      <div class="bd-stage-pills" id="bd-stage-pills"></div>
      <div class="bd-main" id="bd-main"></div>
      <div class="bd-drawer-backdrop" id="bd-drawer-bg" hidden></div>
      <div class="bd-modal-backdrop" id="bd-modal-bg" hidden></div>
      <div class="bd-modal-backdrop" id="bd-lightbox-bg" hidden></div>
    </div>
  `;
}

// ---- Rendering ----

function render() {
  if (!mounted) return;
  renderBar();
  renderFilters();
  renderStagePills();
  renderMain();
  renderDrawer();
  renderReviewModal();
  scratch.renderLightbox();
}

function renderBar() {
  const doneCnt = itemsList().filter(i => i.stage === 'done').length;
  const scCounts = scratch.getCounts() || boardData?.scratch_counts || { open: 0, review: 0 };
  const scReview = scCounts.review || 0;
  const scOpen = scCounts.open || 0;
  const scBadge = scReview
    ? `<span class="bd-cnt bd-cnt--warn" title="${scReview} ready for your review">${scReview}</span>`
    : (scOpen ? `<span class="bd-cnt">${scOpen}</span>` : '');
  const agWorking = agents.getCounts().working;
  const tab = (id, label) => `<button class="bd-tab" type="button" role="tab" data-bd-view="${id}" aria-selected="${viewMode === id}">${label}</button>`;
  $('#bd-bar', root).innerHTML = `
    <div class="bd-bar__left">
      <span class="bd-brand">${ico('unreal')}<span>Overland</span></span>
      <div class="bd-tabs" role="tablist" aria-label="Board view">
        ${tab('board', 'Board')}
        ${tab('scratch', `Scratchpad ${scBadge}`)}
        ${tab('agents', `Agents${agWorking ? ` <span class="bd-cnt bd-cnt--live" title="${agWorking} working now">${agWorking}</span>` : ''}`)}
        ${tab('completed', `Completed <span class="bd-cnt">${doneCnt}</span>`)}
      </div>
    </div>
    <div class="bd-bar__right">
      ${machineHtml()}
      <button class="bd-btn" type="button" data-bd-refresh title="Refresh" aria-label="Refresh">${ico('refresh')}</button>
      <button class="bd-btn bd-btn--primary" type="button" data-bd-new>${ico('plus')}<span>New idea</span></button>
    </div>
    ${locksOpen && boardData?.studio?.locks?.length ? `<div class="bd-locks-panel">${boardData.studio.locks.map(k =>
      `<span class="bd-lock-chip">${ico('lock')}${esc(k.path)} <span>(${esc(k.task)})</span></span>`).join('')}</div>` : ''}
  `;
}

/** Who has the PC, what is locked, and any agent asking the other for something. */
function machineHtml() {
  const st = boardData?.studio;
  if (!st?.available) return '';
  const locks = st.locks || [], ask = (st.asks || [])[0];
  return `
    ${ask ? `<span class="bd-stat"><span class="bd-dot bd-dot--warn"></span>${esc(ask.caller)} asked ${esc(ask.target)}: <strong>${esc(ask.task)}</strong></span>` : ''}
    <span class="bd-stat"><span class="bd-dot bd-dot--${st.lease ? 'warn' : 'ok'}"></span>${st.lease
      ? `<strong>${esc(st.lease.agent === 'codex' ? 'Codex' : st.lease.agent)}</strong> has the PC: ${esc(st.lease.what)}, ${esc(ago(st.lease.at))}` : `PC free${locks.length ? '' : ', nothing locked'}`}</span>
    ${locks.length ? `<button class="bd-btn bd-btn--sm${locksOpen ? ' bd-btn--on' : ''}" type="button" data-bd-locks aria-expanded="${locksOpen}">${ico('lock')}<span>${locks.length} locked</span></button>` : ''}`;
}

const chip = (attr, label, count, on, cls = '') =>
  `<button class="bd-btn bd-btn--sm bd-chip${cls}${on ? ' bd-btn--on' : ''}" type="button" ${attr} aria-pressed="${on}">${esc(label)} <span class="bd-cnt">${count}</span></button>`;

// The Find box is made once per view and left alone after that, so typing is never interrupted by a refresh.
function renderFilters() {
  const el = $('#bd-filters', root);
  if (el.dataset.for !== viewMode) {
    el.dataset.for = viewMode;
    el.innerHTML = `
      <input class="bd-input bd-search" type="search" id="bd-search" placeholder="Find…" aria-label="${viewMode === 'agents' ? 'Find a session' : 'Find a card'}" value="${esc(viewMode === 'board' ? query : viewMode === 'agents' ? agents.getQuery() : doneQuery)}">
      <div class="bd-chips" id="bd-chips"></div>`;
  }
  const el2 = $('#bd-chips', root);
  if (viewMode === 'scratch') {
    scratch.renderFilterBar(el2, $('#bd-search', root));
    return;
  }
  if (viewMode === 'agents') {
    agents.renderFilterBar(el2);
    return;
  }
  if (viewMode === 'completed') {
    const unticked = itemsList().filter(i => i.stage === 'done' && untickedCount(i) && matchesText(i, doneQuery)).length;
    el2.innerHTML = `
      <span class="bd-stat">Group by</span>
      <span class="bd-chips__set">${[['area', 'Area'], ['day', 'Day'], ['agent', 'Agent']].map(([id, label]) =>
        `<button class="bd-btn bd-btn--sm${doneGroup === id ? ' bd-btn--on' : ''}" type="button" data-bd-group="${id}" aria-pressed="${doneGroup === id}">${label}</button>`).join('')}</span>
      ${chip('data-bd-unticked', 'Has unticked items', unticked, doneUnticked)}`;
    return;
  }
  const count = (list, test) => list.filter(test).length;
  const byArea = openItems('area'), byAgent = openItems('agent'), open = itemsList().filter(i => i.stage !== 'done');
  el2.innerHTML = `
    <span class="bd-chips__set">${AREAS.filter(a => areaFilter.has(a) || open.some(i => i.area === a)).map(a =>
      chip(`data-bd-area="${a}"`, a, count(byArea, i => i.area === a), areaFilter.has(a))).join('')}</span>
    <span class="bd-chips__set">${AGENTS.filter(([id]) => agentFilter.has(id) || open.some(i => agentOf(i) === id)).map(([id, label]) =>
      chip(`data-bd-agent="${id}"`, label, count(byAgent, i => agentOf(i) === id), agentFilter.has(id), id === 'claude' || id === 'gemini' || id === 'codex' ? ` bd-ag-chip--${id}` : '')).join('')}</span>
    ${chip('data-bd-needs-mike', 'Needs Mike', count(openItems('mike'), needsMike), needsMikeOnly, ' bd-btn--warn')}
    ${isFiltered() ? '<button class="bd-link" type="button" data-bd-clear>Clear filters</button>' : ''}`;
}

function renderStagePills() {
  const el = $('#bd-stage-pills', root);
  if (viewMode !== 'board') { el.innerHTML = ''; return; }
  const items = openItems();
  el.innerHTML = STAGES.filter(s => s.id !== 'done').map(s => {
    const cnt = items.filter(i => i.stage === s.id).length;
    return `<button class="bd-btn bd-btn--sm${mobileStage === s.id ? ' bd-btn--on' : ''}" type="button" data-bd-mstage="${s.id}">${esc(s.label)} <span class="bd-cnt">${cnt}</span></button>`;
  }).join('');
}

const cardAttrs = item => `data-bd-card="${esc(item.id)}" tabindex="0"${canDragItem(item) ? ' draggable="true"' : ''}`;
const priorityHtml = item => (item.priority === 'high' || item.priority === 'urgent')
  ? `<span class="bd-prio bd-prio--${item.priority}">${item.priority === 'high' ? 'High' : 'Urgent'}</span>` : '';
const mikePill = item => (needsMike(item) ? '<span class="bd-pill bd-pill--mike">Needs Mike</span>' : '');

/** Review, but the agent has not put it on main yet: nothing to play, nothing to sign off. */
const isLanding = item => item.stage === 'review' && item.source !== 'board' && !isLandedStudio(item);

function stageBtn(item, stage, label, cls = '') {
  return `<button class="bd-btn${cls} bd-btn--sm" type="button" data-bd-set-stage="${stage}" data-bd-item="${esc(item.id)}">${label}</button>`;
}

const shortAgo = t => ago(t).replace('just now', 'now').replace(/ (min|h|d) ago$/, (_, u) => u[0]);

function renderCardHtml(item) {
  const meta = [
    `<b class="bd-agent bd-agent--${agentOf(item)}">${esc(AGENT_LABELS[agentOf(item)])}</b>`,
    `<span>${esc(item.area)}</span>`,
    item.check_total ? `<span title="${item.check_done} of ${item.check_total} ticked">${item.check_done}/${item.check_total}</span>` : '',
    item.comment_count ? `<span>${item.comment_count} note${item.comment_count === 1 ? '' : 's'}</span>` : '',
    priorityHtml(item),
  ];
  for (const [kind, ch] of Object.entries(item.studio?.checks || {})) if (!ch.ok) meta.push(`<span class="bd-bad">${esc(kind)} failed</span>`);
  const line = isSentBack(item) ? `Sent back, waiting for ${esc(AGENT_LABELS[agentOf(item)])}`
    : isLanding(item) ? 'Not on main yet' : '';
  const scPill = item.scratch_total
    ? `<button class="bd-pill ${item.scratch_review ? 'bd-pill--mike' : 'bd-pill--studio'} bd-pill--btn" type="button" data-bd-open-scratch="${esc(item.id)}" title="Open in Scratchpad">${ico('spark')}<span>${item.scratch_review ? `${item.scratch_review} to pick` : `${item.scratch_total} scratchpad`}</span></button>`
    : '';
  return `
    <article class="bd-card${item.id === selectedId ? ' is-selected' : ''}" ${cardAttrs(item)}>
      ${mikePill(item) || scPill ? `<div class="bd-card__meta">${mikePill(item)}${scPill}</div>` : ''}
      <div class="bd-card__title">${esc(item.title)}</div>
      <div class="bd-card__line">${meta.join('')}<time title="Last change">${esc(item.updated_at ? shortAgo(item.updated_at) : '')}</time></div>
      ${line ? `<div class="bd-card__note">${line}</div>` : ''}
      ${item.stage === 'review' && !isLanding(item) ? `<div class="bd-card__acts">${
        stageBtn(item, 'done', 'Mark done', ' bd-btn--primary')}${stageBtn(item, 'in_progress', 'Back to in progress')}</div>` : ''}
    </article>`;
}

/** Ideas are one line each, under their area. */
function renderIdeas(items) {
  return AREAS.map(area => [area, items.filter(i => i.area === area)]).filter(([, list]) => list.length).map(([area, list]) => `
    <div class="bd-ideas">
      <h3 class="bd-ideas__area">${esc(area)}</h3>
      ${list.map(item => `<div class="bd-idea${item.id === selectedId ? ' is-selected' : ''}" ${cardAttrs(item)}>
        <span class="bd-idea__title">${esc(item.title)}</span>${mikePill(item)}${priorityHtml(item)}</div>`).join('')}
    </div>`).join('');
}

const dayFmt = new Intl.DateTimeFormat('en-GB', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });
const whenFmt = new Intl.DateTimeFormat('en-GB', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });
const doneAt = item => (item.completed_at || item.updated_at || 0) * 1000;

function renderCompleted() {
  const items = itemsList().filter(i => i.stage === 'done' && (!doneUnticked || untickedCount(i)) && matchesText(i, doneQuery))
    .sort((a, b) => doneAt(b) - doneAt(a));
  if (!items.length) return `<div class="bd-col__empty">${doneQuery || doneUnticked ? 'Nothing matches.' : 'Nothing completed yet.'}</div>`;
  const groups = new Map();
  for (const i of items) {
    const key = doneGroup === 'day' ? dayFmt.format(doneAt(i)) : doneGroup === 'agent' ? AGENT_LABELS[agentOf(i)] : i.area;
    groups.set(key, [...(groups.get(key) || []), i]);
  }
  const keys = doneGroup === 'area' ? AREAS.filter(a => groups.has(a)) : [...groups.keys()];
  return `<div class="bd-done">${keys.map(key => `
    <section class="bd-done__group">
      <h3 class="bd-done__head">${esc(key)} <span class="bd-cnt">${groups.get(key).length}</span></h3>
      ${groups.get(key).map(i => {
        const left = untickedCount(i);
        return `<div class="bd-done__row${i.id === selectedId ? ' is-selected' : ''}" data-bd-card="${esc(i.id)}" tabindex="0">
          <span class="bd-done__title">${esc(i.title)}</span>
          <span>${esc(i.area)}</span>
          <b class="bd-agent bd-agent--${agentOf(i)}">${esc(AGENT_LABELS[agentOf(i)])}</b>
          <span${left ? ' class="bd-warn"' : ''}>${!i.check_total ? 'No checklist' : left ? `${left} of ${i.check_total} unticked` : `All ${i.check_total} ticked`}</span>
          <time>${esc(doneAt(i) ? whenFmt.format(doneAt(i)) : '')}</time>
        </div>`;
      }).join('')}
    </section>`).join('')}</div>`;
}

function renderMain() {
  const el = $('#bd-main', root);
  if (loading && !boardData) {
    el.innerHTML = `<div class="bd-col__empty">Loading Overland board…</div>`;
    return;
  }
  if (loadError) {
    el.innerHTML = `<div class="bd-callout"><strong>Could not load board</strong>${esc(loadError)}</div>`;
    return;
  }

  if (viewMode === 'scratch') {
    el.innerHTML = scratch.renderMainHtml();
    scratch.afterRender(el);
    return;
  }
  if (viewMode === 'completed') { el.innerHTML = renderCompleted(); return; }
  if (viewMode === 'agents') { agents.renderInto(el); return; }

  const items = openItems();
  el.innerHTML = `<div class="bd-kanban">${STAGES.map(s => {
    const all = itemsList().filter(i => i.stage === s.id).length;
    const attrs = `data-stage="${s.id}" data-bd-drop-stage="${s.id}"`;
    // Completed is always a strip (its cards have their own tab), and so is an empty column. Both still take a drop.
    if (s.id === 'done' || (!all && s.id !== 'idea' && s.id !== 'spec')) {
      const inner = `<span class="bd-col__bar"></span><b>${all}</b><span class="bd-fold__name">${esc(s.label)}</span>`;
      return s.id === 'done' ? `<button class="bd-col bd-fold" type="button" ${attrs} data-bd-view="completed" title="Show completed">${inner}</button>`
        : `<section class="bd-col bd-fold${mobileStage === s.id ? ' is-mobile-active' : ''}" ${attrs} aria-label="${esc(s.label)}: empty">${inner}</section>`;
    }
    const list = items.filter(i => i.stage === s.id);
    const cards = !list.length ? `<div class="bd-col__empty">${all ? 'Nothing matches' : 'Empty'}</div>`
      : s.id === 'idea' ? renderIdeas(list) : list.map(renderCardHtml).join('');
    return `
      <section class="bd-col${mobileStage === s.id ? ' is-mobile-active' : ''}" ${attrs}>
        <header class="bd-col__head">
          <span class="bd-col__title"><span class="bd-col__bar"></span>${esc(s.label)}</span>
          <span class="bd-col__count">${isFiltered() ? `${list.length} of ${all}` : all}</span>
        </header>
        <div class="bd-col__cards">${cards}</div>
        ${s.id === 'idea' || s.id === 'spec' ? `<form class="bd-quick-add" data-bd-quick-stage="${s.id}">
          <input class="bd-input" name="title" placeholder="Add ${s.id === 'idea' ? 'an idea' : 'a spec'}…" aria-label="Add ${s.id === 'idea' ? 'an idea' : 'a spec'}" maxlength="160" required>
        </form>` : ''}
      </section>`;
  }).join('')}</div>`;
}

/** The Review panel: what is new, what to check, and the answer. Sits above the card's details. */
function renderReviewPanel(item) {
  const r = item.review, who = AGENT_LABELS[agentOf(item)], left = untickedCount(item);
  const at = item.studio?.landed_at || r?.at || item.updated_at;
  const news = r?.news || item.studio?.handoff_state || '';
  return `
    <section class="bd-review">
      <p class="bd-stat">${esc(who)} finished this ${esc(ago(at))}. ${isLanding(item) ? 'It is not on main yet.' : isLandedStudio(item) ? 'It is on main.' : ''}</p>
      ${left ? `<div class="bd-callout"><strong>${left} of ${item.check_total} not ticked</strong>${esc(openBoxes(item.body).join(' · '))}</div>` : ''}
      <div class="bd-review__cols">
        <div><h3 class="bd-review__h">What is new</h3>${news ? `<div class="bd-review__news">${renderMarkdown(news)}</div>` : `<p class="bd-stat">${esc(who)} left no note.</p>`}</div>
        <div><h3 class="bd-review__h bd-review__h--check">Please check</h3>${r?.check.length
          ? `<ul class="bd-review__check">${r.check.map(c => `<li>${inlineFmt(c)}</li>`).join('')}</ul>` : `<p class="bd-stat">Nothing in particular.</p>`}</div>
      </div>
      <label class="bd-prop"><span>Your note</span>
        <textarea class="bd-textarea" rows="3" data-bd-draft placeholder="What should change?">${esc(drafts.get(item.id) || '')}</textarea></label>
      <div class="bd-review__acts">
        ${isLanding(item) ? '' : `<button class="bd-btn bd-btn--primary" type="button" data-bd-answer="done">Mark done</button>
        <button class="bd-btn" type="button" data-bd-answer="in_progress">Send back with note</button>`}
        <button class="bd-btn" type="button" data-bd-answer="">Only post the note</button>
        <button class="bd-btn bd-review__spec${fullSpecOpen ? ' bd-btn--on' : ''}" type="button" data-bd-fullspec aria-expanded="${fullSpecOpen}">Full spec</button>
      </div>
    </section>`;
}
const openBoxes = body => [...String(body || '').matchAll(/^\s*[-*]\s+\[ \]\s+(.*)$/gm)].map(m => m[1]);

function renderDetailInner(item) {
  // Its spec is still on the way (fillSelected): never offer an empty editor that would save over it.
  if (item.trimmed) return `<h2 class="bd-title-static">${esc(item.title)}</h2><p class="bd-col__empty">Loading…</p>`;
  const reviewing = item.stage === 'review';
  const isStudioOnly = item.source === 'studio';
  const isLinked = item.source === 'linked';
  const editable = item.source === 'board';
  const bodyVal = (dirtyBody !== null && item.id === selectedId) ? dirtyBody : item.body;
  const titleVal = (dirtyTitle !== null && item.id === selectedId) ? dirtyTitle : item.title;

  const studioBlock = (() => {
    if (item.studio) {
      const st = item.studio;
      const checksHtml = Object.entries(st.checks || {}).map(([k, v]) =>
        `<span class="bd-pill ${v.ok ? 'bd-pill--ok' : 'bd-pill--bad'}">${esc(k)} ${v.ok ? '✓' : '✗'}</span>`
      ).join('');
      const locksHtml = (st.locks || []).map(k =>
        `<span class="bd-lock-chip">${ico('lock')}${esc(k.path)}</span>`
      ).join('');
      const reviewsHtml = (st.reviews || []).map(r => `
        <button class="bd-btn bd-btn--sm" type="button" data-bd-review="${esc(r.file)}">
          ${ico('note')}<span>${esc(r.agent === 'codex' ? 'Codex' : r.agent)}: ${esc(r.verdict || 'review')}${r.answered ? ' (answered)' : ''}</span>
        </button>
      `).join('');
      const statusLabel = st.status === 'landed'
        ? (item.stage === 'done' ? 'landed · reviewed' : 'landed on main')
        : st.sent_back ? `sent back · waiting for ${st.owner}` : st.status;
      return `
        <div class="bd-studio-box">
          <div class="bd-studio-box__row">
            <span class="bd-studio-box__title">${ico('unreal')}<span>Overland Studio · ${esc(statusLabel)}</span></span>
            <div class="bd-card__meta">
              ${st.branch ? `<span class="bd-pill">${esc(st.branch)}</span>` : ''}
              ${st.sha ? `<span class="bd-pill">${esc(st.sha.slice(0, 8))}</span>` : ''}
              ${checksHtml}
            </div>
          </div>
          ${questionHtml(item)}
          ${st.handoff_state ? `<div class="bd-stat">Handoff: <strong>${esc(st.handoff_state)}</strong></div>` : ''}
          ${st.files?.length ? `<div class="bd-stat">Scope: <strong>${esc(st.files.join(', '))}</strong></div>` : ''}
          ${locksHtml ? `<div class="bd-card__meta">${locksHtml}</div>` : ''}
          ${reviewsHtml ? `<div class="bd-card__meta">${reviewsHtml}</div>` : ''}
          ${st.task_file ? `<div class="bd-stat">File: <strong>${esc(st.task_file)}</strong></div>` : ''}
        </div>
      `;
    }
    if (editable) {
      const defaultOwner = ['gemini', 'codex', 'mike'].includes(item.assignee) ? item.assignee : 'claude';
      const defaultFiles = item.files_hint || 'Source/Overland';
      return `
        <div class="bd-studio-box">
          <div class="bd-studio-box__row">
            <span class="bd-studio-box__title">${ico('unreal')}<span>Overland Handoff</span></span>
            <button class="bd-btn bd-btn--primary bd-btn--sm" type="button" data-bd-promote-toggle>
              ${ico('send')}<span>${promoteOpen ? 'Cancel' : 'Promote to Overland'}</span>
            </button>
          </div>
          ${promoteOpen ? `
            <form class="bd-promote-form" data-bd-promote-form>
              <label class="bd-prop">
                <span>Task ID (slug)</span>
                <input class="bd-input" name="task_id" value="${esc(item.suggested_task_id || '')}" pattern="[a-z0-9][a-z0-9-]{1,40}" required>
              </label>
              <label class="bd-prop">
                <span>Owner</span>
                <select class="bd-select" name="owner">
                  <option value="claude"${defaultOwner === 'claude' ? ' selected' : ''}>Claude</option>
                  <option value="gemini"${defaultOwner === 'gemini' ? ' selected' : ''}>Gemini</option>
                  <option value="codex"${defaultOwner === 'codex' ? ' selected' : ''}>Codex</option>
                  <option value="mike"${defaultOwner === 'mike' ? ' selected' : ''}>Mike</option>
                </select>
              </label>
              <label class="bd-prop bd-promote-form__wide">
                <span>Files / Folders (comma or space separated)</span>
                <input class="bd-input" name="files" value="${esc(defaultFiles)}" placeholder="Content/Greybox, tools/map/" required>
              </label>
              <div class="bd-promote-form__acts">
                <button class="bd-btn bd-btn--sm" type="button" data-bd-promote-toggle>Cancel</button>
                <button class="bd-btn bd-btn--primary bd-btn--sm" type="submit">Create Overland Task</button>
              </div>
            </form>
          ` : ''}
        </div>
      `;
    }
    return '';
  })();

  const cardId = item.id;
  const studioStages = allowedStudioStages(item);
  const canChangeStudioStage = studioStages.length > 1;
  const canChangeStudioAssignee = canReassignStudio(item);
  const studioStageHtml = canChangeStudioStage
    ? `<label class="bd-prop"><span>Stage</span><select class="bd-select" data-bd-studio-field="stage" aria-label="Stage">${
        STAGES.filter(s => studioStages.includes(s.id))
          .map(s => `<option value="${s.id}"${item.stage === s.id ? ' selected' : ''}>${esc(s.label)}</option>`).join('')
      }</select></label>`
    : `<div class="bd-prop"><span>Stage</span><strong>${esc(STAGE_LABELS[item.stage] || item.stage)}</strong></div>`;
  const studioAssigneeHtml = canChangeStudioAssignee
    ? `<label class="bd-prop"><span>Assignee</span><select class="bd-select" data-bd-studio-field="assignee" aria-label="Assignee">
        <option value="unassigned"${item.assignee === 'unassigned' ? ' selected' : ''}>Unassigned</option>
        <option value="claude"${item.assignee === 'claude' ? ' selected' : ''}>Claude</option>
        <option value="gemini"${item.assignee === 'gemini' ? ' selected' : ''}>Gemini</option>
        <option value="codex"${item.assignee === 'codex' ? ' selected' : ''}>Codex</option>
        <option value="mike"${item.assignee === 'mike' ? ' selected' : ''}>Mike</option>
      </select></label>`
    : `<div class="bd-prop"><span>Assignee</span><strong>${esc(AGENT_LABELS[agentOf(item)] || item.assignee)}</strong></div>`;
  const propsHtml = editable ? `
    <div class="bd-props">
      <label class="bd-prop">
        <span>Stage</span>
        <select class="bd-select" data-bd-field="stage">
          ${STAGES.map(s => `<option value="${s.id}"${item.stage === s.id ? ' selected' : ''}>${esc(s.label)}</option>`).join('')}
        </select>
      </label>
      <label class="bd-prop">
        <span>Assignee</span>
        <select class="bd-select" data-bd-field="assignee">
          <option value="unassigned"${item.assignee === 'unassigned' ? ' selected' : ''}>Unassigned</option>
          <option value="claude"${item.assignee === 'claude' ? ' selected' : ''}>Claude</option>
          <option value="gemini"${item.assignee === 'gemini' ? ' selected' : ''}>Gemini</option>
          <option value="codex"${item.assignee === 'codex' ? ' selected' : ''}>Codex</option>
          <option value="mike"${item.assignee === 'mike' ? ' selected' : ''}>Mike</option>
        </select>
      </label>
      <label class="bd-prop">
        <span>Priority</span>
        <select class="bd-select" data-bd-field="priority">
          <option value="low"${item.priority === 'low' ? ' selected' : ''}>Low</option>
          <option value="normal"${item.priority === 'normal' ? ' selected' : ''}>Normal</option>
          <option value="high"${item.priority === 'high' ? ' selected' : ''}>High</option>
          <option value="urgent"${item.priority === 'urgent' ? ' selected' : ''}>Urgent</option>
        </select>
      </label>
      <label class="bd-prop">
        <span>Tags</span>
        <input class="bd-input" data-bd-field="tags" value="${esc((item.tags || []).join(', '))}" placeholder="map, vehicles">
      </label>
      <label class="bd-prop bd-prop--wide">
        <span>Files scope hint</span>
        <input class="bd-input" data-bd-field="files_hint" value="${esc(item.files_hint || '')}" placeholder="Source/Overland/Vehicles, Content/Maps">
      </label>
    </div>
  ` : `
    <div class="bd-props">
      ${studioStageHtml}
      ${studioAssigneeHtml}
      <div class="bd-prop"><span>Task ID</span><div class="bd-copy-row"><strong>${esc(cardId)}</strong><button class="bd-copy-btn" type="button" data-bd-copy="${esc(cardId)}" title="Copy task ID" aria-label="Copy task ID">${ico('copy')}</button></div></div>
      <div class="bd-prop"><span>Updated</span><strong>${esc(item.updated_at ? ago(item.updated_at) : '—')}</strong></div>
    </div>
  `;

  const showEdit = editable && specTab === 'edit';
  const specSection = `
    <div class="bd-spec-bar">
      <div class="bd-tabs">
        ${editable ? `<button class="bd-tab" type="button" data-bd-spectab="edit" aria-selected="${showEdit}">Edit</button>` : ''}
        <button class="bd-tab" type="button" data-bd-spectab="preview" aria-selected="${!showEdit}">Spec${item.check_total ? ` (${item.check_done}/${item.check_total})` : ''}</button>
      </div>
      <div class="bd-card__meta">
        ${saving ? '<span class="bd-stat">Saving…</span>' : ''}
        ${editable ? '<button class="bd-btn bd-btn--sm" type="button" data-bd-template>Insert template</button>' : ''}
      </div>
    </div>
    ${showEdit
      ? `<textarea class="bd-textarea bd-spec-editor" data-bd-body placeholder="Write feature spec in Markdown…">${esc(bodyVal)}</textarea>`
      : `<div class="bd-md">${renderMarkdown(bodyVal, { interactive: editable })}</div>`
    }
  `;

  // The note the Review panel is showing is not repeated under it.
  const notes = (item.comments || []).filter(c => !(reviewing && item.review && c.author === item.review.author && c.created_at === item.review.at));
  const commentsHtml = reviewing && !notes.length ? '' : `
    <section class="bd-comments">
      <div class="bd-comments__head">${reviewing ? 'Other notes' : 'Notes &amp; handoff'} (${notes.length})</div>
      ${notes.map(c => `
        <div class="bd-comment">
          <div class="bd-comment__top">
            <span>${esc(c.author === 'codex' ? 'Codex' : c.author)} · ${esc(ago(c.created_at))}</span>
            <button class="bd-btn bd-btn--sm bd-btn--bad" type="button" data-bd-del-comment="${esc(c.id)}" title="Delete note">×</button>
          </div>
          <div class="bd-comment__body">${esc(c.body)}</div>
        </div>
      `).join('')}
      ${reviewing ? '' : `<form class="bd-comment-form" data-bd-comment-form>
        <textarea class="bd-textarea" name="body" rows="2" data-bd-draft placeholder="Add a decision, feedback, or handoff note…">${esc(drafts.get(item.id) || '')}</textarea>
        <div class="bd-comment-form__foot">
          <span class="bd-stat">${isStudioOnly || isLinked ? 'Shared with Claude &amp; Gemini via board CLI' : ''}</span>
          <button class="bd-btn bd-btn--primary bd-btn--sm" type="submit">${ico('send')}<span>Post note</span></button>
        </div>
      </form>`}
    </section>
  `;

  const scratchStripHtml = renderScratchStrip(item);

  return `
    ${editable
      ? `<input class="bd-title-input" data-bd-title value="${esc(titleVal)}" maxlength="160" aria-label="Title">`
      : `<h2 class="bd-title-static">${esc(item.title)}</h2>`
    }
    ${reviewing ? renderReviewPanel(item) : ''}
    ${scratchStripHtml}
    ${!reviewing || fullSpecOpen ? `${propsHtml}${studioBlock}${specSection}` : questionHtml(item)}
    ${commentsHtml}
  `;
}

function renderScratchStrip(item) {
  const thumbs = item.scratch_visual_thumbs || [];
  const audioTotal = item.scratch_audio_total || 0;
  const audioRev = item.scratch_audio_review || 0;
  if (!thumbs.length && !audioTotal) return '';
  return `
    <section class="bd-sc-strip" aria-label="Linked Scratchpad previews">
      <div class="bd-sc-strip__head">
        <span>${ico('spark')}Scratchpad previews</span>
        <div class="bd-sc-strip__acts">
          ${audioTotal ? `<button class="bd-btn bd-btn--sm${audioRev ? ' bd-btn--warn bd-btn--on' : ''}" type="button" data-bd-open-scratch="${esc(item.id)}" data-bd-open-scratch-sec="audio">${ico('wave')}<span>Audio rounds (${audioTotal})</span></button>` : ''}
          <button class="bd-btn bd-btn--sm" type="button" data-bd-open-scratch="${esc(item.id)}">Open all (${item.scratch_total || thumbs.length})</button>
        </div>
      </div>
      ${thumbs.length ? `<div class="bd-sc-strip__thumbs">
        ${thumbs.map(t => `
          <button class="bd-sc-strip__thumb" type="button" data-bd-open-scratch-round="${esc(t.round_id)}" title="${esc(t.label)}">
            <img src="${esc(t.url)}" alt="${esc(t.label)}" loading="lazy">
            <span>${esc(t.label)}</span>
          </button>
        `).join('')}
      </div>` : ''}
    </section>
  `;
}

const questionHtml = item => (item.studio?.questions
  ? `<div class="bd-callout"><strong>Question for Mike</strong>${esc(item.studio.questions)}</div>` : '');

function renderDrawer() {
  const bg = $('#bd-drawer-bg', root);
  if (!selectedId) {
    bg.hidden = true;
    bg.innerHTML = '';
    return;
  }
  const item = findItem(selectedId);
  if (!item) {
    bg.hidden = true;
    bg.innerHTML = '';
    return;
  }
  const editable = item.source === 'board';
  const reviewActionBtn = (isLandedStudio(item) && item.stage === 'done')
    ? stageBtn(item, 'in_progress', 'Back to in progress') + stageBtn(item, 'review', 'Back to review')
    : isSentBack(item) ? stageBtn(item, 'review', 'Back to review') : '';
  const top = $('.bd-drawer', bg)?.dataset.for === item.id ? $('.bd-drawer__body', bg).scrollTop : 0;
  const headerId = item.linked_task_id || item.id;
  bg.hidden = false;
  bg.innerHTML = `
    <aside class="bd-drawer${item.stage === 'review' ? ' bd-drawer--review' : ''}" data-for="${esc(item.id)}" role="dialog" aria-label="${esc(item.title)}">
      <header class="bd-drawer__head">
        <div class="bd-drawer__head-l">
          <button class="bd-btn bd-btn--sm" type="button" data-bd-close>${ico('back')}<span>Close</span></button>
          <span class="bd-card__id">${esc(headerId)}</span>
          <button class="bd-copy-btn" type="button" data-bd-copy="${esc(headerId)}" title="Copy task ID" aria-label="Copy task ID">${ico('copy')}</button>
        </div>
        <div class="bd-drawer__head-r">
          <button class="bd-btn bd-btn--sm${item.scratch_review ? ' bd-btn--warn bd-btn--on' : ''}" type="button" data-bd-open-scratch="${esc(item.id)}" title="Compare options or request variations in Scratchpad">
            ${ico('spark')}<span>${item.scratch_total ? `Scratchpad (${item.scratch_total})` : 'Ask for options'}</span>
          </button>
          ${reviewActionBtn}
          ${editable && item.stage !== 'review' ? `<button class="bd-btn bd-btn--sm bd-btn--warn${item.needs_mike ? ' bd-btn--on' : ''}" type="button" data-bd-toggle-mike>Needs Mike</button>` : ''}
          ${editable ? `<button class="bd-btn bd-btn--sm bd-btn--bad${deleteArmedId === item.id ? ' is-armed' : ''}" type="button" data-bd-delete>${deleteArmedId === item.id ? 'Confirm delete' : 'Delete'}</button>` : ''}
        </div>
      </header>
      <div class="bd-drawer__body">
        ${renderDetailInner(item)}
      </div>
    </aside>
  `;
  $('.bd-drawer__body', bg).scrollTop = top;
}

function renderReviewModal() {
  const bg = $('#bd-modal-bg', root);
  if (!reviewModal) {
    bg.hidden = true;
    bg.innerHTML = '';
    return;
  }
  bg.hidden = false;
  bg.innerHTML = `
    <div class="bd-modal" role="dialog" aria-label="Review ${esc(reviewModal.name)}">
      <header class="bd-modal__head">
        <span class="bd-card__id">${esc(reviewModal.name)}</span>
        <button class="bd-btn bd-btn--sm" type="button" data-bd-modal-close>${ico('x')}<span>Close</span></button>
      </header>
      <div class="bd-modal__body">
        ${reviewModal.loading ? '<p class="bd-col__empty">Loading review…</p>'
          : reviewModal.error ? `<div class="bd-callout"><strong>Error</strong>${esc(reviewModal.error)}</div>`
          : `<div class="bd-md">${renderMarkdown(reviewModal.body)}</div>`}
      </div>
    </div>
  `;
}

// ---- Actions ----

function selectItem(id, { defaultTab = null } = {}) {
  flushPendingSave();
  selectedId = id;
  fullSpecOpen = false;
  promoteOpen = false;
  deleteArmedId = null;
  const kept = unsaved.get(id);
  unsaved.delete(id);
  dirtyBody = kept?.body ?? null;
  dirtyTitle = kept?.title ?? null;
  const item = findItem(id);
  if (defaultTab) specTab = defaultTab;
  else if (dirtyBody !== null) specTab = 'edit';
  else if (item && item.source === 'board' && !item.trimmed && !item.body.trim()) specTab = 'edit';
  else specTab = 'preview';
  render();
  if (item?.trimmed) fillSelected().then(() => { if (selectedId === id) render(); });
}

function closeDrawer() {
  flushPendingSave();
  selectedId = null;
  promoteOpen = false;
  deleteArmedId = null;
  dirtyBody = null;
  dirtyTitle = null;
  render();
}

function scheduleSave(itemId) {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => flushPendingSave(itemId), 600);
}

// Redrawing the drawer replaces its boxes, which would take the cursor out of the one being typed in.
const typingInDrawer = () => Boolean(document.activeElement?.closest?.('#bd-drawer-bg')
  && document.activeElement.matches('input, textarea, select'));

/** Save what was typed. It stays "dirty" until the save has worked, so a lost connection never loses it. False if it failed. */
async function flushPendingSave(targetId = selectedId) {
  clearTimeout(saveTimer);
  if (!targetId || (dirtyBody === null && dirtyTitle === null)) return true;
  const body = dirtyBody, title = dirtyTitle, patch = {};
  if (body !== null) patch.body = body;
  if (title?.trim()) patch.title = title.trim();
  else dirtyTitle = null;                       // a title can't be empty: the old one stays
  if (!Object.keys(patch).length) return true;
  let ok = true;
  saving = true;
  try {
    const res = await api.patch(`${API}/items/${encodeURIComponent(targetId)}`, patch);
    mergeUpdatedItem(res.item);
    if (selectedId === targetId) {              // anything typed meanwhile has its own save coming
      if (dirtyBody === body) dirtyBody = null;
      if (dirtyTitle === title) dirtyTitle = null;
    }
  } catch (err) {
    ok = false;
    if (selectedId !== targetId) unsaved.set(targetId, { body, title });
    else {                                      // still open, or opened again meanwhile
      dirtyBody ??= body;
      dirtyTitle ??= title;
      if (dirtyBody !== null) specTab = 'edit';
    }
    toast(`Not saved, but your text is kept. ${err.message || ''}`.trim());
  } finally {
    saving = false;
    if (typingInDrawer()) { renderBar(); renderMain(); } else render();
  }
  return ok;
}

function mergeUpdatedItem(updated) {
  if (!boardData || !updated) return;
  const idx = boardData.items.findIndex(i => i.id === updated.id);
  if (idx >= 0) boardData.items[idx] = updated;
  else boardData.items.unshift(updated);
}

async function createQuickCard(title, stage = 'idea') {
  const clean = (title || '').trim();
  if (!clean) return;
  try {
    const res = await api.post(`${API}/items`, {
      project_slug: 'overland',
      title: clean,
      stage,
    });
    await loadBoard({ quiet: true });
    selectItem(res.item.id, { defaultTab: 'edit' });
  } catch (err) {
    toast(err.message || 'Could not create card');
  }
}

async function moveCard(itemId, stage) {
  const item = findItem(itemId);
  if (!canDropInStage(item, stage)) return false;
  try {
    const res = await api.patch(`${API}/items/${encodeURIComponent(itemId)}`, { stage });
    mergeUpdatedItem(res.item);
    await loadBoard({ quiet: true });
    return true;
  } catch (err) {
    toast(err.message || 'Could not move card');
    return false;
  }
}

/** The Review panel's buttons: post the note if there is one, then sign the card off or send it back. */
let answering = false;
async function answerReview(stage) {
  const id = selectedId, note = (drafts.get(id) || '').trim();
  if (answering) return;
  if (!note && stage !== 'done') {
    toast('Write your note first');
    $('[data-bd-draft]', root)?.focus();
    return;
  }
  answering = true;
  try {
    if (note) {
      await api.post(`${API}/items/${encodeURIComponent(id)}/comments`, { body: note, author: 'mike' });
      drafts.delete(id);
    }
    if (stage && await moveCard(id, stage)) { if (selectedId === id) closeDrawer(); }
    else await loadBoard({ quiet: true });
  } catch (err) { toast(err.message || 'Could not post the note'); } finally { answering = false; }
}

async function openReview(filename) {
  reviewModal = { name: filename, body: '', loading: true, error: null };
  renderReviewModal();
  try {
    const data = await api.get(`${API}/reviews/${encodeURIComponent(filename)}`);
    reviewModal = { name: data.name, body: data.body, loading: false, error: null };
  } catch (err) {
    reviewModal = { name: filename, body: '', loading: false, error: err.message || 'Could not read review' };
  }
  renderReviewModal();
}

async function copyTaskId(text, btn) {
  const str = String(text ?? '');
  let ok = false;
  if (navigator.clipboard && window.isSecureContext) {
    try { await navigator.clipboard.writeText(str); ok = true; } catch { /* fallback below */ }
  }
  if (!ok) {
    const ta = document.createElement('textarea');
    ta.value = str;
    ta.setAttribute('readonly', '');
    ta.style.cssText = 'position:fixed;top:-9999px;left:-9999px;opacity:0';
    document.body.append(ta);
    ta.focus();
    ta.select();
    ta.setSelectionRange(0, str.length);
    try { ok = document.execCommand('copy'); } catch { ok = false; }
    ta.remove();
  }
  if (ok) {
    toast(`Copied ${str}`);
    if (btn) {
      btn.classList.add('is-copied');
      btn.innerHTML = ico('check');
      setTimeout(() => {
        btn.classList.remove('is-copied');
        btn.innerHTML = ico('copy');
      }, 1500);
    }
  } else {
    toast('Could not copy automatically');
  }
}

// ---- Event delegation ----

function bindEvents() {
  root.addEventListener('click', async e => {
    const copyBtn = e.target.closest('[data-bd-copy]');
    if (copyBtn) {
      copyTaskId(copyBtn.dataset.bdCopy, copyBtn);
      return;
    }

    const viewBtn = e.target.closest('[data-bd-view]');
    if (viewBtn) {
      viewMode = viewBtn.dataset.bdView;
      if (viewMode === 'scratch') scratch.load();
      if (viewMode === 'agents') agents.load(); else agents.onHidden();
      render();
      return;
    }

    const scRoundBtn = e.target.closest('[data-bd-open-scratch-round]');
    if (scRoundBtn) {
      const targetRoundId = scRoundBtn.dataset.bdOpenScratchRound;
      closeDrawer();
      viewMode = 'scratch';
      scratch.load({ quiet: false, select: targetRoundId }).then(() => scratch.openRound(targetRoundId));
      render();
      return;
    }

    const scCardBtn = e.target.closest('[data-bd-open-scratch]');
    if (scCardBtn) {
      const targetItemId = scCardBtn.dataset.bdOpenScratch;
      const targetSec = scCardBtn.dataset.bdOpenScratchSec || null;
      closeDrawer();
      viewMode = 'scratch';
      scratch.load({ quiet: false }).then(() => scratch.openForCard(targetItemId, { section: targetSec }));
      render();
      return;
    }

    const areaBtn = e.target.closest('[data-bd-area]'), agentBtn = e.target.closest('[data-bd-agent]');
    if (areaBtn || agentBtn) {
      const set = areaBtn ? areaFilter : agentFilter, val = areaBtn ? areaBtn.dataset.bdArea : agentBtn.dataset.bdAgent;
      if (!set.delete(val)) set.add(val);
      render();
      return;
    }
    if (e.target.closest('[data-bd-clear]')) {
      query = ''; needsMikeOnly = false; areaFilter.clear(); agentFilter.clear();
      $('#bd-search', root).value = '';
      render();
      return;
    }
    const groupBtn = e.target.closest('[data-bd-group]');
    if (groupBtn) { doneGroup = groupBtn.dataset.bdGroup; render(); return; }
    if (e.target.closest('[data-bd-unticked]')) { doneUnticked = !doneUnticked; render(); return; }

    const answer = e.target.closest('[data-bd-answer]');
    if (answer) { await answerReview(answer.dataset.bdAnswer); return; }
    if (e.target.closest('[data-bd-fullspec]')) { fullSpecOpen = !fullSpecOpen; renderDrawer(); return; }

    const mStage = e.target.closest('[data-bd-mstage]');
    if (mStage) {
      mobileStage = mStage.dataset.bdMstage;
      savePref(STORAGE_MOBILE_STAGE, mobileStage);
      render();
      return;
    }

    if (e.target.closest('[data-bd-needs-mike]')) {
      needsMikeOnly = !needsMikeOnly;
      render();
      return;
    }

    if (e.target.closest('[data-bd-refresh]')) {
      loadBoard();
      if (viewMode === 'scratch') scratch.load();
      return;
    }

    if (e.target.closest('[data-bd-locks]')) {
      locksOpen = !locksOpen;
      renderBar();
      return;
    }

    if (e.target.closest('[data-bd-new]')) {
      await createQuickCard('Untitled idea');
      const titleInput = $('[data-bd-title]', root);
      if (titleInput) { titleInput.focus(); titleInput.select(); }
      return;
    }

    if (e.target.closest('[data-bd-close]') || e.target.id === 'bd-drawer-bg') {
      closeDrawer();
      return;
    }

    if (e.target.closest('[data-bd-modal-close]') || e.target.id === 'bd-modal-bg') {
      reviewModal = null;
      renderReviewModal();
      return;
    }

    const revBtn = e.target.closest('[data-bd-review]');
    if (revBtn) {
      openReview(revBtn.dataset.bdReview);
      return;
    }

    const specBtn = e.target.closest('[data-bd-spectab]');
    if (specBtn) {
      await flushPendingSave();
      specTab = specBtn.dataset.bdSpectab;
      render();
      return;
    }

    if (e.target.closest('[data-bd-template]')) {
      const item = findItem(selectedId);
      if (!item || item.source !== 'board') return;
      const base = (dirtyBody !== null ? dirtyBody : item.body).trim();
      dirtyBody = base ? `${base}\n\n${SPEC_TEMPLATE}` : SPEC_TEMPLATE;
      specTab = 'edit';
      render();
      scheduleSave(item.id);
      return;
    }

    if (e.target.closest('[data-bd-promote-toggle]')) {
      promoteOpen = !promoteOpen;
      render();
      return;
    }

    const setStageBtn = e.target.closest('[data-bd-set-stage]');
    if (setStageBtn) {
      await moveCard(setStageBtn.dataset.bdItem, setStageBtn.dataset.bdSetStage);
      return;
    }

    if (e.target.closest('[data-bd-toggle-mike]')) {
      const item = findItem(selectedId);
      if (!item || item.source !== 'board') return;
      try {
        await api.patch(`${API}/items/${encodeURIComponent(item.id)}`, { needs_mike: !item.needs_mike });
        await loadBoard({ quiet: true });
      } catch (err) { toast(err.message); }
      return;
    }

    if (e.target.closest('[data-bd-delete]')) {
      const item = findItem(selectedId);
      if (!item || item.source !== 'board') return;
      if (deleteArmedId !== item.id) {
        deleteArmedId = item.id;
        clearTimeout(deleteArmTimer);
        deleteArmTimer = setTimeout(() => { deleteArmedId = null; render(); }, 3500);
        render();
        return;
      }
      clearTimeout(deleteArmTimer);
      deleteArmedId = null;
      try {
        await api.del(`${API}/items/${encodeURIComponent(item.id)}`);
        selectedId = null;
        dirtyBody = null;
        dirtyTitle = null;
        await loadBoard({ quiet: true });
        toast('Card deleted');
      } catch (err) { toast(err.message); }
      return;
    }

    const delComment = e.target.closest('[data-bd-del-comment]');
    if (delComment) {
      try {
        await api.del(`${API}/comments/${encodeURIComponent(delComment.dataset.bdDelComment)}`);
        await loadBoard({ quiet: true });
      } catch (err) { toast(err.message); }
      return;
    }

    const card = e.target.closest('[data-bd-card]');
    if (card) {
      selectItem(card.dataset.bdCard);
      return;
    }
  });

  root.addEventListener('input', e => {
    if (e.target.id === 'bd-search') {
      if (viewMode === 'scratch') return;
      if (viewMode === 'agents') { agents.setQuery(e.target.value); renderMain(); return; }
      if (viewMode === 'completed') doneQuery = e.target.value; else query = e.target.value;
      renderFilters();
      renderStagePills();
      renderMain();
      return;
    }
    if (e.target.matches('[data-bd-draft]')) {
      if (selectedId) drafts.set(selectedId, e.target.value);
      return;
    }
    if (e.target.matches('[data-bd-body]')) {
      dirtyBody = e.target.value;
      scheduleSave(selectedId);
      return;
    }
    if (e.target.matches('[data-bd-title]')) {
      dirtyTitle = e.target.value;
      scheduleSave(selectedId);
      return;
    }
  });

  root.addEventListener('change', async e => {
    if (e.target.matches('[data-bd-check]')) {
      const item = findItem(selectedId);
      if (!item || item.source !== 'board') return;
      const idx = Number(e.target.dataset.bdCheck);
      try {
        const res = await api.post(`${API}/items/${encodeURIComponent(item.id)}/toggle-check`, { line_index: idx });
        mergeUpdatedItem(res.item);
        render();
      } catch (err) {
        toast(err.message || 'Could not toggle item');
        render();
      }
      return;
    }

    const studioFieldEl = e.target.closest('[data-bd-studio-field]');
    if (studioFieldEl) {
      const item = findItem(selectedId);
      if (!item || !item.studio) return;
      const field = studioFieldEl.dataset.bdStudioField;
      const val = studioFieldEl.value;
      try {
        const res = await api.patch(`${API}/items/${encodeURIComponent(item.id)}`, { [field]: val });
        mergeUpdatedItem(res.item);
        await loadBoard({ quiet: true });
      } catch (err) {
        toast(err.message || 'Update failed');
        render();
      }
      return;
    }

    const fieldEl = e.target.closest('[data-bd-field]');
    if (fieldEl) {
      const item = findItem(selectedId);
      if (!item || item.source !== 'board') return;
      const field = fieldEl.dataset.bdField;
      let val = fieldEl.value;
      if (field === 'tags') {
        val = val.split(',').map(s => s.trim().toLowerCase().replace(/^#/, '')).filter(Boolean);
      }
      try {
        await api.patch(`${API}/items/${encodeURIComponent(item.id)}`, { [field]: val });
        await loadBoard({ quiet: true });
      } catch (err) {
        toast(err.message || 'Update failed');
        render();
      }
      return;
    }
  });

  root.addEventListener('submit', async e => {
    const quick = e.target.closest('[data-bd-quick-stage]');
    if (quick) {
      e.preventDefault();
      const input = quick.querySelector('input[name="title"]');
      const title = input?.value || '';
      if (input) input.value = '';
      await createQuickCard(title, quick.dataset.bdQuickStage);
      return;
    }

    const cForm = e.target.closest('[data-bd-comment-form]');
    if (cForm) {
      e.preventDefault();
      const ta = cForm.querySelector('textarea[name="body"]');
      const body = (ta?.value || '').trim();
      if (!body || !selectedId) return;
      try {
        await api.post(`${API}/items/${encodeURIComponent(selectedId)}/comments`, { body, author: 'mike' });
        if (ta) ta.value = '';
        drafts.delete(selectedId);
        await loadBoard({ quiet: true });
      } catch (err) { toast(err.message || 'Could not post note'); }
      return;
    }

    const pForm = e.target.closest('[data-bd-promote-form]');
    if (pForm) {
      e.preventDefault();
      if (!await flushPendingSave()) return;      // never promote an older spec than the one on screen
      const item = findItem(selectedId);
      if (!item) return;
      const fd = new FormData(pForm);
      const task_id = String(fd.get('task_id') || '').trim().toLowerCase();
      const owner = String(fd.get('owner') || 'claude');
      const files = String(fd.get('files') || '').split(/[\s,]+/).map(s => s.trim()).filter(Boolean);
      try {
        await api.post(`${API}/items/${encodeURIComponent(item.id)}/promote`, { task_id, owner, files });
        promoteOpen = false;
        await loadBoard({ quiet: true });
        toast(`Promoted to Overland as ${task_id}`);
      } catch (err) {
        toast(err.message || 'Promotion failed');
      }
      return;
    }
  });

  // Native drag-and-drop between Kanban columns (Citadel cards: any stage; landed studio tasks: In Progress, Review, Done)
  root.addEventListener('dragstart', e => {
    const card = e.target.closest('[data-bd-card][draggable="true"]');
    if (!card) return;
    draggingId = card.dataset.bdCard;
    card.classList.add('is-dragging');
    e.dataTransfer?.setData('text/plain', draggingId);
  });
  root.addEventListener('dragend', () => {
    draggingId = null;
    root.querySelectorAll('.is-dragging, .is-drop-over').forEach(el => el.classList.remove('is-dragging', 'is-drop-over'));
  });
  root.addEventListener('dragover', e => {
    if (!draggingId) return;
    const col = e.target.closest('[data-bd-drop-stage]');
    if (!col || !canDropInStage(findItem(draggingId), col.dataset.bdDropStage)) return;
    e.preventDefault();
    col.classList.add('is-drop-over');
  });
  root.addEventListener('dragleave', e => {
    const col = e.target.closest('[data-bd-drop-stage]');
    if (col && !col.contains(e.relatedTarget)) col.classList.remove('is-drop-over');
  });
  root.addEventListener('drop', async e => {
    const col = e.target.closest('[data-bd-drop-stage]');
    if (!col || !draggingId) return;
    e.preventDefault();
    col.classList.remove('is-drop-over');
    const id = draggingId;
    draggingId = null;
    await moveCard(id, col.dataset.bdDropStage);
  });

  document.addEventListener('keydown', e => {
    if (!active) return;
    if (e.key === 'Escape') {
      if (scratch.closeLightbox()) return;
      if (agents.closeLightbox()) return;
      if (reviewModal) { reviewModal = null; renderReviewModal(); }
      else if (selectedId) closeDrawer();
    } else if (scratch.hasLightbox() && (e.key === 'ArrowLeft' || e.key === 'ArrowRight')) {
      e.preventDefault();
      scratch.stepLightbox(e.key === 'ArrowRight' ? 1 : -1);
    } else if (viewMode === 'scratch' && scratch.handleKeydown(e)) {
      return;
    } else if (viewMode === 'agents' && agents.handleKeydown(e)) {
      return;
    } else if ((e.key === 'Enter' || e.key === ' ') && e.target.matches?.('[data-bd-card]')) {
      e.preventDefault();
      selectItem(e.target.dataset.bdCard);
    }
  });
}
