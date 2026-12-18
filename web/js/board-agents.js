// Unreal page, Agents tab: watch what the Overland agents are doing (narration, thinking summaries, tool steps,
// task lists, renders), steer them with a note on their card, and keep the record afterwards (app/board_agents.py).
//
// Everything uses .bd-ag* / [data-bd-ag-*]. board.js owns the tab bar, the Find box and the keyboard.
import * as api from './api.js';
import { esc, ico, ago, toast } from './util.js';

const API = '/api/owner/board/agents';
const STATE_LABEL = { working: 'Working', recent: 'Idle', ended: 'Ended' };
const AGENT_LABEL = { claude: 'Claude', gemini: 'Gemini', codex: 'Codex' };
const agentName = a => AGENT_LABEL[a] || a;
// Claude gold, Gemini blue (Mike, 2026-12-18): .bd-agent--<id> in board.css.
const agentTag = a => `<b class="bd-agent bd-agent--${esc(a)}">${esc(agentName(a))}</b>`;
const TOOL_ICONS = {
  Bash: 'term', Read: 'file', Write: 'save', Edit: 'edit', Grep: 'filter', Glob: 'filter',
  Agent: 'users', Task: 'users', Workflow: 'users', Skill: 'spark', WebSearch: 'globe', WebFetch: 'globe',
  run_command: 'term', read_file: 'file', write_file: 'save', edit_file: 'edit', search_web: 'globe',
  invoke_subagent: 'users', run_workflow: 'users', swarm: 'users', send_message: 'send',
  ask_question: 'note', webview_browser: 'globe', schedule: 'alarm', manage_task: 'list',
};

let host = null;
let sessions = null, loadError = null, loading = false, behind = false;
let selectedId = null, sub = 'timeline';           // 'timeline' | 'renders' | 'subagents'
let detail = null;                                  // { session, children, events, has_more }
let detailFor = null;
const agentFilter = new Set();                      // empty = every agent
let query = '', workingOnly = false, withRenders = false, showSub = false;
const openSteps = new Set();
let lightbox = null;                                // { ids: [...], index }
let note = '';
let follow = true;                                  // keep the timeline scrolled to the newest step
let pollTimer = 0, fetching = false;

export function init(callbacks) { host = callbacks; }

export function getCounts() {
  return { working: (sessions || []).filter(s => s.state === 'working' && s.kind === 'session').length };
}

export function isTyping() {
  const el = document.activeElement;
  return Boolean(el?.closest?.('.bd-ag') && el.matches('textarea, input'));
}

export async function load({ quiet = false } = {}) {
  if (fetching) return;
  fetching = true;
  if (!quiet && !sessions) { loading = true; host?.onChange?.(); }
  try {
    const res = await api.get(`${API}/sessions?days=60`);
    sessions = res.sessions || [];
    behind = Boolean(res.behind);
    loadError = null;
    if (!selectedId || !sessions.some(s => s.id === selectedId)) {
      selectedId = (sessions.find(s => s.kind === 'session' && s.state === 'working') || sessions.find(s => s.kind === 'session'))?.id || null;
    }
    await loadDetail();
  } catch (err) {
    loadError = err.message || 'Could not load the agents.';
  } finally {
    loading = false;
    fetching = false;
    host?.onChange?.();
    schedulePoll();
  }
}

// The live hub pushes an `agents` event when a transcript grows; this poll is the fallback (and runs a scratch copy).
function schedulePoll() {
  clearTimeout(pollTimer);
  if (!host?.isActive?.()) return;
  const live = sessions?.some(s => s.state === 'working');
  pollTimer = setTimeout(() => { if (host?.isActive?.() && !document.hidden) load({ quiet: true }); else schedulePoll(); }, live || behind ? 6000 : 30000);
}

async function loadDetail({ older = false } = {}) {
  if (!selectedId) { detail = null; detailFor = null; return; }
  const enc = encodeURIComponent(selectedId);
  if (detailFor !== selectedId || !detail) {
    detail = await api.get(`${API}/sessions/${enc}/events?limit=400`);
    detailFor = selectedId;
    return;
  }
  if (older) {
    const first = detail.events[0]?.id || 0;
    const res = await api.get(`${API}/sessions/${enc}/events?before=${first}&limit=400`);
    detail = { ...res, events: [...res.events, ...detail.events] };
    return;
  }
  const last = detail.events.at(-1)?.id || 0;
  const res = await api.get(`${API}/sessions/${enc}/events?after=${last}&limit=1000`);
  detail.session = res.session;
  detail.children = res.children;
  if (res.events.length) {
    detail.fresh = res.events;
    detail.events = [...detail.events, ...res.events];
  }
}

