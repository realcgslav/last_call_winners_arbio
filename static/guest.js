const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
let booking = null;
let ws = null, mode = 'voice', micCtx = null, micStream = null, playCtx = null, playAt = 0, sources = [], bubble = {}, analyser = null;
let micLevel = 0, outLevel = 0, orbState = 'connecting', thinkingUntil = 0, startedAt = 0, timerT = null, shownCards = new Set();
let warm = null, warmReady = false, active = false, warmTimer = null, rewarms = 0;

// ---------- the guest's language: the booking's, then the conversation's (Mia's) ----------
const T = {
  en: { nights_left: n => n === 1 ? 'Last night' : `${n} nights left`, tab_stay: 'Your stay', tab_req: 'My requests', your_stay: 'Your stay', checkin: 'Check-in', checkout: 'Check-out',
    mia_eb: 'Mia · Arbio support · 24/7', mia_title: 'Need anything? Just tell Mia.',
    mia_sub: "A door that won't open, a cold flat, one more night. Mia knows your apartment, sorts it out right away and brings in the right person when needed.",
    talk: 'Talk to Mia', write: 'Write instead', messages: 'Messages', messages_t: 'Write to us', messages_sub: 'Mia and our team answer here, also after a call.',
    no_messages: 'No messages yet.', msg_ph: 'Write a message', send: 'Send', good_to_know: 'Good to know', wifi_name: 'Network', wifi_pw: 'Password',
    you: 'You', req_title: 'What we are doing for you', live: 'Live', req_sub: 'Updates the moment our team moves.',
    req_empty: 'Nothing open. Whatever you ask Mia shows up here, step by step.', next: 'Next', open_n: n => n === 1 ? '1 open request' : `${n} open requests`,
    st: { open: 'Received', in_progress: 'In progress', waiting_team: 'With our team', escalated_human: 'With a colleague', resolved: 'Resolved' },
    s_connecting: 'Connecting', s_listening: 'Listening', s_speaking: 'Mia is speaking', s_thinking: 'One moment', s_here: 'Mia is here',
    s_reconnecting: 'Reconnecting', s_ended: 'Conversation ended', s_handoff: 'Connecting you to {n}',
    type: 'Type', talk_s: 'Talk', type_ph: 'Type a message', end: 'End', confirmed: 'Confirmed', changed: 'Changed', colleague: 'Your colleague',
    mic_off: 'Microphone unavailable. You can type instead.', error: 'Something went wrong on our side. Please try again.',
    ended_by_mia: 'Mia ended the conversation. You can reach us any time.', msg_fail: 'Message not sent, please try again.',
    bad_link: 'This reservation link is not valid or has expired.', no_link: 'Please open your personal link', no_link_sub: 'You find it in your booking confirmation.',
    tools: { apartment: 'Checking your apartment', calendar: 'Checking the calendar', search: 'Looking it up', booking: 'Booking it',
      team: 'Bringing in the team', sending: 'Sending it to you', alt: 'Finding another apartment', working: 'Working on it' } },
  de: { nights_left: n => n === 1 ? 'Letzte Nacht' : `Noch ${n} Nächte`, tab_stay: 'Ihr Aufenthalt', tab_req: 'Meine Anfragen', your_stay: 'Ihr Aufenthalt', checkin: 'Check-in', checkout: 'Check-out',
    mia_eb: 'Mia · Arbio Support · 24/7', mia_title: 'Brauchen Sie etwas? Sagen Sie es Mia.',
    mia_sub: 'Die Tür geht nicht auf, die Wohnung ist kalt, eine Nacht länger. Mia kennt Ihre Wohnung, erledigt es sofort und holt bei Bedarf die richtige Person dazu.',
    talk: 'Mit Mia sprechen', write: 'Lieber schreiben', messages: 'Nachrichten', messages_t: 'Schreiben Sie uns', messages_sub: 'Mia und unser Team antworten hier, auch nach einem Anruf.',
    no_messages: 'Noch keine Nachrichten.', msg_ph: 'Nachricht schreiben', send: 'Senden', good_to_know: 'Gut zu wissen', wifi_name: 'Netzwerk', wifi_pw: 'Passwort',
    you: 'Sie', req_title: 'Was wir für Sie tun', live: 'Live', req_sub: 'Aktualisiert sich, sobald unser Team handelt.',
    req_empty: 'Nichts offen. Alles, worum Sie Mia bitten, erscheint hier, Schritt für Schritt.', next: 'Als Nächstes', open_n: n => n === 1 ? '1 offene Anfrage' : `${n} offene Anfragen`,
    st: { open: 'Eingegangen', in_progress: 'In Bearbeitung', waiting_team: 'Bei unserem Team', escalated_human: 'Bei einem Kollegen', resolved: 'Erledigt' },
    s_connecting: 'Verbinde', s_listening: 'Hört zu', s_speaking: 'Mia spricht', s_thinking: 'Einen Moment', s_here: 'Mia ist da',
    s_reconnecting: 'Verbinde neu', s_ended: 'Gespräch beendet', s_handoff: 'Verbinde Sie mit {n}',
    type: 'Tippen', talk_s: 'Sprechen', type_ph: 'Nachricht eingeben', end: 'Beenden', confirmed: 'Bestätigt', changed: 'Geändert', colleague: 'Ihr Ansprechpartner',
    mic_off: 'Mikrofon nicht verfügbar. Sie können stattdessen tippen.', error: 'Bei uns ist etwas schiefgelaufen. Bitte versuchen Sie es erneut.',
    ended_by_mia: 'Mia hat das Gespräch beendet. Sie erreichen uns jederzeit.', msg_fail: 'Nachricht nicht gesendet, bitte erneut versuchen.',
    bad_link: 'Dieser Buchungslink ist ungültig oder abgelaufen.', no_link: 'Bitte öffnen Sie Ihren persönlichen Link', no_link_sub: 'Sie finden ihn in Ihrer Buchungsbestätigung.',
    tools: { apartment: 'Prüfe Ihre Wohnung', calendar: 'Prüfe den Kalender', search: 'Suche nach', booking: 'Buche es',
      team: 'Hole das Team dazu', sending: 'Sende es Ihnen', alt: 'Suche eine andere Wohnung', working: 'Bin dran' } },
  pl: { nights_left: n => n === 1 ? 'Ostatnia noc' : `Pozostało nocy: ${n}`, tab_stay: 'Twój pobyt', tab_req: 'Moje zgłoszenia', your_stay: 'Twój pobyt', checkin: 'Zameldowanie', checkout: 'Wymeldowanie',
    mia_eb: 'Mia · wsparcie Arbio · 24/7', mia_title: 'Potrzebujesz czegoś? Powiedz Mii.',
    mia_sub: 'Drzwi się nie otwierają, w mieszkaniu jest zimno, jeszcze jedna noc. Mia zna Twoje mieszkanie, załatwia sprawę od razu, a w razie potrzeby włącza właściwą osobę.',
    talk: 'Porozmawiaj z Mią', write: 'Wolę napisać', messages: 'Wiadomości', messages_t: 'Napisz do nas', messages_sub: 'Mia i nasz zespół odpowiadają tutaj, także po rozmowie.',
    no_messages: 'Brak wiadomości.', msg_ph: 'Napisz wiadomość', send: 'Wyślij', good_to_know: 'Warto wiedzieć', wifi_name: 'Sieć', wifi_pw: 'Hasło',
    you: 'Ty', req_title: 'Co dla Ciebie robimy', live: 'Na żywo', req_sub: 'Aktualizuje się, gdy tylko nasz zespół działa.',
    req_empty: 'Nic otwartego. Wszystko, o co poprosisz Mię, pojawi się tutaj, krok po kroku.', next: 'Dalej', open_n: n => n === 1 ? '1 otwarte zgłoszenie' : `Otwarte zgłoszenia: ${n}`,
    st: { open: 'Przyjęte', in_progress: 'W toku', waiting_team: 'U naszego zespołu', escalated_human: 'U pracownika', resolved: 'Rozwiązane' },
    s_connecting: 'Łączenie', s_listening: 'Słucham', s_speaking: 'Mia mówi', s_thinking: 'Chwileczkę', s_here: 'Mia jest tutaj',
    s_reconnecting: 'Ponowne łączenie', s_ended: 'Rozmowa zakończona', s_handoff: 'Łączę Cię z: {n}',
    type: 'Pisz', talk_s: 'Mów', type_ph: 'Napisz wiadomość', end: 'Zakończ', confirmed: 'Potwierdzone', changed: 'Zmiana', colleague: 'Twój opiekun',
    mic_off: 'Mikrofon niedostępny. Możesz pisać.', error: 'Coś poszło nie tak po naszej stronie. Spróbuj ponownie.',
    ended_by_mia: 'Mia zakończyła rozmowę. Możesz napisać do nas w każdej chwili.', msg_fail: 'Nie wysłano wiadomości, spróbuj ponownie.',
    bad_link: 'Ten link do rezerwacji jest nieważny lub wygasł.', no_link: 'Otwórz swój osobisty link', no_link_sub: 'Znajdziesz go w potwierdzeniu rezerwacji.',
    tools: { apartment: 'Sprawdzam mieszkanie', calendar: 'Sprawdzam kalendarz', search: 'Szukam informacji', booking: 'Rezerwuję',
      team: 'Włączam zespół', sending: 'Wysyłam do Ciebie', alt: 'Szukam innego mieszkania', working: 'Zajmuję się tym' } },
  fr: { nights_left: n => n === 1 ? 'Dernière nuit' : `Encore ${n} nuits`, tab_stay: 'Votre séjour', tab_req: 'Mes demandes', your_stay: 'Votre séjour', checkin: 'Arrivée', checkout: 'Départ',
    mia_eb: 'Mia · support Arbio · 24h/24', mia_title: 'Besoin de quelque chose ? Dites-le à Mia.',
    mia_sub: "Une porte qui ne s'ouvre pas, un appartement froid, une nuit de plus. Mia connaît votre appartement, règle tout de suite et fait appel à la bonne personne si besoin.",
    talk: 'Parler à Mia', write: 'Écrire plutôt', messages: 'Messages', messages_t: 'Écrivez-nous', messages_sub: 'Mia et notre équipe répondent ici, même après un appel.',
    no_messages: 'Pas encore de messages.', msg_ph: 'Écrire un message', send: 'Envoyer', good_to_know: 'Bon à savoir', wifi_name: 'Réseau', wifi_pw: 'Mot de passe',
    you: 'Vous', req_title: 'Ce que nous faisons pour vous', live: 'En direct', req_sub: "Se met à jour dès que notre équipe avance.",
    req_empty: "Rien en cours. Tout ce que vous demandez à Mia s'affiche ici, étape par étape.", next: 'Ensuite', open_n: n => n === 1 ? '1 demande en cours' : `${n} demandes en cours`,
    st: { open: 'Reçue', in_progress: 'En cours', waiting_team: 'Chez notre équipe', escalated_human: 'Avec un collègue', resolved: 'Résolue' },
    s_connecting: 'Connexion', s_listening: "J'écoute", s_speaking: 'Mia parle', s_thinking: 'Un instant', s_here: 'Mia est là',
    s_reconnecting: 'Reconnexion', s_ended: 'Conversation terminée', s_handoff: 'Je vous passe {n}',
    type: 'Écrire', talk_s: 'Parler', type_ph: 'Écrire un message', end: 'Terminer', confirmed: 'Confirmé', changed: 'Modifié', colleague: 'Votre interlocuteur',
    mic_off: 'Micro indisponible. Vous pouvez écrire.', error: "Un problème est survenu de notre côté. Merci de réessayer.",
    ended_by_mia: 'Mia a terminé la conversation. Vous pouvez nous joindre à tout moment.', msg_fail: 'Message non envoyé, merci de réessayer.',
    bad_link: "Ce lien de réservation n'est plus valide.", no_link: 'Merci d’ouvrir votre lien personnel', no_link_sub: 'Vous le trouvez dans votre confirmation de réservation.',
    tools: { apartment: 'Je vérifie votre appartement', calendar: 'Je vérifie le calendrier', search: 'Je cherche', booking: 'Je réserve',
      team: "J'appelle l'équipe", sending: 'Je vous l’envoie', alt: 'Je cherche un autre appartement', working: 'Je m’en occupe' } },
  it: { nights_left: n => n === 1 ? 'Ultima notte' : `Ancora ${n} notti`, tab_stay: 'Il suo soggiorno', tab_req: 'Le mie richieste', your_stay: 'Il suo soggiorno', checkin: 'Check-in', checkout: 'Check-out',
    mia_eb: 'Mia · assistenza Arbio · 24/7', mia_title: 'Le serve qualcosa? Lo dica a Mia.',
    mia_sub: "Una porta che non si apre, un appartamento freddo, una notte in più. Mia conosce il suo appartamento, risolve subito e coinvolge la persona giusta quando serve.",
    talk: 'Parla con Mia', write: 'Preferisco scrivere', messages: 'Messaggi', messages_t: 'Ci scriva', messages_sub: 'Mia e il nostro team rispondono qui, anche dopo una chiamata.',
    no_messages: 'Ancora nessun messaggio.', msg_ph: 'Scriva un messaggio', send: 'Invia', good_to_know: 'Da sapere', wifi_name: 'Rete', wifi_pw: 'Password',
    you: 'Lei', req_title: 'Cosa stiamo facendo per lei', live: 'Live', req_sub: 'Si aggiorna appena il nostro team si muove.',
    req_empty: 'Niente in sospeso. Tutto ciò che chiede a Mia compare qui, passo dopo passo.', next: 'Prossimo passo', open_n: n => n === 1 ? '1 richiesta aperta' : `${n} richieste aperte`,
    st: { open: 'Ricevuta', in_progress: 'In corso', waiting_team: 'Presso il team', escalated_human: 'Con un collega', resolved: 'Risolta' },
    s_connecting: 'Connessione', s_listening: 'Ascolto', s_speaking: 'Mia sta parlando', s_thinking: 'Un attimo', s_here: 'Mia è qui',
    s_reconnecting: 'Riconnessione', s_ended: 'Conversazione terminata', s_handoff: 'La passo a {n}',
    type: 'Scrivi', talk_s: 'Parla', type_ph: 'Scriva un messaggio', end: 'Termina', confirmed: 'Confermato', changed: 'Modificato', colleague: 'Il suo referente',
    mic_off: 'Microfono non disponibile. Può scrivere.', error: 'Qualcosa è andato storto da parte nostra. Riprovi.',
    ended_by_mia: 'Mia ha terminato la conversazione. Può contattarci in qualsiasi momento.', msg_fail: 'Messaggio non inviato, riprovi.',
    bad_link: 'Questo link di prenotazione non è valido o è scaduto.', no_link: 'Apra il suo link personale', no_link_sub: 'Lo trova nella conferma di prenotazione.',
    tools: { apartment: 'Controllo il suo appartamento', calendar: 'Controllo il calendario', search: 'Cerco', booking: 'Prenoto',
      team: 'Coinvolgo il team', sending: 'Glielo invio', alt: 'Cerco un altro appartamento', working: 'Me ne occupo' } },
  es: { nights_left: n => n === 1 ? 'Última noche' : `Quedan ${n} noches`, tab_stay: 'Su estancia', tab_req: 'Mis solicitudes', your_stay: 'Su estancia', checkin: 'Entrada', checkout: 'Salida',
    mia_eb: 'Mia · soporte Arbio · 24/7', mia_title: '¿Necesita algo? Dígaselo a Mia.',
    mia_sub: 'Una puerta que no abre, un piso frío, una noche más. Mia conoce su apartamento, lo resuelve al momento y avisa a la persona adecuada cuando hace falta.',
    talk: 'Hablar con Mia', write: 'Prefiero escribir', messages: 'Mensajes', messages_t: 'Escríbanos', messages_sub: 'Mia y nuestro equipo responden aquí, también después de una llamada.',
    no_messages: 'Aún no hay mensajes.', msg_ph: 'Escriba un mensaje', send: 'Enviar', good_to_know: 'Conviene saber', wifi_name: 'Red', wifi_pw: 'Contraseña',
    you: 'Usted', req_title: 'Lo que hacemos por usted', live: 'En directo', req_sub: 'Se actualiza en cuanto nuestro equipo avanza.',
    req_empty: 'Nada pendiente. Todo lo que pida a Mia aparece aquí, paso a paso.', next: 'Siguiente', open_n: n => n === 1 ? '1 solicitud abierta' : `${n} solicitudes abiertas`,
    st: { open: 'Recibida', in_progress: 'En curso', waiting_team: 'Con nuestro equipo', escalated_human: 'Con un compañero', resolved: 'Resuelta' },
    s_connecting: 'Conectando', s_listening: 'Escuchando', s_speaking: 'Mia está hablando', s_thinking: 'Un momento', s_here: 'Mia está aquí',
    s_reconnecting: 'Reconectando', s_ended: 'Conversación terminada', s_handoff: 'Le paso con {n}',
    type: 'Escribir', talk_s: 'Hablar', type_ph: 'Escriba un mensaje', end: 'Finalizar', confirmed: 'Confirmado', changed: 'Cambiado', colleague: 'Su contacto',
    mic_off: 'Micrófono no disponible. Puede escribir.', error: 'Algo ha fallado por nuestra parte. Inténtelo de nuevo.',
    ended_by_mia: 'Mia ha terminado la conversación. Puede escribirnos cuando quiera.', msg_fail: 'Mensaje no enviado, inténtelo de nuevo.',
    bad_link: 'Este enlace de reserva no es válido o ha caducado.', no_link: 'Abra su enlace personal', no_link_sub: 'Lo encontrará en la confirmación de su reserva.',
    tools: { apartment: 'Reviso su apartamento', calendar: 'Reviso el calendario', search: 'Lo busco', booking: 'Lo reservo',
      team: 'Aviso al equipo', sending: 'Se lo envío', alt: 'Busco otro apartamento', working: 'Me encargo' } },
};
const LOCALE = { en: 'en-GB', de: 'de-DE', pl: 'pl-PL', fr: 'fr-FR', it: 'it-IT', es: 'es-ES' };
let ui = 'en';
const t = k => (T[ui] && T[ui][k] !== undefined ? T[ui][k] : T.en[k]);
function applyLang() {
  document.documentElement.lang = ui;
  $('lang').value = ui; $('lang-code').textContent = ui.toUpperCase();
  document.querySelectorAll('[data-i18n]').forEach(el => { el.textContent = t(el.dataset.i18n); });
  document.querySelectorAll('[data-i18n-ph]').forEach(el => { el.placeholder = t(el.dataset.i18nPh); });
  $('end').setAttribute('aria-label', t('end'));
  if (booking) { renderDates(); renderRequests(); }
  $('switch-l').textContent = mode === 'voice' ? t('type') : t('talk_s');
}
async function setLang(l, refetch = true) {
  if (!T[l] || l === ui) return;
  ui = l; applyLang();
  if (refetch && booking) { await refreshRequests(); guestFeed(true); }
}
$('lang').onchange = () => setLang($('lang').value);

