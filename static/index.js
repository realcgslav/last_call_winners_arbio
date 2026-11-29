const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const post = (u, body) => fetch(u, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: body ? JSON.stringify(body) : undefined });
function toast(msg) { const d = document.createElement('div'); d.className = 'toast'; d.textContent = msg; document.body.appendChild(d); setTimeout(() => d.remove(), 2600); }
let ME = 'Support lead';
try { ME = localStorage.getItem('arbio.me') || ME; } catch (e) {}
$('me-n').textContent = ME;
$('me').onclick = () => { const v = (prompt('Your name (shown on the cases you take)', ME) || '').trim().slice(0, 60); if (v) { ME = v; $('me-n').textContent = v; try { localStorage.setItem('arbio.me', v); } catch (e) {} } };
setInterval(() => { $('clock').textContent = new Date().toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' }); tickSla(); tickCalls(); }, 1000);

const PATHS = {}, BOOK = {};
// The three guests of the scripted scenes come first in every reservation picker (they exist only with Arbio's data pack).
const DEMO_GUESTS = ['rsv-c3c3c18f9dec', 'rsv-3eeb36b503f1', 'rsv-03585cf0370c'];
function bookingOptions(bs, label) {
  const opt = b => `<option value="${esc(b.booking_code)}">${esc(label(b))}</option>`;
  const demo = DEMO_GUESTS.map(c => bs.find(b => b.booking_code === c)).filter(Boolean);
  if (!demo.length) return bs.map(opt).join('');
  return `<optgroup label="Demo scenes">${demo.map(opt).join('')}</optgroup><optgroup label="All reservations">${bs.filter(b => !DEMO_GUESTS.includes(b.booking_code)).map(opt).join('')}</optgroup>`;
}
fetch('/api/playbooks').then(r => r.json()).then(ps => ps.forEach(p => PATHS[p.id] = p.title));
fetch('/api/bookings').then(r => r.json()).then(bs => {
  bs.forEach(b => BOOK[b.booking_code] = b);
  const real = bs.filter(b => b.booking_code !== 'UNVERIFIED-CALLER');
  $('gl-pick').innerHTML = bookingOptions(real, b => `${b.guest_name} · ${b.flat_name}`);
  $('caller').innerHTML = real.map(b => `<option value="${esc(b.booking_code)}">${esc(b.guest_name)} · ${esc(b.flat_name)} · ${esc(b.guest_phone)}</option>`).join('') + '<option value="">Unknown number (Mia must identify the guest)</option>';
  const anna = real.find(b => b.guest_name.startsWith('Anna Zieli')); if (anna) $('caller').value = anna.booking_code;
  const henrik = real.find(b => b.guest_name.startsWith('Henrik')); if (henrik) $('gl-pick').value = henrik.booking_code;
  $('m-pick').replaceChildren(...[...$('gl-pick').children].map(o => o.cloneNode(true))); $('m-pick').value = $('gl-pick').value;
  syncGuestLink(); renderCases(); renderCalls();
});
const guestName = code => (BOOK[code] || {}).guest_name || '';
const first = n => String(n || '').split(' ')[0];

// ---------- live conversations ----------
const CALLS = new Map();   // call_id -> {call_id, booking, mode, start, lines[], emotion, level, doing, tool, topic, ended, handed, ticket_id}
const TOOL_LABEL = { get_flat_details: 'Reading the flat file', check_wider_problem: 'Checking the building', web_search: 'Searching the web',
  check_calendar: 'Checking the calendar', find_alternative_flats: 'Looking for another flat', check_stay_change: 'Pricing a stay change',
  book_stay_change: 'Booking the stay change', check_service: 'Finding a staff slot', book_service: 'Booking the service', cancel_service: 'Cancelling a booking',
  create_or_update_ticket: 'Writing the case', assign_team_task: 'Giving a team a task', run_flat_action: 'Acting on the flat',
  send_access_instructions: 'Sending access instructions', contact: 'Contacting a partner', lookup_booking: 'Identifying the caller',
  recall: 'Remembering earlier talks', get_guest_history: 'Reading the guest history', check_case_patterns: 'Checking similar cases',
  transfer_to_human: 'Handing to a person', resolve_ticket: 'Closing the case', end_conversation: 'Saying goodbye' };
const TOOL_DONE = { book_stay_change: ['booked', 'Stay change booked for {g}, payment link sent'],
  send_access_instructions: ['booked', 'Access instructions sent to {g}'], cancel_service: ['task', 'Booking cancelled for {g}'],
  contact: ['contact', 'Mia contacted a partner for {g}'] };
const ACTION_SAY = { dispatch_maintenance: 'Technician booked', dispatch_housekeeping: 'Cleaning booked' };
const plainWho = w => String(w || '').replace(/\s*\(.*$/, '');
const shortSlot = sl => String(sl || '').replace(/(\w{3}) \d{1,2}\.\d{1,2}\. /, '$1 ');
function actionLine(p) {
  const g = `<b>${esc(first(guestName(p.booking_code)) || 'a guest')}</b>`;
  if (p.ok === false) return null;
  if (ACTION_SAY[p.action]) return p.status === 'booked'
    ? `${ACTION_SAY[p.action]} for ${g} · ${esc(shortSlot(p.slot))}–${esc(p.until)} · ${esc(plainWho(p.who))}`
    : `${ACTION_SAY[p.action].replace('booked', 'requested')} for ${g}; the partner confirms the time`;
  if (p.action === 'reset_smart_lock_pin') return `New door code sent to ${g}`;
  if (p.action === 'remote_unlock_door') return `Door opened remotely for ${g}`;
  if (p.action === 'send_noise_alert') return `Quiet-hours alert sent for ${g}'s building`;
  if (p.action === 'apply_goodwill_credit') return `€${esc(p.credit_eur)} goodwill credit for ${g}`;
  return null;
}
const LEVELS = { ok: ['Calm', 1], tense: ['Tense', 2], heated: ['Heated', 3], angry: ['Angry', 4] };
function emotionOf(answers, prev) {
  const emo = answers.guest_emotion || {}, probs = emo.probabilities || {};
  const fr = +((answers.guest_frustration || {}).score || 0), pa = +(probs.angry || 0);
  const hot = ['angry', 'frustrated', 'distressed'].reduce((s, k) => s + (+(probs[k] || 0)), 0), label = emo.choice || 'calm';
  if ((pa >= 0.6 && fr >= 2.6) || (hot >= 0.55 && ['heated', 'angry'].includes(prev))) return 'angry';
  if (hot >= 0.55 || fr >= 2.0) return 'heated';
  if (fr >= 1.4 || ['frustrated', 'worried', 'distressed'].includes(label)) return 'tense';
  return 'ok';
}
function upsertCall(id, patch) {
  const c = CALLS.get(id) || { call_id: id, lines: [], level: 'ok', start: Date.now(), doing: 'Listening', fresh: true };
  Object.assign(c, patch); CALLS.set(id, c); return c;
}
async function pollCalls() {
  try {
    const r = await fetch('/api/calls'); if (!r.ok) return;
    const list = await r.json(), ids = new Set(list.map(c => c.call_id));
    list.forEach(x => {
      const c = upsertCall(x.call_id, { booking: x.booking, mode: x.mode, ticket_id: x.ticket_id, handed: x.escalated, ended: false });
      if (!c.polled) c.start = Date.now() - x.age_s * 1000; c.polled = true;
      if (x.level) c.level = x.level;
      if (x.path) c.topic = c.topic || PATHS[x.path];
      if (x.lines && x.lines.length && (!c.lines.length || c.lines.length < x.lines.length)) c.lines = x.lines;
    });
    for (const [id, c] of CALLS) if (!ids.has(id) && !c.ended && c.polled) endCall_(id);
    renderCalls();
  } catch (e) {}
}
setInterval(pollCalls, 4000); pollCalls();
function endCall_(id, escalated) {
  const c = CALLS.get(id); if (!c) return;
  c.ended = true; c.doing = escalated || c.handed ? 'Handed to a colleague' : 'Conversation ended';
  setTimeout(() => { CALLS.delete(id); renderCalls(); }, 9000);
}
function topicOf(c) {
  const code = c.booking && c.booking.booking_code;
  const k = [...TK.values()].filter(t => t.booking_code === code && t.status !== 'resolved').sort((a, b) => b.updated_at.localeCompare(a.updated_at))[0];
  return (k && k.title.split(' · ')[0].split(' > ').slice(-1)[0]) || c.topic || 'Listening to the guest';
}
function callAge(c) { const s = Math.max(0, Math.floor((Date.now() - c.start) / 1000)); return `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`; }
function tickCalls() { document.querySelectorAll('.call[data-id] .t').forEach(el => { const c = CALLS.get(el.closest('.call').dataset.id); if (c && !c.ended) el.textContent = callAge(c); }); }
function renderCalls() {
  const list = [...CALLS.values()].filter(c => c.booking || c.lines.length).sort((a, b) => a.start - b.start);
  const live = list.filter(c => !c.ended).length;
  $('s-live').textContent = live; $('live-n').textContent = live ? `${live}` : '';
  if (!list.length) { $('calls').innerHTML = '<div class="empty-calls">No live conversations. When a guest talks to Mia, the call appears here.</div>'; return; }
  $('calls').innerHTML = list.map(c => {
    const b = c.booking || {}, last = c.lines[c.lines.length - 1], [lbl, n] = LEVELS[c.level] || LEVELS.ok;
    return `<article class="call l-${esc(c.level)} ${c.ended ? 'ended' : ''} ${c.handed ? 'handed' : ''}" data-id="${esc(c.call_id)}" style="${c.fresh ? '' : 'animation:none'}">
      <div class="c-top"><span class="c-name">${esc(b.guest_name || 'Unknown caller')}</span><span class="c-flat">${esc(b.flat_name || '')}</span>
        <span class="c-mode">${c.ended ? '' : '<i></i>'}${esc(c.mode === 'text' ? 'Chat' : 'Voice')} <span class="t">${esc(callAge(c))}</span></span></div>
      <div class="c-about"><span class="topic">${esc(topicOf(c))}</span>
        <span class="emo l-${esc(c.level)}" title="Guest emotion (Decision 1)"><span class="bars">${[1, 2, 3, 4].map(i => `<i class="${i <= n ? 'on' : ''}"></i>`).join('')}</span><span class="lbl">${esc(lbl)}</span></span></div>
      <div class="doing ${c.tool ? 'tool' : ''}"><span class="pulse"></span>${esc(c.doing || '')}</div>
      <div class="say ${c.sayFresh ? 'fresh' : ''}">${last ? `<span class="who">${last.role === 'guest' ? esc(first(b.guest_name) || 'Guest') : 'Mia'}</span>${esc(last.text)}` : '<span class="who">…</span>'}</div>
      <div class="c-act"><button class="btn sm" data-follow="${esc(c.call_id)}" type="button">Follow live</button>
        <button class="btn sm dark" data-take="${esc(c.call_id)}" type="button" ${c.ended || c.handed ? 'disabled' : ''}>${c.handed ? 'With a colleague' : 'Take over'}</button></div>
    </article>`;
  }).join('');
  list.forEach(c => { c.fresh = false; c.sayFresh = false; });
  if (FOLLOW) renderFollow();
}
$('calls').addEventListener('click', e => {
  const f = e.target.closest('[data-follow]'), t = e.target.closest('[data-take]');
  if (f) openFollow(f.dataset.follow);
  if (t) takeOver(t.dataset.take, t);
});
async function takeOver(id, btn) {
  if (btn) btn.disabled = true;
  const r = await post(`/api/calls/${encodeURIComponent(id)}/takeover`, { agent: ME });
  const d = await r.json().catch(() => ({}));
  if (r.ok) { const c = CALLS.get(id); if (c) { c.handed = true; c.doing = `Handing over · ${d.ticket_id}`; } toast(`Mia is handing the guest over · ${d.ticket_id}`); renderCalls(); }
  else { toast(d.detail || 'Could not take over'); if (btn) btn.disabled = false; }
}
let FOLLOW = null;
function openFollow(id) { FOLLOW = id; $('follow').hidden = false; $('scrim').hidden = false; renderFollow(); }
function renderFollow() {
  const c = CALLS.get(FOLLOW); if (!c) return;
  const b = c.booking || {};
  $('f-title').textContent = `${b.guest_name || 'Unknown caller'} · ${b.flat_name || ''}`;
  $('f-eb').textContent = `${c.mode === 'text' ? 'Chat' : 'Voice'} · ${c.ended ? 'ended' : 'live'} · ${c.doing || ''}`;
  $('f-tr').innerHTML = c.lines.map(l => `<div class="l ${l.role === 'guest' ? 'guest' : 'agent'}">${esc(l.text)}</div>`).join('') || '<div class="l sys">Waiting for the first words</div>';
  $('f-take').disabled = c.ended || c.handed;
  const tr = $('f-tr').parentElement; tr.scrollTop = tr.scrollHeight;
}
$('f-take').onclick = () => takeOver(FOLLOW, $('f-take'));

// ---------- back-office activity ----------
function feed(kind, text, at) {
  const li = document.createElement('li');
  const tm = at || new Date().toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' });
  setMarkup(li, `<span class="tm">${esc(tm)}</span><span class="tx"><span class="fk fk-${esc(kind)}">${esc(kind)}</span>${text}</span>`);
  $('feed').prepend(li);
  while ($('feed').children.length > 60) $('feed').lastChild.remove();
}
const WORKER_KIND = { reply: 'reply', contact: 'contact', task: 'task', task_done: 'done', case: 'case', handoff: 'handoff', decision: 'triage', error: 'flag' };

// ---------- cases ----------
const TK = new Map(), seenCase = new Set(), prevState = new Map();
let FILTER = 'open', firstSnap = true;
const PR = { P0_critical: 0, P1_urgent: 1, P2_high: 2, P3_normal: 3, P4_low: 4 };
const PSHORT = { P0_critical: 'P0', P1_urgent: 'P1', P2_high: 'P2', P3_normal: 'P3', P4_low: 'P4' };
const STATUS = { open: 'Open', in_progress: 'Mia working', waiting_team: 'With a team', escalated_human: 'Needs a person', resolved: 'Resolved' };
const TEAMS = { guest_communication: 'Guest Communication', property_management: 'Property Management', cleaning_partner: 'Cleaning partner',
  guest_experience: 'Guest Experience', central_ops: 'Central Ops', finops: 'FinOps' };
$('filters').onclick = e => { const b = e.target.closest('[data-f]'); if (!b) return; FILTER = b.dataset.f; for (const x of $('filters').children) x.setAttribute('aria-pressed', String(x === b)); renderCases(); };
function slaLeft(t) { return (new Date(t.created_at).getTime() + (t.sla_minutes || 0) * 60000 - Date.now()) / 60000; }
function slaText(t) {
  if (t.status === 'resolved') return ['', 'Resolved'];
  const m = slaLeft(t), r = Math.round(Math.abs(m));
  const s = r >= 60 ? `${Math.floor(r / 60)} h ${r % 60} min` : `${r} min`;
  return [m < 0 ? 'over' : m < t.sla_minutes * 0.25 ? 'warn' : '', m < 0 ? `SLA over by ${s}` : `SLA ${s} left`];
}
function tickSla() {
  document.querySelectorAll('.case[data-id] .sla').forEach(el => { const t = TK.get(el.closest('.case').dataset.id); if (!t) return; const [c, s] = slaText(t); el.className = 'sla ' + c; el.textContent = s; });
  const open = [...TK.values()].filter(t => t.status !== 'resolved');
  $('s-sla').textContent = open.filter(t => slaLeft(t) < t.sla_minutes * 0.25).length;
  $('s-sla').classList.toggle('hot', open.some(t => slaLeft(t) < 0));
}
function tasksOf(t) {
  const ts = (t.events || []).filter(e => e.event_type === 'task');
  return ts.sort((a, b) => a.id - b.id);
}
function titleHtml(t) {
  const parts = String(t.title || '').split(' · ')[0].split(' > ');
  return (parts.length > 1 ? `<span class="k-cat">${esc(parts[0])}</span>` : '') + esc(parts.slice(-1)[0] || t.title);
}
function renderCases(flashId) {
  const all = [...TK.values()];
  const open = all.filter(t => t.status !== 'resolved');
  $('s-open').textContent = open.length;
  $('s-human').textContent = open.filter(t => t.escalated_to_human || t.status === 'escalated_human').length;
  $('s-human').classList.toggle('hot', open.some(t => t.escalated_to_human));
  $('s-urgent').textContent = open.filter(t => PR[t.priority] <= 1).length;
  let list = FILTER === 'all' ? all : FILTER === 'human' ? open.filter(t => t.escalated_to_human || t.status === 'escalated_human') : open;
  list = list.sort((a, b) => (a.status === 'resolved') - (b.status === 'resolved') || (b.escalated_to_human - a.escalated_to_human) || PR[a.priority] - PR[b.priority] || b.updated_at.localeCompare(a.updated_at));
  $('case-n').textContent = `${list.length}`;
  const openDetails = new Set([...document.querySelectorAll('.case details[open]')].map(d => d.dataset.id));
  const noteOpen = new Set([...document.querySelectorAll('.case .notebox:not([hidden])')].map(d => d.dataset.id));
  if (!list.length) { $('cases').innerHTML = `<div class="empty-board">${FILTER === 'human' ? 'Nobody waiting for a person.' : 'No open cases. New ones slide in here the moment Mia opens them.'}</div>`; return; }
  $('cases').innerHTML = list.map(t => {
    const isNew = !seenCase.has(t.id) && !firstSnap; seenCase.add(t.id);
    const prev = prevState.get(t.id) || {}, popP = prev.priority && prev.priority !== t.priority, popS = prev.status && prev.status !== t.status;
    prevState.set(t.id, { priority: t.priority, status: t.status });
    const [sc, st] = slaText(t), human = t.escalated_to_human || t.status === 'escalated_human';
    const tasks = tasksOf(t);
    return `<article class="case ${human && t.status !== 'resolved' ? 'human' : ''} ${t.status === 'resolved' ? 'resolved' : ''} ${isNew ? 'new' : ''} ${t.id === flashId && !isNew ? 'flash' : ''}" data-id="${esc(t.id)}">
      <div class="k-top"><span class="prio ${esc(t.priority)} ${popP ? 'pop' : ''}">${esc(PSHORT[t.priority] || t.priority)}</span>
        <span class="stt ${esc(t.status)} ${popS ? 'pop' : ''}">${esc(STATUS[t.status] || t.status)}</span><span class="kid">${esc(t.id)}</span>
        <span class="sla ${sc}">${esc(st)}</span></div>
      <div class="k-title">${titleHtml(t)}</div>
      <div class="k-meta"><span><b>${esc(t.guest_name)}</b> · ${esc(t.flat_name)}</span><span>${esc(t.assigned_team || '')}</span><span>${esc(t.assigned_agent || 'Unassigned')}</span>${t.credit_applied_eur ? `<span>Credit €${esc(t.credit_applied_eur)}</span>` : ''}</div>
      ${tasks.length ? `<div class="tasks">${tasks.map(e => { const m = e.metadata || {}; return `<div class="task ${m.done ? 'done' : ''}">
        <button class="box" type="button" data-done="${esc(e.id)}" data-case="${esc(t.id)}" aria-label="Mark done" ${m.done ? 'disabled' : ''}></button>
        <span><span class="team">${esc(TEAMS[m.team] || m.team || '')}</span>${esc(m.task || '')}</span>
        <span class="due ${m.rescheduled_from ? 'moved' : ''}" title="${m.rescheduled_from ? 'moved from ' + esc(m.rescheduled_from) : ''}">${esc(m.due || '')}</span></div>`; }).join('')}</div>` : ''}
      ${t.handoff_summary ? `<div class="handoff"><span class="eb">Handoff from Mia${t.escalation_reason ? ' · ' + esc(t.escalation_reason) : ''}</span><pre>${esc(t.handoff_summary)}</pre></div>` : ''}
      ${t.status !== 'resolved' ? `<div class="k-act">
        <button class="btn sm dark" type="button" data-act="take" data-id="${esc(t.id)}">Take over</button>
        <button class="btn sm" type="button" data-act="assign" data-id="${esc(t.id)}">Reassign</button>
        <button class="btn sm" type="button" data-act="prio" data-id="${esc(t.id)}">Priority</button>
        <button class="btn sm" type="button" data-act="note" data-id="${esc(t.id)}">Note</button>
        <button class="btn sm" type="button" data-act="resolve" data-id="${esc(t.id)}">Resolve</button></div>
      <form class="notebox" data-id="${esc(t.id)}" ${noteOpen.has(t.id) ? '' : 'hidden'}><input type="text" maxlength="1000" placeholder="Internal note (the guest never sees it)"><button class="btn sm dark" type="submit">Add</button></form>` : ''}
      <details class="tl" data-id="${esc(t.id)}" ${openDetails.has(t.id) ? 'open' : ''}><summary>Timeline · ${(t.events || []).length} steps</summary>
        ${(t.events || []).slice().sort((a, b) => b.id - a.id).map(e => `<div class="ev ${e.event_type === 'staff_note' ? 'note' : ''}"><span>${esc(String(e.created_at).slice(11, 16))}</span><div><b>${esc(e.actor)}</b> · ${esc(e.message)}</div></div>`).join('')}
      </details>
    </article>`;
  }).join('');
  firstSnap = false;
  tickSla();
}
async function act(url, body, okMsg) {
  const r = await post(url, { ...body, agent: ME });
  if (!r.ok) { const d = await r.json().catch(() => ({})); toast(typeof d.detail === 'string' ? d.detail : 'Action failed'); return; }
  const t = await r.json(); if (t && t.id) { TK.set(t.id, t); renderCases(t.id); }
  if (okMsg) toast(okMsg);
}
$('cases').addEventListener('click', e => {
  const done = e.target.closest('[data-done]');
  if (done) return act(`/api/tickets/${encodeURIComponent(done.dataset.case)}/tasks/${encodeURIComponent(done.dataset.done)}/done`, { outcome: `done (${ME})` });
  const b = e.target.closest('[data-act]'); if (!b) return;
  const id = b.dataset.id, u = `/api/tickets/${encodeURIComponent(id)}`;
  if (b.dataset.act === 'take') act(u + '/status', { status: 'in_progress', note: `${ME} took over the case.` }, `${id} is yours`);
  if (b.dataset.act === 'resolve') act(u + '/status', { status: 'resolved', note: `Resolved by ${ME}.` }, `${id} resolved`);
  if (b.dataset.act === 'note') { const f = document.querySelector(`.notebox[data-id="${CSS.escape(id)}"]`); f.hidden = !f.hidden; if (!f.hidden) f.querySelector('input').focus(); }
  if (b.dataset.act === 'prio') menu(b, Object.keys(PR).map(p => `<button class="opt" type="button" data-p="${p}"><span class="prio ${p}">${PSHORT[p]}</span>${{ P0_critical: 'Critical · danger', P1_urgent: 'Urgent', P2_high: 'High', P3_normal: 'Normal' }[p]}</button>`).join(''),
    m => m.onclick = ev => { const o = ev.target.closest('[data-p]'); if (o) { closeMenu(); act(u + '/priority', { priority: o.dataset.p }, `${id} → ${PSHORT[o.dataset.p]}`); } });
  if (b.dataset.act === 'assign') menu(b, Object.entries(TEAMS).map(([k, v]) => `<button class="opt" type="button" data-team="${esc(v)}">${esc(v)}</button>`).join('')
    + `<div class="sep"></div><form id="as-f"><input id="as-p" type="text" maxlength="120" placeholder="…or a role, e.g. Guest Communication on shift"></form>`,
    m => { m.onclick = ev => { const o = ev.target.closest('[data-team]'); if (o) { closeMenu(); act(u + '/assign', { team: o.dataset.team }, `${id} → ${o.dataset.team}`); } };
      $('as-f').onsubmit = ev => { ev.preventDefault(); const v = $('as-p').value.trim(); if (v) { closeMenu(); act(u + '/assign', { to: v }, `${id} → ${v}`); } }; });
});
$('cases').addEventListener('submit', e => {
  const f = e.target.closest('.notebox'); if (!f) return; e.preventDefault();
  const v = f.querySelector('input').value.trim(); if (!v) return;
  f.hidden = true; act(`/api/tickets/${encodeURIComponent(f.dataset.id)}/note`, { text: v }, 'Note added');
});
// Parses trusted, already-escaped markup into inert nodes (DOMParser never runs scripts) and swaps it into `el`.
function setMarkup(el, html) { el.replaceChildren(...new DOMParser().parseFromString(html, 'text/html').body.childNodes); }
function menu(anchor, html, wire) {
  const m = $('menu'); setMarkup(m, html); m.hidden = false;
  const r = anchor.getBoundingClientRect();
  m.style.left = Math.min(r.left, innerWidth - 240) + 'px';
  m.style.top = (r.bottom + 6 + 320 > innerHeight ? Math.max(8, r.top - m.offsetHeight - 6) : r.bottom + 6) + 'px';
  wire(m);
}
function closeMenu() { $('menu').hidden = true; }
document.addEventListener('mousedown', e => { if (!$('menu').hidden && !e.target.closest('#menu') && !e.target.closest('[data-act]')) closeMenu(); });

// ---------- staff schedule (Gantt) ----------
let SCHED = null, lastDecisionId = null;
const BUMPS = [];
const wall = iso => { const m = String(iso).match(/(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})/); return m ? Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5]) : NaN; };
const labelWall = (lbl, year) => { const m = String(lbl).match(/(\d{1,2})\.(\d{1,2})\.\s+(\d{1,2}):(\d{2})/); return m ? Date.UTC(year, +m[2] - 1, +m[1], +m[3], +m[4]) : NaN; };
function renderSchedule(sc, flash) {
  if (!sc || !Array.isArray(sc.resources)) { $('gantt').innerHTML = '<p class="eb">Staff schedule unavailable.</p>'; return; }
  SCHED = sc;
  const anyIso = sc.resources.flatMap(r => r.bookings).map(b => b.start).find(Boolean) || '2026-11-28T10:00';
  const year = +String(anyIso).slice(0, 4) || 2026;
  const now = labelWall(sc.now, year);
  $('sc-now').textContent = String(sc.now).replace(/^\w+ /, '');
  $('sc-cap').textContent = sc.capacity_override ? `${sc.capacity_override} person per partner` : '';
  const from = now - 30 * 60000, to = now + 7.5 * 60 * 60000, span = to - from, pct = v => ((v - from) / span * 100);
  const hours = []; for (let h = Math.ceil(from / 3600000) * 3600000; h <= to; h += 3600000) hours.push(h);
  const d = sc.last_decision, moved = new Set((d?.bumped || []).map(x => x.booking_id));
  const rows = sc.resources.map(r => {
    const jobs = r.bookings.map(b => {
      const s = wall(b.start), um = String(b.until).match(/(\d{1,2}):(\d{2})/);
      let e = um ? Date.UTC(new Date(s).getUTCFullYear(), new Date(s).getUTCMonth(), new Date(s).getUTCDate(), +um[1], +um[2]) : s + 3600000;
      if (e <= s) e += 86400000;
      return { b, s, e };
    }).filter(j => j.e > from && j.s < to);
    return { r, jobs };
  }).sort((a, b) => (b.jobs.some(j => j.b.source === 'mia') - a.jobs.some(j => j.b.source === 'mia')) || a.r.kind.localeCompare(b.r.kind));
  const busyRows = rows, freeRows = [];
  const ticks = hours.filter((h, i) => i % 2 === 0).map(h => `<span style="left:${pct(h)}%">${String(new Date(h).getUTCHours()).padStart(2, '0')}:00</span>`).join('');
  $('gantt').innerHTML = `<div class="g-head"><span></span><div class="ticks">${ticks}</div></div>` + busyRows.map(({ r, jobs }) => `<div class="g-row ${jobs.length ? '' : 'idle'}">
      <div class="nm">${esc(r.name)}<small>${esc(r.kind.replace('_', ' '))} · ${esc(r.city)}</small></div>
      <div class="track">${hours.map(h => `<i class="hr" style="left:${pct(h)}%"></i>`).join('')}<i class="now" style="left:${pct(now)}%"></i>
        ${jobs.map(({ b, s, e }) => {
          const left = Math.max(0, pct(s)), width = Math.max(1.2, Math.min(100, pct(e)) - left);
          const cls = b.source === 'plan' ? 'plan' : (b.paid ? 'paid' : 'free') + ' ' + (String(b.priority || '').match(/P[01]/) || [''])[0];
          const fl = flash && (b.id === d?.booking_id || moved.has(b.id));
          const ghost = b.bumped_from ? (() => { const g = labelWall(b.bumped_from, year); return isNaN(g) ? '' : `<span class="ghost" style="left:${Math.max(0, pct(g))}%;width:${width}%" title="was here">was ${esc(String(b.bumped_from).slice(-5))}</span>`; })() : '';
          const tip = b.source === 'plan' ? `${b.slot}-${b.until} ${b.job} · ${b.flat} (planned)` : `${b.slot}-${b.until} ${b.job} · ${b.flat} · ${first(b.guest)} · ${b.priority}${b.case_id ? ' · ' + b.case_id : ''}${b.bumped_from ? ' · moved from ' + b.bumped_from + (b.bump_reason ? ': ' + b.bump_reason : '') : ''}`;
          return `${ghost}<span class="job ${cls} ${b.bumped_from ? 'moved' : ''} ${fl ? 'flash' : ''}" style="left:${left}%;width:${width}%" title="${esc(tip)}">${b.bumped_from ? '<span class="tag">moved</span>' : ''}${esc(b.job)}<small>${esc(b.source === 'plan' ? b.flat : (first(b.guest) + ' · ' + b.flat))}</small></span>`;
        }).join('')}</div></div>`).join('')
    + (freeRows.length ? `<div class="g-free"><b>Free until ${esc(String(new Date(to).getUTCHours()).padStart(2, '0'))}:00</b>${freeRows.map(x => esc(x.r.name)).join(' · ')}</div>` : '');
}
const hm = x => (String(x || '').match(/\d{1,2}:\d{2}/) || [''])[0];
function renderBumps() {
  $('bumps').innerHTML = BUMPS.slice(0, 3).map((b, i) => `<div class="bump ${i ? 'old' : ''}" style="${b.shown ? 'animation:none' : ''}"><span class="eb">Priority decision · ${esc(b.at)}</span>
    <b>${esc(b.job)}</b> for ${esc(first(b.guest))} moved
    <span class="mv">${esc(hm(b.from))} → ${esc(hm(b.to))}</span>
    to make room for a ${esc(b.by_priority)} job${b.by ? ` for ${esc(first(guestName(b.by)))}` : ''} · ${esc(plainWho(b.who))}. ${esc(first(b.guest))} was told${b.goodwill ? '; goodwill task for Guest Experience' : ''}.</div>`).join('');
  BUMPS.forEach(b => b.shown = true);
}
fetch('/api/schedule').then(r => r.ok ? r.json() : null).then(sc => renderSchedule(sc)).catch(() => renderSchedule(null));