// ---- filters (board.js gives the chips row and the Find box) ----

const visible = () => (sessions || []).filter(s =>
  (showSub || s.kind === 'session')
  && (!agentFilter.size || agentFilter.has(s.agent))
  && (!workingOnly || s.state === 'working')
  && (!withRenders || s.n_images)
  && (!query || `${s.agent} ${s.title} ${s.task_id} ${s.branch} ${s.checkout} ${s.card_ids.join(' ')} ${s.last_text}`.toLowerCase().includes(query.toLowerCase())));

export function setQuery(q) { query = q; }
export function getQuery() { return query; }

export function renderFilterBar(chipsEl) {
  const all = sessions || [];
  const chip = (attr, label, count, on, cls = '') =>
    `<button class="bd-btn bd-btn--sm bd-chip${cls}${on ? ' bd-btn--on' : ''}" type="button" ${attr} aria-pressed="${on}">${esc(label)} <span class="bd-cnt">${count}</span></button>`;
  const shown = all.filter(s => showSub || s.kind === 'session');
  chipsEl.innerHTML = `
    <span class="bd-chips__set">${Object.keys(AGENT_LABEL).map(id =>
      chip(`data-bd-ag-agent="${id}"`, agentName(id), shown.filter(s => s.agent === id).length, agentFilter.has(id), ` bd-ag-chip--${id}`)).join('')}</span>
    <span class="bd-chips__set">${chip('data-bd-ag-filter="working"', 'Working now', all.filter(s => s.state === 'working' && (showSub || s.kind === 'session')).length, workingOnly)}${chip('data-bd-ag-filter="renders"', 'With renders', all.filter(s => s.n_images && (showSub || s.kind === 'session')).length, withRenders)}${chip('data-bd-ag-filter="sub"', 'Subagents', all.filter(s => s.kind === 'subagent').length, showSub)}</span>
    ${behind ? '<span class="bd-stat">Reading older sessions…</span>' : ''}`;
}

// ---- rendering ----

function cardFor(s) {
  const items = host?.getItems?.() || [];
  if (s.task_id) {
    const linked = items.find(i => i.linked_task_id === s.task_id) || items.find(i => i.id === `studio:${s.task_id}`);
    if (linked) return linked;
  }
  for (const id of [...(s.card_ids || [])].reverse()) {
    const it = items.find(i => i.id === id);
    if (it) return it;
  }
  return null;
}

const dot = state => `<span class="bd-dot bd-ag-dot--${state}" title="${STATE_LABEL[state] || state}"></span>`;
const planDone = plan => { const st = (plan || []).filter(t => t.status !== 'intro'); return st.length ? `${st.filter(t => t.status === 'completed').length}/${st.length}` : ''; };
const img = (id, cls = '') => `<img class="${cls}" src="${API}/images/${id}" alt="" loading="lazy" decoding="async">`;

function rowHtml(s) {
  const prog = planDone(s.plan);
  return `
    <button class="bd-ag-row${s.id === selectedId ? ' is-selected' : ''}${s.kind === 'subagent' ? ' bd-ag-row--sub' : ''}" type="button" data-bd-ag-session="${esc(s.id)}">
      <span class="bd-ag-row__top">${dot(s.state)}<strong>${esc(s.title)}</strong></span>
      <span class="bd-ag-row__meta">${agentTag(s.agent)}${s.task_id ? ` · ${esc(s.task_id)}` : ''}${prog ? ` · ${prog}` : ''} · ${esc(ago(s.updated_at))}</span>
      ${s.last_text ? `<span class="bd-ag-row__text">${esc(s.last_text)}</span>` : ''}
      ${s.thumbs?.length ? `<span class="bd-ag-row__thumbs">${s.thumbs.slice(0, 4).map(id => img(id)).join('')}</span>` : ''}
    </button>`;
}