// ---------- tabs ----------
function show(view) {
  for (const b of document.querySelectorAll('.tab')) b.setAttribute('aria-selected', String(b.dataset.view === view));
  $('view-stay').hidden = view !== 'stay'; $('view-req').hidden = view !== 'req';
  window.scrollTo({ top: 0 });
}
$('tabs').onclick = e => { const b = e.target.closest('.tab'); if (b) show(b.dataset.view); };
$('peek').onclick = () => show('req');

// ---------- reservation page ----------
// A guest opens their personal link (/guest#t=...): the token sits in the #fragment, so it never reaches a server log.
// The page swaps it for an HttpOnly cookie (POST /api/guest-session) and drops it from the address bar; after a reload
// the cookie is used. The server derives the booking from the token: a guest only ever sees their own reservation.
// Staff (console session) get the demo picker: the server mints a guest link for the reservation they pick, and the
// page then behaves exactly like that guest (explicit X-Guest-Token / ?t=, never the staff session).
// The three guests of the scripted scenes come first in every reservation picker (they exist only with Arbio's data pack).
const DEMO_GUESTS = ['rsv-c3c3c18f9dec', 'rsv-3eeb36b503f1', 'rsv-03585cf0370c'];
function bookingOptions(bs, label) {
  const opt = b => `<option value="${esc(b.booking_code)}">${esc(label(b))}</option>`;
  const demo = DEMO_GUESTS.map(c => bs.find(b => b.booking_code === c)).filter(Boolean);
  if (!demo.length) return bs.map(opt).join('');
  return `<optgroup label="Demo scenes">${demo.map(opt).join('')}</optgroup><optgroup label="All reservations">${bs.filter(b => !DEMO_GUESTS.includes(b.booking_code)).map(opt).join('')}</optgroup>`;
}
let token = new URLSearchParams(location.hash.slice(1)).get('t') || '';
const api = (path, opts = {}) => fetch(path, { ...opts, headers: { ...(opts.headers || {}), ...(token ? { 'X-Guest-Token': token } : {}) } });
async function mintLink(code) {
  const r = await fetch('/api/guest-link', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ booking_code: code }) });
  if (!r.ok) throw new Error('link'); return r.json();
}
function blank(title, sub) {
  $('flat').textContent = title; $('addr').textContent = sub || '';
  ['dates', 'mia', 'peek'].forEach(id => $(id).hidden = true);
  document.querySelectorAll('#view-stay .sec, .tabs').forEach(x => x.hidden = true);
}
function noLink() {
  blank(t('no_link'), t('no_link_sub') + ' ');
  const a = document.createElement('a'); a.href = '/login?next=/guest'; a.textContent = 'Arbio staff: log in'; a.style.color = 'inherit';
  $('addr').appendChild(a);
}
(async function boot() {
  const nav = (navigator.language || 'en').slice(0, 2); if (T[nav]) { ui = nav; applyLang(); }
  if (token) {
    const r = await fetch('/api/guest-session', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ token }) });
    history.replaceState(null, '', location.pathname + location.search);
    if (!r.ok) { token = ''; blank(t('bad_link')); return; }
  }
  const me = await fetch('/api/me').then(r => r.ok ? r.json() : {}).catch(() => ({}));
  if (me.staff && !token) {
    const bs = (await fetch('/api/bookings').then(r => r.json())).filter(b => b.booking_code !== 'UNVERIFIED-CALLER');
    $('demo').hidden = false;
    $('who').innerHTML = bookingOptions(bs, b => `${b.guest_name} · ${b.flat_name}`);
    const want = new URLSearchParams(location.search).get('booking');
    const start = (bs.find(b => b.booking_code === want) || bs.find(b => b.guest_name.startsWith('Henrik')) || bs[0]).booking_code;
    $('who').value = start; await pick(start);
  } else if (token || me.guest) loadGuest(true);
  else noLink();
})();
async function pick(code) { token = (await mintLink(code)).token; booking = null; loadGuest(true); }
// Another guest is another page: a reload drops the previous guest's call, live socket, thread and requests in one go.
$('who').onchange = () => { location.search = '?booking=' + encodeURIComponent($('who').value); };
$('copylink').onclick = async () => {
  const { url } = await mintLink($('who').value);
  try { await navigator.clipboard.writeText(url); $('copylink').textContent = 'Copied'; }
  catch (e) { prompt('Guest link', url); }
  setTimeout(() => $('copylink').textContent = 'Copy link', 2000);
};
function day(d) {
  if (!d) return ['–', ''];
  const [dd, time] = d.split(' '); const dt = new Date(dd + 'T12:00');
  return [dt.toLocaleDateString(LOCALE[ui], { weekday: 'short', day: 'numeric', month: 'short' }), time || ''];
}
function renderDates() {
  const n = booking.stay && booking.stay.nights_left;
  $('stay-chip').textContent = Number.isFinite(n) && n > 0 ? t('nights_left')(n) : t('your_stay');
  const [ci, cit] = day(booking.check_in), [co, cot] = day(booking.check_out);
  $('ci').textContent = ci; $('ci-t').textContent = cit; $('co').textContent = co; $('co-t').textContent = cot;
}
let REQ = [], seen = new Set();
async function loadGuest(first) {
  const r = await api('/api/guest' + (first ? '' : '?lang=' + ui));
  if (!r.ok) { blank(t('bad_link')); return; }
  booking = await r.json();
  if (first) { ui = booking.language || ui; applyLang(); }
  if (first && booking.ui_language !== ui) return loadGuest(false);
  REQ = booking.requests || [];
  REQ.forEach(c => c.timeline.forEach(i => seen.add(i.id)));
  $('flat').textContent = booking.flat_name; $('addr').textContent = booking.address; $('s-flat').textContent = booking.flat_name;
  renderDates();
  $('wifi-n').textContent = booking.wifi_ssid; $('wifi-p').textContent = booking.wifi_password;
  renderRequests();
  prewarm(); loadThread(); guestFeed();
}
async function refreshRequests() {
  const r = await api('/api/guest?lang=' + ui); if (!r.ok) return;
  const b = await r.json(); REQ = b.requests || []; renderRequests();
}