// ---------- the live event stream ----------
function connectOps() {
  const ws = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/ops`);
  ws.onopen = () => $('conn').classList.remove('off');
  ws.onmessage = e => handle(JSON.parse(e.data));
  ws.onclose = () => { $('conn').classList.add('off'); setTimeout(connectOps, 1500); };
}
function handle(ev) {
  {
    const p = ev.payload || {}, ty = ev.type;
    if (ty === 'snapshot') { TK.clear(); p.tickets.forEach(t => TK.set(t.id, t)); firstSnap = true; renderCases(); return; }
    if (ty === 'tickets.cleared') { TK.clear(); renderCases(); feed('case', 'All cases cleared'); return; }
    if (ty.startsWith('ticket.')) {
      const was = TK.get(p.id); TK.set(p.id, p); renderCases(p.id); renderCalls();
      if (ty === 'ticket.created') feed('case', `<b>${esc(p.id)}</b> opened for ${esc(first(p.guest_name))}: ${esc(p.title)}`);
      if (ty === 'ticket.escalated') feed('handoff', `<b>${esc(p.id)}</b> handed to ${esc(p.assigned_agent)} · ${esc(p.escalation_reason || '')}`);
      else if (was && was.status !== p.status && p.status === 'resolved') feed('done', `<b>${esc(p.id)}</b> resolved`);
      return;
    }
    if (ty === 'schedule.updated') {
      const d = p.last_decision, isNew = d && d.booking_id !== lastDecisionId && lastDecisionId !== null;
      if (d && lastDecisionId !== null && d.booking_id !== lastDecisionId) feed('booked', `<b>${esc(d.job)}</b> at ${esc(d.flat)} · ${esc(shortSlot(d.slot))} · ${esc(plainWho(d.who))}`);
      lastDecisionId = d ? d.booking_id : lastDecisionId === null ? -1 : lastDecisionId;
      renderSchedule(p, isNew); return;
    }
    if (ty === 'schedule.bumped') {
      BUMPS.unshift({ at: new Date().toLocaleTimeString('en-GB', { hour: '2-digit', minute: '2-digit' }), job: p.job, guest: p.guest, from: p.from, to: p.to, who: p.who, by_priority: p.by_priority, by: p.by_booking_code, goodwill: p.goodwill_task });
      renderBumps();
      feed('bump', `<b>${esc(p.job)}</b> for ${esc(first(p.guest))} moved ${esc(String(p.from).replace(/^\w+ /, ''))} → ${esc(String(p.to).replace(/^\w+ /, ''))} for a ${esc(p.by_priority)} job`);
      return;
    }
    if (ty === 'ops.action_executed') { const l = actionLine(p); if (l) feed('booked', l); return; }
    if (ty === 'schedule.cancelled') { feed('task', `Booking cancelled · ${esc(first(guestName(p.booking_code)))}`); return; }
    if (ty === 'worker.action') {
      if (p.kind === 'model' || p.kind === 'decision') return;
      feed(WORKER_KIND[p.kind] || p.kind, `${p.booking_code ? `<b>${esc(first(guestName(p.booking_code)))}</b> · ` : ''}${esc(p.text)}`, String(p.sim_at || '').slice(-5));
      return;
    }
    if (ty === 'security.flag') { feed('flag', `${esc(p.what)} → ${esc(p.action)}${p.booking_code ? ' · ' + esc(first(guestName(p.booking_code))) : ''}`); return; }
    if (ty === 'replay.state') { renderReplay(p); return; }
    if (ty === 'replay.clock') { $('rp-clock').textContent = p.clock; $('sim-clock').textContent = p.running ? 'Day replay ' + p.clock : ''; return; }
    // live conversations
    if (ty === 'call.started') { upsertCall(p.call_id, { booking: p.booking, mode: p.mode || 'voice', start: Date.now(), ended: false, fresh: true }); renderCalls(); return; }
    if (ty === 'call.identified') { upsertCall(p.call_id, { booking: p.booking }); renderCalls(); return; }
    if (ty === 'call.turn') {
      const c = upsertCall(p.call_id, {});
      c.lines.push({ role: p.role, text: p.text }); if (c.lines.length > 40) c.lines.shift();
      c.doing = p.role === 'guest' ? 'Thinking about the answer' : (c.mode === 'text' ? 'Waiting for the guest' : 'Listening'); c.tool = null; c.sayFresh = true;
      renderCalls(); return;
    }
    if (ty === 'call.tool') {
      const c = upsertCall(p.call_id, {});
      if (p.phase === 'start') { c.tool = p.name; c.doing = TOOL_LABEL[p.name] || p.name; }
      else { c.tool = null; c.doing = p.ok === false ? `${TOOL_LABEL[p.name] || p.name}: failed` : 'Answering';
        const who = esc(first((c.booking || {}).guest_name) || 'the guest'), said = TOOL_DONE[p.name];
        if (said && p.ok !== false) feed(said[0], said[1].replace('{g}', `<b>${who}</b>`)); }
      renderCalls(); return;
    }
    if (ty === 'call.ended') { endCall_(p.call_id, p.escalated); renderCalls(); return; }
    if (ty === 'decision.evaluated' && p.call_id) {
      const c = CALLS.get(p.call_id); if (!c) return;
      c.level = emotionOf(p.answers || {}, c.level);
      const issue = ((p.answers || {}).arbio_issue || {}).choice;
      c.topic = PATHS[p.recommended_path] || issue || c.topic;
      renderCalls(); return;
    }
  }
}
connectOps();

// ---------- drawers ----------
function closeDrawers() { $('follow').hidden = true; $('tools').hidden = true; $('scrim').hidden = true; FOLLOW = null; }
document.querySelectorAll('[data-close]').forEach(b => b.onclick = closeDrawers);
$('scrim').onclick = closeDrawers;
document.addEventListener('keydown', e => { if (e.key === 'Escape') { closeMenu(); closeDrawers(); } });
$('open-tools').onclick = () => { $('tools').hidden = false; $('scrim').hidden = false; };
$('logout').onclick = () => post('/api/logout').then(() => location.href = '/login');

// guest page: the server mints a signed guest link (the page opened from here behaves exactly like that guest)
function syncGuestLink() { const v = $('gl-pick').value; $('m-pick').value = v; $('gl-open').href = $('m-open').href = '/guest' + (v ? '?booking=' + encodeURIComponent(v) : ''); }
$('gl-pick').onchange = syncGuestLink;
$('m-pick').onchange = () => { $('gl-pick').value = $('m-pick').value; syncGuestLink(); };   // phone bar, same choice
$('gl-copy').onclick = async () => {
  const r = await post('/api/guest-link', { booking_code: $('gl-pick').value }); if (!r.ok) return toast('Could not create a link');
  const { url } = await r.json();
  try { await navigator.clipboard.writeText(url); toast('Guest link copied'); } catch (e) { prompt('Guest link', url); }
};

let clearTimer;
$('btn-clear').onclick = async () => {
  const b = $('btn-clear');
  if (!b.classList.contains('armed')) { b.classList.add('armed'); b.textContent = 'Click again to delete all'; clearTimer = setTimeout(() => { b.classList.remove('armed'); b.textContent = 'Clear all cases'; }, 4000); return; }
  clearTimeout(clearTimer); b.classList.remove('armed'); b.textContent = 'Clearing…';
  try { await fetch('/api/tickets', { method: 'DELETE' }); TK.clear(); BUMPS.length = 0; renderBumps(); renderCases(); } finally { b.textContent = 'Clear all cases'; }
};

// ---------- day replay ----------
let SITS = [], pickedSits = new Set(['S01', 'S09']);
fetch('/api/situations').then(r => r.json()).then(ss => { SITS = ss; renderSits(); });
fetch('/api/replay/state').then(r => r.json()).then(renderReplay);
function renderSits() {
  $('rp-sits').innerHTML = SITS.map(x => `<button type="button" aria-pressed="${pickedSits.has(x.id)}" data-sid="${esc(x.id)}" title="${esc(x.title)} · ${esc(x.events)} events">${esc(x.id)} · ${esc(x.title.length > 28 ? x.title.slice(0, 27) + '…' : x.title)}</button>`).join('');
}
$('rp-sits').onclick = e => { const b = e.target.closest('[data-sid]'); if (!b) return; pickedSits.has(b.dataset.sid) ? pickedSits.delete(b.dataset.sid) : pickedSits.add(b.dataset.sid); renderSits(); };
const postJ = (u, body) => post(u, body).then(r => r.json());
$('rp-start').onclick = async () => renderReplay(await postJ('/api/replay/start', { situations: [...pickedSits], speed: +$('rp-speed').value }));
$('rp-pause').onclick = async () => { const st = await fetch('/api/replay/state').then(r => r.json()); renderReplay(await postJ('/api/replay/' + (st.running ? 'pause' : 'resume'))); };
$('rp-next').onclick = async () => renderReplay(await postJ('/api/replay/next'));
$('rp-reset').onclick = async () => renderReplay(await postJ('/api/replay/reset'));
function renderReplay(st) {
  if (!st) return;
  $('rp-clock').textContent = st.clock + (st.thinking ? ' · Mia is working' : '');
  $('rp-pause').textContent = st.running ? 'Pause' : 'Resume';
  $('rp-events').innerHTML = (st.events || []).map(e => `<li class="${esc(e.status)}"><small>${esc(e.sid)} · ${esc(String(e.at).slice(5, 16).replace('T', ' '))} · ${esc(String(e.kind).replace(/_/g, ' '))}${e.by ? ' · ' + esc(e.by) : ''} · ${esc(e.status)}${e.why ? ' · ' + esc(e.why) : ''}</small>${esc(e.text)}</li>`).join('') || '<li class="pending">Pick situations and press Start day.</li>';
}

// ---------- call simulator (staff test call with the full staff view) ----------
let callWs = null, micCtx = null, micStream = null, playCtx = null, playAt = 0, sources = [], bubble = { guest: null, agent: null }, aec = null, audioRate = 24000;
function say(kind, text, label) {
  const d = document.createElement('div'); d.className = 'm ' + kind;
  if (label) { const s = document.createElement('small'); s.textContent = label; d.appendChild(s); }
  const sp = document.createElement('span'); sp.textContent = text; d.appendChild(sp);
  $('simfeed').appendChild(d); $('simfeed').scrollTop = $('simfeed').scrollHeight; return d;
}
function stream(role, text, final) {
  if (final) { if (text && !bubble[role]) say(role, text, role === 'guest' ? 'Caller (typed)' : 'Mia'); bubble[role] = null; return; }
  text = text.replace(/<[^>]*>|\{[^}]*\}/g, ''); if (!text.trim() && !bubble[role]) return;
  if (!bubble[role]) bubble[role] = say(role, '', role === 'guest' ? 'Caller' : 'Mia');
  bubble[role].querySelector('span').textContent += text; $('simfeed').scrollTop = $('simfeed').scrollHeight;
}
$('btn-call').onclick = startCall;
$('btn-hang').onclick = () => endCall('You hung up.');
$('say').onsubmit = e => { e.preventDefault(); const v = $('say-text').value.trim(); if (v && callWs?.readyState === 1) { callWs.send(JSON.stringify({ type: 'text', text: v })); $('say-text').value = ''; } };
async function startCall() {
  $('simfeed').innerHTML = '';
  $('btn-call').disabled = true; $('btn-hang').disabled = false; $('say-text').disabled = false; $('say-btn').disabled = false;
  $('status').textContent = 'Dialling…';
  playCtx = new AudioContext({ sampleRate: 24000 }); playAt = 0;
  aec = await ArbioAEC.create(playCtx);
  say('sys', aec ? 'Echo cancellation on: you can interrupt Mia, also on speakers.' : 'No echo cancellation: the mic pauses while Mia speaks (use headphones to interrupt).');
  callWs = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/call?booking=${encodeURIComponent($('caller').value)}`);
  callWs.binaryType = 'arraybuffer';
  callWs.onmessage = e => typeof e.data === 'string' ? onEvent(JSON.parse(e.data)) : play(e.data);
  callWs.onclose = () => endCall();
  try { await startMic(); } catch (err) { say('sys', 'Microphone not available. Type as the caller below.'); }
}
async function startMic() {
  micStream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 } });
  micCtx = new AudioContext();
  const worklet = `class Cap extends AudioWorkletProcessor { process(i) { if (i[0][0]) this.port.postMessage(i[0][0].slice(0)); return true; } } registerProcessor('cap', Cap);`;
  await micCtx.audioWorklet.addModule(URL.createObjectURL(new Blob([worklet], { type: 'application/javascript' })));
  const node = new AudioWorkletNode(micCtx, 'cap'); micCtx.createMediaStreamSource(micStream).connect(node);
  const ratio = micCtx.sampleRate / 16000; let pending = [], pos = 0;
  node.port.onmessage = ({ data }) => {
    let peak = 0;
    for (; pos < data.length; pos += ratio) { const v = data[Math.floor(pos)]; pending.push(v); peak = Math.max(peak, Math.abs(v)); }
    pos -= data.length;
    const muted = !aec && !$('headphones').checked && playCtx && playCtx.currentTime < playAt + 0.4;
    $('mic').style.width = (muted ? 0 : Math.min(100, peak * 160)) + '%';
    if (pending.length >= 1600 && callWs?.readyState === 1) {
      const pcm = new Int16Array(pending.length);
      if (!muted) pending.forEach((v, i) => pcm[i] = Math.max(-1, Math.min(1, v)) * 0x7fff);
      callWs.send(pcm.buffer); pending = [];
    }
  };
}
function play(buf) {
  if (!playCtx) return;
  const pcm = new Int16Array(buf), f = new Float32Array(pcm.length);
  for (let i = 0; i < pcm.length; i++) f[i] = pcm[i] / 0x8000;
  const b = playCtx.createBuffer(1, f.length, audioRate); b.copyToChannel(f, 0);
  const s = playCtx.createBufferSource(); s.buffer = b; s.connect(aec ? aec.node : playCtx.destination);
  playAt = Math.max(playAt, playCtx.currentTime + 0.03); s.start(playAt); playAt += b.duration;
  sources.push(s); s.onended = () => sources = sources.filter(x => x !== s);
}
function stopPlayback() { sources.forEach(s => { try { s.stop(); } catch (e) {} }); sources = []; playAt = 0; }
function endCall(msg) {
  if (!callWs && !micCtx) return;
  try { callWs?.readyState === 1 && callWs.send(JSON.stringify({ type: 'hangup' })); callWs?.close(); } catch (e) {}
  callWs = null;
  micStream?.getTracks().forEach(t => t.stop()); micCtx?.close(); micCtx = null; micStream = null;
  const pc = playCtx; playCtx = null; const oldAec = aec; aec = null;
  setTimeout(() => oldAec?.close(), Math.max(500, (playAt - (pc?.currentTime || 0)) * 1000 + 500));
  setTimeout(() => pc?.close(), Math.max(500, (playAt - (pc?.currentTime || 0)) * 1000 + 500));
  $('btn-call').disabled = false; $('btn-hang').disabled = true; $('say-text').disabled = true; $('say-btn').disabled = true;
  $('mic').style.width = 0;
  $('status').textContent = msg || ($('status').textContent.includes('Transferred') ? $('status').textContent : 'Call ended.');
}
function onEvent(ev) {
  switch (ev.type) {
    case 'status':
      if (ev.state === 'reconnecting') say('sys', 'Network dropped: resuming the same Live session…');
      if (ev.state === 'reconnected') say('sys', 'Resumed.');
      if (ev.state === 'live') $('status').textContent = `Live · ${ev.call_id} · speak now`;
      if (ev.state === 'identified') say('sys', `Booking identified: ${ev.booking.guest_name} · ${ev.booking.flat_name}`);
      break;
    case 'transcript': stream(ev.role, ev.text, ev.final); break;
    case 'audio_rate': audioRate = ev.rate || 24000; break;
    case 'interrupted': stopPlayback(); bubble.agent = null; break;
    case 'ignored': { const last = [...document.querySelectorAll('#simfeed .m.guest')].pop(); if (last) { last.classList.add('ignored'); last.title = 'Ignored: ' + ev.reason; } bubble.guest = null; break; }
    case 'tool': say('tool', `${ev.name}(${JSON.stringify(ev.args)}) → ${ev.result && ev.result.ok === false ? 'FAILED: ' + (ev.result.error || '') : 'ok'}`); break;
    case 'supervisor_note': say('note', ev.text, 'Supervisor note → Mia (private)'); break;
    case 'decision': { const e = ev.emotion || {}; say('note', `${e.label || '—'} (${e.level || 'ok'}) · ${PATHS[ev.recommended_path] || ev.recommended_path} · ${ev.recommended_priority}${ev.should_escalate ? ' · HAND TO PERSON' : ''} · ${ev.latency_ms} ms`, `Decision 1 · turn ${ev.turn}`); break; }
    case 'handoff': say('handoff', `Routing to a person: ${ev.agent} · case ${ev.ticket.id} · ${ev.reason}`); $('status').textContent = `Handing over to ${ev.agent}…`; break;
    case 'security': say('flag', `${ev.what} · P=${(+ev.p).toFixed(2)} → ${ev.action}\n"${ev.text}"`, 'Flagged by Decision 1'); break;
    case 'ended': { const why = ev.reason ? ` (${ev.reason})` : ' after saying goodbye'; const done = () => { if (playCtx && playCtx.state !== 'closed' && playCtx.currentTime < playAt + 0.3) return setTimeout(done, 200); endCall(`Mia ended the conversation${why}.`); }; done(); break; }
    case 'transferred': { const done = () => { if (playCtx && playCtx.state !== 'closed' && playCtx.currentTime < playAt + 0.3) return setTimeout(done, 200); endCall(`Transferred to the human queue · case ${ev.ticket_id}.`); }; done(); break; }
    case 'error': say('sys', ev.message); break;
  }
}