function listHtml() {
  const list = visible();
  if (!list.length) return `<div class="bd-col__empty">${sessions?.length ? 'Nothing matches.' : 'No agent sessions yet.'}</div>`;
  const now = list.filter(s => s.state === 'working'), rest = list.filter(s => s.state !== 'working');
  return `${now.length ? `<h3 class="bd-ag-h">Working now</h3>${now.map(rowHtml).join('')}` : ''}
    ${rest.length ? `<h3 class="bd-ag-h">Earlier</h3>${rest.map(rowHtml).join('')}` : ''}`;
}

function headHtml() {
  const s = detail?.session;
  if (!s) return '';
  const card = cardFor(s);
  return `
    <div class="bd-ag-head__title">${dot(s.state)}<h2>${esc(s.title)}</h2></div>
    <div class="bd-ag-head__meta">
      ${agentTag(s.agent)}
      <span>${esc(STATE_LABEL[s.state] || s.state)}${s.state === 'working' ? '' : `, last active ${esc(ago(s.updated_at))}`}</span>
      ${s.model ? `<span>${esc(s.model)}</span>` : ''}
      ${s.checkout ? `<span>${esc(s.checkout)}/</span>` : ''}
      ${s.branch ? `<span class="bd-mono">${esc(s.branch)}</span>` : ''}
      <span>Started ${esc(new Date(s.started_at * 1000).toLocaleString([], { dateStyle: 'medium', timeStyle: 'short' }))}</span>
      ${card ? `<button class="bd-btn bd-btn--sm" type="button" data-bd-ag-card="${esc(card.id)}">${ico('cards')}<span>${esc(card.title)}</span></button>` : ''}
    </div>`;
}

function planHtml() {
  const plan = detail?.session?.plan || [];
  if (!plan.length) return '';
  const intro = plan.find(t => t.status === 'intro');
  const steps = plan.filter(t => t.status !== 'intro');
  const live = detail.session.state === 'working';   // only a session at work has a step happening now
  return `
    ${intro ? `<p class="bd-ag-plan__intro">${esc(intro.content)}</p>` : ''}
    <ol class="bd-ag-plan__list">${steps.map(t => `<li class="bd-ag-step bd-ag-step--${esc(t.status === 'in_progress' && !live ? 'stopped' : t.status)}">${
      t.status === 'completed' ? ico('check') : t.status === 'in_progress' ? (live ? '<span class="bd-ag-spin"></span>' : '<span class="bd-ag-todo bd-ag-todo--stopped" title="Not finished when the session stopped"></span>') : '<span class="bd-ag-todo"></span>'}<span>${esc(t.content)}</span></li>`).join('')}</ol>`;
}

function subTabsHtml() {
  const s = detail?.session;
  if (!s) return '';
  const kids = detail.children?.length || 0;
  const tab = (id, label) => `<button class="bd-tab" type="button" data-bd-ag-sub="${id}" aria-selected="${sub === id}">${label}</button>`;
  return `<div class="bd-tabs">${tab('timeline', 'Timeline')}${tab('renders', `Renders <span class="bd-cnt">${s.n_images}</span>`)}${kids ? tab('subagents', `Subagents <span class="bd-cnt">${kids}</span>`) : ''}</div>
    <label class="bd-ag-follow"><input type="checkbox" data-bd-ag-follow ${follow ? 'checked' : ''}> Follow live</label>`;
}