// ---------- my requests (live: /ws/guest sends this booking's cases, guest-safe, as they change) ----------
const fmtTime = iso => { try { return new Date(iso).toLocaleTimeString(LOCALE[ui], { hour: '2-digit', minute: '2-digit' }); } catch (e) { return ''; } };
let fresh = new Set(), popped = new Set();
function renderRequests() {
  const open = REQ.filter(c => c.status !== 'resolved');
  $('count').textContent = open.length; $('count').dataset.n = open.length;
  const last = open[0] && open[0].timeline[open[0].timeline.length - 1];
  $('peek').hidden = !open.length;
  if (open.length) { $('peek-t').textContent = t('open_n')(open.length); $('peek-s').textContent = last ? last.text : open[0].title; }
  if (!REQ.length) { $('rqs').innerHTML = `<div class="rq-empty">${esc(t('req_empty'))}</div>`; return; }
  const st = t('st');
  $('rqs').innerHTML = REQ.map(c => {
    const tl = c.timeline.slice().reverse();
    return `<article class="rq ${c.status === 'resolved' ? 'done' : ''}" data-id="${esc(c.id)}">
      <div class="rq-top"><span class="st ${esc(c.status)} ${popped.has(c.id) ? 'pop' : ''}">${esc(st[c.status] || c.status)}</span><span class="eb">${esc(c.id)}</span></div>
      <h3>${esc(c.title)}</h3>
      ${c.status !== 'resolved' && c.steps.length ? `<div class="next">${c.steps.map(s => { const [what, ...when] = String(s.task).split(' · '); return `<div class="next-i"><svg><use href="#i-clock"/></svg><span>${esc(what)}${when.length ? `<span class="when">${esc(when.join(' · '))}</span>` : ''}</span></div>`; }).join('')}</div>` : ''}
      <ol class="tl">${tl.map(i => `<li class="${fresh.has(i.id) ? 'new' : ''} ${i.kind === 'moved' ? 'moved' : ''}"><span class="x">${esc(i.text)}</span><span class="t">${esc(fmtTime(i.at))}</span></li>`).join('')}</ol>
    </article>`;
  }).join('');
  fresh.clear(); popped.clear();
}
function onCase(c) {
  const i = REQ.findIndex(x => x.id === c.id), before = i >= 0 ? REQ[i] : null;
  if (before && before.status !== c.status) popped.add(c.id);
  const added = c.timeline.filter(x => !seen.has(x.id));
  added.forEach(x => { seen.add(x.id); fresh.add(x.id); });
  if (i >= 0) REQ.splice(i, 1);
  REQ.unshift(c);
  renderRequests();
  if (active) added.filter(x => x.card).forEach(confirmCard);
}