function eventHtml(e) {
  switch (e.kind) {
    case 'prompt':
      return `<div class="bd-ag-ev bd-ag-prompt" data-ev="${e.id}"><span class="bd-ag-who">Mike · ${esc(time(e.ts))}</span><div>${esc(e.body)}</div></div>`;
    case 'say':
      return `<div class="bd-ag-ev bd-ag-say bd-md" data-ev="${e.id}">${host?.renderMarkdown ? host.renderMarkdown(e.body) : esc(e.body)}</div>`;
    case 'think':
      return `<div class="bd-ag-ev bd-ag-think" data-ev="${e.id}"><span class="bd-ag-who">Thinking</span>${esc(e.body)}</div>`;
    case 'wrap':
      return `<div class="bd-ag-ev bd-ag-wrap" data-ev="${e.id}"><span class="bd-ag-who">Wrap-up · ${esc(time(e.ts))}</span>${esc(e.body)}</div>`;
    case 'plan':
      return `<div class="bd-ag-ev bd-ag-note" data-ev="${e.id}">${ico('list')}<span>Task list: ${esc(e.title)}</span></div>`;
    case 'note':
      return `<div class="bd-ag-ev bd-ag-note" data-ev="${e.id}">${ico('history')}<span>${esc(e.title)}</span></div>`;
    case 'image':
      return `<button class="bd-ag-ev bd-ag-shot" type="button" data-ev="${e.id}" data-bd-ag-img="${e.id}" title="${esc(e.title)}">${img(e.id)}<span>${esc(e.title)}</span></button>`;
    default: {
      const child = e.kind === 'agent' ? (detail.children || []).find(c => c.title === e.title) : null;
      const open = openSteps.has(e.id);
      return `<details class="bd-ag-ev bd-ag-tool${e.is_error ? ' is-error' : ''}${e.kind === 'agent' ? ' bd-ag-tool--agent' : ''}" data-ev="${e.id}" data-bd-ag-step="${e.id}"${open ? ' open' : ''}>
        <summary>${ico(TOOL_ICONS[e.tool] || 'tool')}<span class="bd-ag-tool__name">${esc(e.label || e.tool)}</span><span class="bd-ag-tool__title">${esc(e.title)}</span><span class="bd-ag-tool__t">${esc(time(e.ts))}</span></summary>
        ${e.body ? `<pre class="bd-ag-pre">${esc(e.body)}</pre>` : ''}
        ${e.result ? `<pre class="bd-ag-pre bd-ag-pre--out">${esc(e.result)}</pre>` : ''}
        ${child ? `<button class="bd-btn bd-btn--sm" type="button" data-bd-ag-session="${esc(child.id)}">${ico('users')}<span>Open this subagent</span></button>` : ''}
      </details>`;
    }
  }
}
const time = ts => ts ? new Date(ts * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '';

function bodyHtml() {
  if (!detail) return '';
  if (sub === 'renders') {
    const shots = detail.events.filter(e => e.image);
    return shots.length ? `<div class="bd-ag-gallery">${shots.slice().reverse().map(e =>
      `<button class="bd-ag-shot" type="button" data-bd-ag-img="${e.id}" title="${esc(e.title)}">${img(e.id)}<span>${esc(e.title)} · ${esc(time(e.ts))}</span></button>`).join('')}</div>`
      : '<div class="bd-col__empty">No renders or screenshots in this session yet.</div>';
  }
  if (sub === 'subagents') {
    return `<div class="bd-ag-kids">${(detail.children || []).map(rowHtml).join('')}</div>`;
  }
  return `${detail.has_more ? '<button class="bd-link bd-ag-older" type="button" data-bd-ag-older>Show earlier steps</button>' : ''}
    <div class="bd-ag-timeline" id="bd-ag-timeline">${detail.events.map(eventHtml).join('')}</div>`;
}

function composerHtml() {
  const s = detail?.session;
  if (!s) return '';
  const card = cardFor(s);
  if (!card) return `<p class="bd-stat bd-ag-compose__none">This session has no card to leave a note on.</p>`;
  return `<form class="bd-ag-compose" data-bd-ag-note="${esc(card.id)}">
      <textarea class="bd-textarea" rows="2" placeholder="Note for ${esc(agentName(s.agent))} on “${esc(card.title)}”" data-bd-ag-draft>${esc(note)}</textarea>
      <button class="bd-btn bd-btn--primary" type="submit">${ico('send')}<span>Post to card</span></button>
    </form>`;
}

function mainHtml() {
  if (loading && !sessions) return '<div class="bd-col__empty">Reading agent sessions…</div>';
  if (loadError) return `<div class="bd-callout"><strong>Could not load the agents</strong>${esc(loadError)}</div>`;
  return `<div class="bd-ag">
      <aside class="bd-ag-list" id="bd-ag-list">${listHtml()}</aside>
      <section class="bd-ag-detail">
        <header class="bd-ag-head" id="bd-ag-head">${headHtml()}</header>
        <div class="bd-ag-plan" id="bd-ag-plan">${planHtml()}</div>
        <div class="bd-ag-subtabs" id="bd-ag-subtabs">${subTabsHtml()}</div>
        <div class="bd-ag-body" id="bd-ag-body" data-for="${esc(detailFor || '')}" data-sub="${sub}">${detail ? bodyHtml() : '<div class="bd-col__empty">Pick a session.</div>'}</div>
        <div id="bd-ag-compose">${composerHtml()}</div>
      </section>
      ${lightboxHtml()}
    </div>`;
}

/** Draw into board.js's main area. When the tab is already drawn, only changed parts are redrawn and new steps are
 *  appended, so scrolling, open steps and a note being typed survive live updates. */
export function renderInto(el) {
  const ag = el.querySelector(':scope > .bd-ag');
  if (!ag || !sessions || loadError) { el.innerHTML = mainHtml(); scrollEnd(true); return; }
  const list = ag.querySelector('#bd-ag-list'), top = list.scrollTop;
  list.innerHTML = listHtml();
  list.scrollTop = top;
  ag.querySelector('#bd-ag-head').innerHTML = headHtml();
  ag.querySelector('#bd-ag-plan').innerHTML = planHtml();
  if (!ag.querySelector('#bd-ag-subtabs').contains(document.activeElement)) ag.querySelector('#bd-ag-subtabs').innerHTML = subTabsHtml();
  const body = ag.querySelector('#bd-ag-body');
  const tl = body.querySelector('#bd-ag-timeline');
  if (body.dataset.for === (detailFor || '') && body.dataset.sub === sub && sub === 'timeline' && tl) {
    const atEnd = body.scrollHeight - body.scrollTop - body.clientHeight < 120;
    if (detail?.fresh?.length) tl.insertAdjacentHTML('beforeend', detail.fresh.map(eventHtml).join(''));
    if (detail) detail.fresh = null;
    if (follow && atEnd) scrollEnd();
  } else {
    const changed = body.dataset.for !== (detailFor || '') || body.dataset.sub !== sub;
    body.dataset.for = detailFor || '';
    body.dataset.sub = sub;
    body.innerHTML = detail ? bodyHtml() : '<div class="bd-col__empty">Pick a session.</div>';
    if (detail) detail.fresh = null;
    if (changed && sub === 'timeline') scrollEnd(true);
  }
  const compose = ag.querySelector('#bd-ag-compose');
  if (!compose.contains(document.activeElement)) compose.innerHTML = composerHtml();
  const lb = ag.querySelector('.bd-ag-lb');
  if (lb) lb.outerHTML = lightboxHtml(); else ag.insertAdjacentHTML('beforeend', lightboxHtml());
}

function scrollEnd(force = false) {
  requestAnimationFrame(() => {
    const body = document.getElementById('bd-ag-body');
    if (body && (force || follow)) body.scrollTop = body.scrollHeight;
  });
}

// ---- lightbox ----

function lightboxIds() {
  return (detail?.events || []).filter(e => e.image).map(e => e.id);
}

function lightboxHtml() {
  if (!lightbox) return '<div class="bd-ag-lb" hidden></div>';
  const id = lightbox.ids[lightbox.index];
  const ev = detail?.events.find(e => e.id === id);
  return `<div class="bd-ag-lb" role="dialog" aria-label="Render" data-bd-ag-lb>
      <img src="${API}/images/${id}" alt="">
      <div class="bd-ag-lb__bar">
        <button class="bd-btn bd-btn--sm" type="button" data-bd-ag-lbstep="-1" aria-label="Previous">${ico('prev')}</button>
        <span>${lightbox.index + 1} / ${lightbox.ids.length}${ev ? ` · ${esc(ev.title)} · ${esc(time(ev.ts))}` : ''}</span>
        <button class="bd-btn bd-btn--sm" type="button" data-bd-ag-lbstep="1" aria-label="Next">${ico('next')}</button>
        <a class="bd-btn bd-btn--sm" href="${API}/images/${id}" target="_blank" rel="noopener">${ico('ext')}<span>Full size</span></a>
        <button class="bd-btn bd-btn--sm" type="button" data-bd-ag-lbclose aria-label="Close">${ico('x')}</button>
      </div>
    </div>`;
}

function redrawLightbox() {
  const lb = document.querySelector('.bd-ag-lb');
  if (lb) lb.outerHTML = lightboxHtml();
}

export function hasLightbox() { return Boolean(lightbox); }
export function closeLightbox() {
  if (!lightbox) return false;
  lightbox = null;
  redrawLightbox();
  return true;
}
export function stepLightbox(delta) {
  if (!lightbox) return;
  lightbox.index = (lightbox.index + delta + lightbox.ids.length) % lightbox.ids.length;
  redrawLightbox();
}

// ---- events (bound once by board.js) ----

async function select(id) {
  if (id === selectedId) return;
  selectedId = id;
  sub = 'timeline';
  note = '';
  openSteps.clear();
  detail = null;
  host?.onChange?.();
  try { await loadDetail(); } catch (err) { toast(err.message || 'Could not open that session'); }
  host?.onChange?.();
}

export function bindEvents(root) {
  root.addEventListener('click', async e => {
    if (!host?.isActive?.()) return;
    const t = e.target;
    const ses = t.closest('[data-bd-ag-session]');
    if (ses) { select(ses.dataset.bdAgSession); return; }
    const ag = t.closest('[data-bd-ag-agent]');
    if (ag) {
      const id = ag.dataset.bdAgAgent;
      if (!agentFilter.delete(id)) agentFilter.add(id);
      host.onChange();
      return;
    }
    const f = t.closest('[data-bd-ag-filter]');
    if (f) {
      const k = f.dataset.bdAgFilter;
      if (k === 'working') workingOnly = !workingOnly; else if (k === 'renders') withRenders = !withRenders; else showSub = !showSub;
      host.onChange();
      return;
    }
    const st = t.closest('[data-bd-ag-sub]');
    if (st) { sub = st.dataset.bdAgSub; host.onChange(); return; }
    const card = t.closest('[data-bd-ag-card]');
    if (card) { host.openCard(card.dataset.bdAgCard); return; }
    const shot = t.closest('[data-bd-ag-img]');
    if (shot) {
      const ids = lightboxIds(), id = Number(shot.dataset.bdAgImg);
      lightbox = { ids, index: Math.max(0, ids.indexOf(id)) };
      redrawLightbox();
      return;
    }
    const step = t.closest('[data-bd-ag-lbstep]');
    if (step) { stepLightbox(Number(step.dataset.bdAgLbstep)); return; }
    if (t.closest('[data-bd-ag-lbclose]') || t.matches('[data-bd-ag-lb]')) { closeLightbox(); return; }
    if (t.closest('[data-bd-ag-older]')) {
      const body = document.getElementById('bd-ag-body'), fromEnd = body ? body.scrollHeight - body.scrollTop : 0;
      try { await loadDetail({ older: true }); } catch (err) { toast(err.message || 'Could not load earlier steps'); return; }
      body.innerHTML = bodyHtml();
      body.scrollTop = body.scrollHeight - fromEnd;
    }
  });

  root.addEventListener('toggle', e => {
    const d = e.target.closest?.('[data-bd-ag-step]');
    if (!d) return;
    const id = Number(d.dataset.bdAgStep);
    if (d.open) openSteps.add(id); else openSteps.delete(id);
  }, true);

  root.addEventListener('change', e => {
    if (e.target.matches('[data-bd-ag-follow]')) { follow = e.target.checked; if (follow) scrollEnd(true); }
  });

  root.addEventListener('input', e => {
    if (e.target.matches('[data-bd-ag-draft]')) note = e.target.value;
  });

  root.addEventListener('submit', async e => {
    const form = e.target.closest('[data-bd-ag-note]');
    if (!form) return;
    e.preventDefault();
    const body = note.trim();
    if (!body) return;
    const btn = form.querySelector('button[type="submit"]');
    btn.disabled = true;
    try {
      await api.post(`/api/owner/board/items/${encodeURIComponent(form.dataset.bdAgNote)}/comments`, { body, author: 'mike' });
      note = '';
      form.querySelector('textarea').value = '';
      toast('Note posted to the card');
    } catch (err) {
      toast(err.message || 'Could not post the note');
    } finally {
      btn.disabled = false;
    }
  });
}

export function handleKeydown(e) {
  if (lightbox && (e.key === 'ArrowLeft' || e.key === 'ArrowRight')) {
    e.preventDefault();
    stepLightbox(e.key === 'ArrowRight' ? 1 : -1);
    return true;
  }
  return false;
}

export function onHidden() { clearTimeout(pollTimer); }