// ---------- message thread (third channel: answered by the case worker) ----------
async function loadThread() {
  const ms = await api('/api/messages/' + encodeURIComponent(booking.booking_code)).then(r => r.ok ? r.json() : []);
  $('thread').innerHTML = ''; ms.forEach(m => addMsg(m));
  if (!ms.length) $('thread').innerHTML = `<span class="empty" id="thread-empty" data-i18n="no_messages">${esc(t('no_messages'))}</span>`;
}
function addMsg(m, isNew) {
  document.getElementById('thread-empty')?.remove();
  const d = document.createElement('div'); d.className = 'tm ' + (m.direction === 'in' ? 'in' : 'out') + (isNew ? ' fresh' : '');
  const s = document.createElement('small'); s.textContent = `${m.direction === 'in' ? t('you') : m.sender} · ${(m.sim_at || '').slice(11, 16)}`;
  d.appendChild(s); d.appendChild(document.createTextNode(m.text)); $('thread').appendChild(d);
}
$('msgform').onsubmit = async e => {
  e.preventDefault(); const v = $('msgtext').value.trim(); if (!v) return; $('msgtext').value = '';
  const r = await api('/api/messages/' + encodeURIComponent(booking.booking_code), { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ text: v }) });
  if (!r.ok) { $('msgtext').value = v; const d = (await r.json().catch(() => ({}))).detail; alert(typeof d === 'string' ? d : t('msg_fail')); }
};
// This page's own live feed: the server only ever sends this reservation's messages and cases (guest wording).
let feed = null, feedFor = null;
function guestFeed(force) {
  const key = token + '|' + ui;
  if (feed && feedFor === key && !force) return;
  const old = feed; feed = null; try { old?.close(); } catch (e) {}
  feedFor = key;
  const w = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/guest?t=${encodeURIComponent(token)}&lang=${ui}`);
  w.onopen = () => $('live').classList.remove('off');
  w.onmessage = e => {
    const ev = JSON.parse(e.data);
    if (ev.type === 'message.new' && booking && ev.payload.booking_code === booking.booking_code) addMsg(ev.payload, true);
    else if (ev.type === 'case') onCase(ev.payload);
    else if (ev.type === 'cases.cleared') { REQ = []; renderRequests(); }
  };
  w.onclose = () => { if (feed === w) { feed = null; $('live').classList.add('off'); if (feedFor === key) setTimeout(() => guestFeed(), 2000); } };
  feed = w;
}
$('talk').onclick = () => open('voice');
$('write').onclick = () => open('text');

// ---------- conversation (voice first, text second, same agent) ----------

// Pre-connect: Mia's Live session (with this guest's memory) is opened in the background when the page loads,
// so pressing Talk or Send starts her instantly instead of waiting 7-10 s for the connection.
document.addEventListener('visibilitychange', () => { if (document.visibilityState === 'visible' && !warm && !active && booking) { rewarms = 0; prewarm(); } });
const wsUrl = q => `${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/call?${q}`;
function prewarm() {
  clearTimeout(warmTimer);
  if (active || !booking) return;
  try { warm?.close(); } catch (e) {}
  warmReady = false;
  const w = new WebSocket(wsUrl(new URLSearchParams({ t: token, standby: 1 })));
  w.binaryType = 'arraybuffer';
  w.onmessage = e => {
    if (w !== ws) { if (typeof e.data === 'string') { const ev = JSON.parse(e.data); if (ev.type === 'status' && ev.state === 'ready') warmReady = true; } return; }
    typeof e.data === 'string' ? onEvent(JSON.parse(e.data)) : play(e.data);
  };
  // Re-warm only while the page is visible, and a few times without the guest doing anything (each is a paid session).
  w.onclose = () => { if (w === ws) finish(); else if (w === warm) { warm = null; warmReady = false; if (!active && document.visibilityState === 'visible' && ++rewarms <= 5) warmTimer = setTimeout(prewarm, 3000); } };
  warm = w;
}
function setState(s, label) {
  orbState = s;
  $('st').textContent = label !== undefined ? label : ({ connecting: t('s_connecting'), listening: t('s_listening'), speaking: t('s_speaking'),
    thinking: t('s_thinking'), text: t('s_here'), ended: t('s_ended') }[s] || '');
}
function open(m, opening) {
  mode = m; active = true; rewarms = 0; $('convo').innerHTML = ''; $('sheet').classList.remove('long'); bubble = {}; shownCards = new Set();
  const sh = $('sheet'); sh.hidden = false; sh.classList.remove('in'); void sh.offsetWidth; sh.classList.add('in');
  document.body.style.overflow = 'hidden';
  startedAt = Date.now(); clearInterval(timerT); tick(); timerT = setInterval(tick, 1000);
  setMode(m); startOrb();
  if (warm && warmReady && warm.readyState === 1) {
    ws = warm; warm = null;
    ws.send(JSON.stringify({ type: 'start', mode: m, opening: opening || '' }));
    setState(m === 'voice' ? 'listening' : 'text');
  } else {
    try { warm?.close(); } catch (e) {} warm = null;
    setState('connecting');
    ws = new WebSocket(wsUrl(new URLSearchParams({ t: token, mode: m, opening: opening || '' })));
    ws.binaryType = 'arraybuffer';
    ws.onmessage = e => typeof e.data === 'string' ? onEvent(JSON.parse(e.data)) : play(e.data);
    ws.onclose = () => finish();
  }
  if (m === 'voice') { ensurePlayback(); startMic().catch(() => { line('sys', t('mic_off')); setMode('text'); }); }
}
function tick() { const s = Math.floor((Date.now() - startedAt) / 1000); $('timer').textContent = `${String(Math.floor(s / 60)).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`; }
function setMode(m) {
  mode = m;
  $('typebar').hidden = m === 'voice';
  $('sheet').classList.toggle('text', m === 'text');
  $('switch').querySelector('use').setAttribute('href', m === 'voice' ? '#i-keys' : '#i-mic');
  $('switch-l').textContent = m === 'voice' ? t('type') : t('talk_s');
  if (m === 'text') { stopMic(); stopPlayback(); if (orbState !== 'connecting') setState('text'); setTimeout(() => $('msg').focus(), 60); }
  else if (orbState === 'text') setState('listening');
}
$('switch').onclick = () => { if (mode === 'voice') setMode('text'); else { setMode('voice'); ensurePlayback(); startMic().catch(() => setMode('text')); } };
$('end').onclick = () => { try { ws?.send(JSON.stringify({ type: 'hangup' })); } catch (e) {} ws?.close(); };
$('typebar').onsubmit = e => {
  e.preventDefault(); const v = $('msg').value.trim(); if (!v || ws?.readyState !== 1) return;
  ws.send(JSON.stringify({ type: 'text', text: v })); $('msg').value = '';
};

let aec = null;
function ensurePlayback() {
  if (!playCtx || playCtx.state === 'closed') {
    playCtx = new AudioContext({ sampleRate: 24000 }); analyser = playCtx.createAnalyser(); analyser.fftSize = 512;
    playAt = 0;
    const ctx = playCtx;
    analyser.connect(ctx.destination);  // until the echo-cancelled route is up
    ArbioAEC.create(ctx).then(out => {
      if (!out || ctx !== playCtx) { out?.close(); return; }
      aec = out; analyser.disconnect(); analyser.connect(aec.node);   // full duplex on speakers
    });
  }
}
async function startMic() {
  micStream = await navigator.mediaDevices.getUserMedia({ audio: { echoCancellation: true, noiseSuppression: true, channelCount: 1 } });
  micCtx = new AudioContext();
  const worklet = `class Cap extends AudioWorkletProcessor { process(i) { if (i[0][0]) this.port.postMessage(i[0][0].slice(0)); return true; } } registerProcessor('cap', Cap);`;
  await micCtx.audioWorklet.addModule(URL.createObjectURL(new Blob([worklet], { type: 'application/javascript' })));
  const node = new AudioWorkletNode(micCtx, 'cap'); micCtx.createMediaStreamSource(micStream).connect(node);
  const ratio = micCtx.sampleRate / 16000; let pending = [], pos = 0;
  node.port.onmessage = ({ data }) => {
    let sum = 0; for (let i = 0; i < data.length; i++) sum += data[i] * data[i];
    micLevel = Math.max(micLevel * 0.82, Math.min(1, Math.sqrt(sum / data.length) * 9));
    for (; pos < data.length; pos += ratio) pending.push(data[Math.floor(pos)]);
    pos -= data.length;
    if (pending.length >= 1600 && ws?.readyState === 1 && mode === 'voice') {
      const speaking = !aec && playCtx && playCtx.currentTime < playAt + 0.4;   // echo guard only without echo cancellation
      const pcm = new Int16Array(pending.length);
      if (!speaking) pending.forEach((v, i) => pcm[i] = Math.max(-1, Math.min(1, v)) * 0x7fff);
      ws.send(pcm.buffer); pending = [];
    } else if (pending.length >= 1600) pending = [];
  };
}
function stopMic() { micStream?.getTracks().forEach(tr => tr.stop()); micCtx?.close(); micCtx = null; micStream = null; micLevel = 0; }
function play(buf) {
  if (mode !== 'voice' || !playCtx) return;
  const pcm = new Int16Array(buf), f = new Float32Array(pcm.length);
  for (let i = 0; i < pcm.length; i++) f[i] = pcm[i] / 0x8000;
  const b = playCtx.createBuffer(1, f.length, audioRate); b.copyToChannel(f, 0);
  const s = playCtx.createBufferSource(); s.buffer = b; s.connect(analyser);
  playAt = Math.max(playAt, playCtx.currentTime + 0.03); s.start(playAt); playAt += b.duration;
  sources.push(s); s.onended = () => sources = sources.filter(x => x !== s);
}
let audioRate = 24000;   // the server announces changes (audio_rate event) so pitch never shifts
function stopPlayback() { sources.forEach(s => { try { s.stop(); } catch (e) {} }); sources = []; playAt = 0; }

// ---------- the orb: Mia's voice (lime, alive), the guest's voice (rings), thinking (orbiting arc) ----------
let orbRaf = null, energy = 0, ring = 0, spin = 0;
function startOrb() { if (!orbRaf) orbRaf = requestAnimationFrame(drawOrb); }
function drawOrb(ts) {
  orbRaf = null; if ($('sheet').hidden) return;
  const cv = $('orb'), dpr = Math.min(2, window.devicePixelRatio || 1), W = cv.clientWidth, H = cv.clientHeight;
  if (cv.width !== W * dpr || cv.height !== H * dpr) { cv.width = W * dpr; cv.height = H * dpr; }
  const g = cv.getContext('2d'); g.setTransform(dpr, 0, 0, dpr, 0, 0); g.clearRect(0, 0, W, H);
  if (analyser && playCtx && playCtx.state === 'running') {
    const buf = new Uint8Array(analyser.fftSize); analyser.getByteTimeDomainData(buf);
    let s = 0; for (let i = 0; i < buf.length; i++) { const v = (buf[i] - 128) / 128; s += v * v; }
    outLevel = Math.max(outLevel * 0.86, Math.min(1, Math.sqrt(s / buf.length) * 5));
  } else outLevel *= 0.9;
  const miaTalking = outLevel > 0.04 && mode === 'voice';
  if (miaTalking && orbState !== 'speaking' && orbState !== 'ended') setState('speaking');
  else if (!miaTalking && orbState === 'speaking') setState(Date.now() < thinkingUntil ? 'thinking' : 'listening');
  const think = orbState === 'thinking' || orbState === 'connecting';
  const time = ts / 1000;
  energy += ((miaTalking ? 0.35 + outLevel * 0.9 : 0.06) - energy) * 0.12;
  ring += ((orbState === 'listening' ? micLevel : 0) - ring) * 0.25;
  const cx = W / 2, cy = H / 2;
  const base = Math.min(W, H) * (mode === 'text' ? 0.3 : 0.29);
  const R = base * (1 + 0.04 * Math.sin(time * 1.3) + energy * 0.16) * (orbState === 'ended' ? 0.8 : 1);
  // guest's voice: thin rings that open up with the microphone level
  for (let k = 0; k < 3; k++) {
    const r = Math.min(Math.min(W, H) / 2 - 2, R * (1.16 + k * 0.17 + ring * (0.35 + k * 0.2)));
    g.beginPath(); g.arc(cx, cy, r, 0, Math.PI * 2);
    g.strokeStyle = `rgba(221,242,153,${(0.22 - k * 0.06) * (0.35 + ring * 1.6)})`; g.lineWidth = 1; g.stroke();
  }
  // Mia: a living lime body, deformed by her voice
  g.beginPath();
  const N = 120;
  for (let i = 0; i <= N; i++) {
    const a = i / N * Math.PI * 2;
    const d = Math.sin(a * 3 + time * 1.7) * 0.5 + Math.sin(a * 5 - time * 2.3) * 0.32 + Math.sin(a * 2 + time * 0.9) * 0.4;
    const r = R * (1 + d * (0.018 + energy * 0.11));
    const x = cx + Math.cos(a) * r, y = cy + Math.sin(a) * r;
    i ? g.lineTo(x, y) : g.moveTo(x, y);
  }
  g.closePath();
  g.fillStyle = orbState === 'ended' ? '#2c2c2c' : (think ? 'rgba(221,242,153,.82)' : '#ddf299'); g.fill();
  // thinking: a short arc travelling around
  if (think) {
    spin += 0.045;
    g.beginPath(); g.arc(cx, cy, R * 1.28, spin, spin + 0.9); g.strokeStyle = '#ddf299'; g.lineWidth = 2; g.lineCap = 'round'; g.stroke();
  }
  orbRaf = requestAnimationFrame(drawOrb);
}

// ---------- conversation lines and confirmation cards ----------
$('stage').addEventListener('transitionend', () => { const c = $('convo'); c.scrollTop = c.scrollHeight; });
function scrollDown() {
  const c = $('convo');
  // A long conversation: the orb steps back (smaller), it never sits under the captions.
  if (c.scrollHeight > c.clientHeight + 8) $('sheet').classList.add('long');
  requestAnimationFrame(() => c.scrollTo({ top: c.scrollHeight, behavior: 'smooth' }));
}
function line(kind, text) {
  if (kind !== 'sys') document.querySelectorAll('#convo .ln.' + kind + '.now').forEach(x => x.classList.remove('now'));
  const d = document.createElement('div'); d.className = 'ln ' + kind + (kind !== 'sys' ? ' now' : ''); d.textContent = text;
  $('convo').appendChild(d); scrollDown(); return d;
}
function stream(role, text, final) {
  if (final) { if (text && !bubble[role]) line(role, text); bubble[role] = null; return; }
  text = text.replace(/<[^>]*>|\{[^}]*\}/g, ''); if (!text.trim() && !bubble[role]) return;
  if (!bubble[role]) bubble[role] = line(role, '');
  bubble[role].textContent += text; scrollDown();
}
const cap1 = s => String(s || '').charAt(0).toUpperCase() + String(s || '').slice(1);
function confirmCard(item) {
  if (shownCards.has(item.id) || !item.card) return;
  if (item.kind === 'handoff' && shownCards.has('handoff')) return;
  shownCards.add(item.id);
  const c = item.card, d = document.createElement('div');
  if (item.kind === 'handoff') {
    shownCards.add('handoff'); d.className = 'ok-card person';
    const name = (c.label.match(/^\S+/) || [''])[0];
    d.innerHTML = `<span class="eb2">${esc(t('colleague'))}</span><b>${esc(c.label)}</b><span class="v">${esc(name.slice(0, 1))}</span><span class="d">${esc(c.detail)}</span>`;
  } else {
    const moved = item.kind === 'moved';   // a booked visit got a new time: said as a change, never as "confirmed"
    d.className = 'ok-card' + (moved ? ' changed' : '');
    d.innerHTML = `<span class="eb2">${moved ? '' : '<svg><use href="#i-check"/></svg>'}${esc(t(moved ? 'changed' : 'confirmed'))}</span><b>${esc(c.label)}</b><span class="v">${esc(c.value)}</span><span class="d">${esc(cap1(c.detail))}</span>`;
  }
  $('convo').appendChild(d); scrollDown();
}
const TOOL_KEY = { get_flat_details: 'apartment', check_wider_problem: 'apartment', lookup_booking: 'apartment', recall: 'apartment', get_guest_history: 'apartment',
  web_search: 'search', check_case_patterns: 'search', check_calendar: 'calendar', check_stay_change: 'calendar', check_service: 'calendar',
  find_alternative_flats: 'alt', book_stay_change: 'booking', book_service: 'booking', cancel_service: 'booking',
  create_or_update_ticket: 'team', assign_team_task: 'team', contact: 'team', transfer_to_human: 'team',
  run_flat_action: 'working', send_access_instructions: 'sending' };
function onEvent(ev) {
  switch (ev.type) {
    case 'status':
      if (ev.state === 'reconnecting') setState('connecting', t('s_reconnecting'));
      if (ev.state === 'retrying') setState('connecting');
      if (ev.state === 'reconnected' || ev.state === 'live') setState(mode === 'voice' ? 'listening' : 'text');
      break;
    case 'transcript':
      if (ev.lang && ev.lang !== ui && T[ev.lang] && ev.role === 'agent') setLang(ev.lang);
      if (ev.role === 'guest' && mode === 'text' && !ev.final) break;
      stream(ev.role, ev.text, ev.final);
      if (ev.role === 'agent' && mode === 'text' && orbState === 'thinking') setState('text');
      break;
    case 'audio_rate': audioRate = ev.rate || 24000; break;
    case 'interrupted': stopPlayback(); bubble.agent = null; break;
    case 'ignored': { const g = [...document.querySelectorAll('#convo .ln.guest')].pop(); if (g) g.remove(); bubble.guest = null; break; }
    case 'tool': {
      const key = TOOL_KEY[ev.name] || 'working'; thinkingUntil = Date.now() + 2500;
      setState('thinking', t('tools')[key] || t('s_thinking'));
      setTimeout(() => { if (orbState === 'thinking' && Date.now() >= thinkingUntil) setState(mode === 'voice' ? 'listening' : 'text'); }, 2600);
      break;
    }
    case 'ticket': break;   // the live case arrives on the guest feed, with confirmation cards (onCase)
    case 'handoff': {
      const name = String(ev.agent || '').split(' (')[0].split(' ')[0];
      confirmCard({ id: 'handoff-call', kind: 'handoff', card: { label: name, detail: `${ev.ticket?.id || ''}` } });
      const card = [...document.querySelectorAll('.ok-card.person')].pop();
      if (card) { card.querySelector('b').textContent = t('s_handoff').replace('{n}', name); }
      setState('thinking', t('s_handoff').replace('{n}', name)); break;
    }
    case 'security': break;   // flags are for staff, not shown to the guest
    case 'ended':
      if (ev.reason) line('sys', t('ended_by_mia'));
    // falls through
    case 'transferred': {
      const done = () => { if (playCtx && playCtx.state !== 'closed' && playCtx.currentTime < playAt + 0.3) return setTimeout(done, 200); ws?.close(); };
      done(); break;
    }
    case 'error': line('sys', ev.message && /busy|too many|ref /i.test(ev.message) ? ev.message : t('error')); break;
  }
}
function finish() {
  stopMic();
  const pc = playCtx; playCtx = null; analyser = null; const oldAec = aec; aec = null;
  setTimeout(() => oldAec?.close(), Math.max(300, (playAt - (pc?.currentTime || 0)) * 1000 + 300));
  setTimeout(() => pc?.close(), Math.max(300, (playAt - (pc?.currentTime || 0)) * 1000 + 300));
  setState('ended'); clearInterval(timerT);
  const hadCards = shownCards.size > 0;
  ws = null; active = false;
  setTimeout(() => { $('sheet').hidden = true; document.body.style.overflow = ''; if (hadCards) show('req'); refreshRequests(); prewarm(); }, 2200);
}
document.addEventListener('keydown', e => { if (e.key === 'Escape' && !$('sheet').hidden) $('end').click(); });
