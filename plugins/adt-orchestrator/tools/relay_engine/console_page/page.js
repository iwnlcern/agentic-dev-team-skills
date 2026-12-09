'use strict';

const root = document.getElementById('console');
const notice = element('div');
const view = element('div');
const allowsPanel = element('section', undefined, 'allows');
allowsPanel.setAttribute('aria-labelledby', 'allowed-always-heading');
root.append(notice, view, allowsPanel);

const state = {
  csrf: null,
  signedOut: false,
  lost: false,
  sessionRechecked: false,
  scope: 'machine',
  itemId: null,
  snapshot: null,
  loading: false,
  sending: false,
  draft: '',
  message: '',
  request: 0,
};
const allows = { listing: null, failed: false, confirm: null, message: '', read: 0, readPending: true };
let allowsKey = '';
let viewKey = '';
let noticeKey = '';
let activeRead = null;
let projectNamesCsrf = null;

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function button(text, action, className) {
  const node = element('button', text, className);
  node.type = 'button';
  node.addEventListener('click', action);
  return node;
}

async function request(path, options) {
  let response, body;
  try {
    response = await fetch(path, {
      credentials: 'same-origin', cache: 'no-store', signal: AbortSignal.timeout(12_000), ...options,
    });
    body = await response.json();
  } catch {
    throw { kind: 'network' };
  }
  if (response.status === 403 && body?.error === 'refused') {
    throw { kind: 'refused', status: 403, error: body.error };
  }
  if (!response.ok || body?.error) {
    throw { kind: 'typed', status: response.status, error: body?.error };
  }
  return body;
}

const api = {
  async read(operation, args = {}) {
    const query = Object.entries(args).map(([key, value]) => {
      // The listener accepts literal ASCII query atoms, without decoding aliases.
      if (typeof value !== 'string' || !/^[A-Za-z0-9_.:~-]+$/.test(value)) {
        throw { kind: 'typed', error: { message: 'The selected question or project has an invalid identifier.' } };
      }
      return key + '=' + value;
    }).join('&');
    return (await request('/api/read/' + operation + (query ? '?' + query : ''))).result;
  },
  async act(operation, args) {
    if (!state.csrf || state.signedOut || state.lost) return;
    const body = await request('/api/op/' + operation, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-ADT-CSRF': state.csrf },
      body: JSON.stringify(args),
    });
    return body.result;
  },
};

function clearProjectNames() {
  projectNamesCsrf = null;
  if (state.snapshot?.projectNames) state.snapshot = { ...state.snapshot, projectNames: null };
}

async function session(launch) {
  const options = launch ? {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ launch }),
  } : undefined;
  const result = await request('/api/session', options);
  if (typeof result?.csrf_token !== 'string' || !result.csrf_token) throw { kind: 'network' };
  if (projectNamesCsrf !== result.csrf_token) clearProjectNames();
  state.csrf = result.csrf_token;
}

function signOut() {
  clearRevoke();
  allows.listing = null;
  allows.failed = false;
  allows.message = '';
  ++allows.read;
  state.csrf = null;
  state.signedOut = true;
  state.snapshot = null;
  projectNamesCsrf = null;
  state.draft = '';
  state.message = '';
  state.lost = false;
  poll.stop();
  render();
}

async function recheckSession() {
  if (state.sessionRechecked) return false;
  state.sessionRechecked = true;
  state.csrf = null;
  try {
    await session();
    return true;
  } catch (failure) {
    if (failure.kind === 'refused' || failure.kind === 'typed') signOut();
    return false;
  }
}

function formatTime(value, form) {
  let date;
  if (form === 'ms' && /^(?:0|[1-9][0-9]{0,14})$/.test(value)) {
    date = new Date(Number(value));
  } else if (form === 'stop' && /^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z$/.test(value)) {
    date = new Date(value);
    if (Number.isNaN(date.getTime()) || date.toISOString() !== value.replace('Z', '.000Z')) return value;
  } else {
    return value;
  }
  return localTime(date) ?? value;
}

function localTime(date) {
  if (Number.isNaN(date.getTime())) return null;
  const pad = number => String(number).padStart(2, '0');
  return String(date.getFullYear()).padStart(4, '0') + '-' + pad(date.getMonth() + 1) +
    '-' + pad(date.getDate()) + ' ' + pad(date.getHours()) + ':' + pad(date.getMinutes());
}

function parsed(value) {
  try {
    return JSON.parse(value);
  } catch {
    return null;
  }
}

function pinTime(value) {
  const fallback = JSON.stringify(value);
  if (Number.isInteger(value) && value >= 0 && value <= 253370764799999) {
    return localTime(new Date(value)) ?? fallback;
  }
  if (typeof value !== 'string') return fallback;
  const parts = /^([0-9]{4})-([0-9]{2})-([0-9]{2})T([0-9]{2}):([0-9]{2}):([0-9]{2})(\.[0-9]+)?(Z|([+-])([0-9]{2}):([0-9]{2}))$/.exec(value);
  if (!parts || parts[0] !== value) return fallback;
  const [year, month, day, hour, minute, second] = parts.slice(1, 7).map(Number);
  const offsetHour = Number(parts[10] ?? 0);
  const offsetMinute = Number(parts[11] ?? 0);
  const leap = year % 4 === 0 && (year % 100 !== 0 || year % 400 === 0);
  const days = [31, leap ? 29 : 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31];
  if (year < 1 || month < 1 || month > 12 || day < 1 || day > days[month - 1] ||
      hour > 23 || minute > 59 || second > 59 || offsetHour > 23 || offsetMinute > 59) {
    return fallback;
  }
  const date = new Date(0);
  date.setUTCFullYear(year, month - 1, day);
  date.setUTCHours(hour, minute, second, 0);
  const offset = (offsetHour * 60 + offsetMinute) * (parts[9] === '-' ? -1 : 1);
  date.setTime(date.getTime() - offset * 60_000);
  const utcYear = date.getUTCFullYear();
  return utcYear >= 2 && utcYear <= 9998 ? localTime(date) ?? fallback : fallback;
}

const projectToken = ['<project>', 'project'];
const timeToken = ['<time>', 'at'];
const fromToken = ['<from>', 'from'];
const toToken = ['<to>', 'to'];
const tokensBySubkind = new Map([
  ...['settlement_finished', 'settlement_undone', 'seat_registered', 'seat_replaced', 'seat_stood_down']
    .map(kind => [kind, [projectToken]]),
  ...['seat_unseated', 'engine_stopped', 'engine_started', 'engine_restart_requested']
    .map(kind => [kind, [timeToken]]),
  ['project_stopped', [projectToken, timeToken]],
  ['project_started', [projectToken, timeToken]],
  ['engine_was_down', [['<time>', 'started_at'], ['<time>', 'ended_at']]],
  ['engine_updated', [fromToken, toToken, timeToken]],
  ['engine_update_failed', [fromToken, toToken, fromToken, timeToken]],
]);

function displaySentence(sentence, subkind, pins, projectName) {
  let rest = sentence;
  let rendered = '';
  for (const [token, pin] of tokensBySubkind.get(subkind) ?? []) {
    const index = rest.indexOf(token);
    if (index === -1) break;
    let replacement;
    if (token === '<project>') replacement = projectName;
    else if (token === '<time>' && pins && Object.hasOwn(pins, pin)) replacement = pinTime(pins[pin]);
    else if (typeof pins?.[pin] === 'string') replacement = pins[pin];
    rendered += rest.slice(0, index) + (replacement ?? token);
    rest = rest.slice(index + token.length);
  }
  return rendered + rest;
}

function messageLines(item, projectName) {
  const texts = parsed(item.texts);
  const fallback = [item.texts ?? ''];
  if (!texts || typeof texts !== 'object' || Array.isArray(texts)) return fallback;
  if (item.kind === 'question') {
    return typeof texts.subject === 'string' && typeof texts.body === 'string'
      ? [texts.subject, texts.body] : fallback;
  }
  let first = item.popup_text;
  if (typeof first !== 'string') {
    if (typeof texts.sentence !== 'string') return fallback;
    first = displaySentence(texts.sentence, item.subkind, parsed(item.pins), projectName);
  }
  const lines = [first];
  if (typeof texts.subject === 'string') lines.push('Subject: ' + texts.subject);
  if (typeof texts.caused_by === 'string') lines.push('Caused by: ' + texts.caused_by);
  return lines;
}

function errorText(error) {
  const fields = [error?.code, error?.message ?? error?.text, error?.cause?.kind];
  return fields.filter(value => typeof value === 'string' && value).join(' · ') ||
    'The engine could not complete the request.';
}

function canAct() {
  return Boolean(state.csrf && !state.lost && !state.loading && !state.sending);
}

function copyButton(label, text) {
  const copy = button(label, async () => {
    try {
      await navigator.clipboard.writeText(text);
      copy.textContent = 'Copied';
    } catch {
      copy.textContent = 'Copy unavailable';
    }
  });
  return copy;
}

function commandLine(text, command, suffix = '') {
  const line = element('p', undefined, 'status warning');
  line.setAttribute('role', 'status');
  line.append(text, element('code', command), suffix, copyButton('Copy command', command));
  return line;
}

function renderNotice() {
  const key = JSON.stringify([state.signedOut, state.lost, Boolean(state.itemId), state.message]);
  if (noticeKey === key) return;
  noticeKey = key;
  notice.replaceChildren();
  if (state.signedOut) {
    notice.append(commandLine('This page is not signed in. To open it, run ', 'adt console open', ' in a terminal.'));
  } else if (state.lost) {
    const target = state.itemId ? 'page' : 'list';
    notice.append(commandLine('Cannot reach the engine, so this ' + target + ' may be out of date. Run ', 'adt engine status', '.'));
  }
  if (state.message) {
    const line = element('p', state.message, 'status warning');
    line.setAttribute('role', 'status');
    notice.append(line);
  }
}

const kinds = new Map([
  ['question', 'Question'],
  ['cross_project_permission', 'Cross-project permission'],
  ['merge_go_ahead', 'Merge go-ahead'],
  ['verification_held', 'Verification held'],
  ['notice', 'Notice'],
]);

function kindName(item) {
  return kinds.get(item.kind) ?? 'Queue item';
}

function projectLabel(id, names) {
  return typeof id === 'string' && names && Object.hasOwn(names, id) ? names[id] : id;
}

function metadata(item, names) {
  const parts = [element('span', kindName(item), 'kind'),
    element('span', projectLabel(item.project_id, names) ?? 'all projects')];
  const asker = item.actor_address ?? item.answer_to;
  if (asker) parts.push(element('span', 'from ' + asker));
  parts.push(element('time', formatTime(item.raised_at_ms, 'ms')));
  const line = element('p', undefined, 'meta');
  line.append(...parts);
  return line;
}

function listView(snapshot) {
  const section = element('section');
  const toolbar = element('div', undefined, 'toolbar');
  const heading = element('h1', 'Waiting for you · ' + snapshot.items.length);
  const select = element('select');
  select.id = 'queue-project';
  const label = element('label', 'Project');
  label.htmlFor = select.id;
  const names = snapshot.projectNames;
  const scopes = [['machine', 'All projects'], ...snapshot.projects.map(id => [id, projectLabel(id, names)])];
  for (const [scope, name] of scopes) {
    const option = element('option', name);
    option.value = scope;
    select.append(option);
  }
  select.value = state.scope;
  select.addEventListener('change', () => {
    if (canAct()) views.show('list', { scope: select.value });
  });
  toolbar.append(heading, label, select);
  if (snapshot.items.some(item => item.kind === 'notice') && isQueueInteger(snapshot.noticeBound)) {
    toolbar.append(button('Dismiss all notices', () => dismissNotices(snapshot.scope, snapshot.noticeBound)));
  }
  section.append(toolbar);
  if (snapshot.items.length === 0) section.append(element('p', 'No pending items.'));
  for (const item of snapshot.items) {
    const lines = messageLines(item, projectLabel(item.project_id, names));
    const row = element('article', undefined, 'queue-item');
    const title = lines[0] || kindName(item);
    row.append(metadata(item, names), element('h2', title), element('p', lines.slice(1).join('\n'), 'message'));
    if (item.kind === 'notice') {
      const actions = element('div', undefined, 'actions');
      actions.append(
        button('Open', () => actOnNotice(item, true), 'primary'),
        button('Dismiss', () => actOnNotice(item, false)),
      );
      row.append(actions);
    } else {
      const canReply = item.kind === 'question' && Boolean(item.answer_to);
      const open = button(canReply ? 'Answer' : 'Open', () => {
        if (canAct()) views.show('item', { itemId: item.item_id });
      }, canReply ? 'primary' : undefined);
      open.setAttribute('aria-label', open.textContent + ': ' + title);
      row.append(open);
    }
    section.append(row);
  }
  return section;
}

function answerForm(item) {
  const form = element('form');
  const choices = parsed(item.choices);
  if (Array.isArray(choices) && choices.some(choice => typeof choice === 'string' && choice)) {
    const offered = element('div', undefined, 'actions choices');
    for (const choice of choices) {
      if (typeof choice === 'string' && choice) {
        offered.append(button(choice, () => sendAnswer({ choice }, item)));
      }
    }
    form.append(element('p', 'Its suggested answers'), offered);
  }
  const label = element('label', 'Your answer');
  label.htmlFor = 'answer-text';
  const textarea = element('textarea');
  textarea.id = 'answer-text';
  textarea.value = state.draft;
  textarea.required = true;
  textarea.addEventListener('input', () => { state.draft = textarea.value; });
  const submit = element('button', 'Send answer', 'primary');
  submit.type = 'submit';
  form.addEventListener('submit', event => {
    event.preventDefault();
    if (textarea.value.trim()) sendAnswer({ text: textarea.value }, item);
  });
  const actions = element('div', undefined, 'actions');
  actions.append(submit, element('span', 'It goes to ' + item.answer_to + ' as your reply.', 'hint'));
  form.append(label, textarea, actions);
  return form;
}

function answerStatus(item) {
  if (item.state === 'applying') return 'Your answer is recorded and being delivered.';
  if (item.state === 'resolved') return 'Answer delivered.';
  const outcome = parsed(item.outcome);
  const reason = outcome?.code ?? item.job?.last_reason;
  const detail = reason ? ' ' + reason : '';
  if (item.state === 'refused') return 'Answer delivery refused.' + detail;
  if (item.state === 'faulted') return 'Answer delivery faulted.' + detail;
  return '';
}

const goAheadStates = new Set(['pending', 'objected', 'approved']);
const waiverLimit = 'a browser extension with access to the v3 web page could do anything on it in your name, including the two waiver answers. use a browser profile without extensions for the v3 page.';

function authorityPins(item) {
  const pins = parsed(item.pins);
  if (item.kind === 'merge_go_ahead' && pins &&
      ['repository_id', 'head', 'target_branch', 'claim_id'].every(
        name => typeof pins[name] === 'string' && pins[name]) &&
      Number.isSafeInteger(pins.pr) && pins.pr >= 0 && pins.pr < 10 ** 15 &&
      goAheadStates.has(pins.verification_state) &&
      Array.isArray(pins.blocking_findings) &&
      pins.blocking_findings.every(id => typeof id === 'string' && id) &&
      (pins.reviewer === 'assigned' || pins.reviewer === 'absent')) return pins;
  if (item.kind === 'verification_held' && pins &&
      typeof pins.claim_relay_id === 'string' && pins.claim_relay_id &&
      (pins.claim_kind === 'design' || pins.claim_kind === 'plan') &&
      (pins.expected_request_relay_id === null ||
        (typeof pins.expected_request_relay_id === 'string' && pins.expected_request_relay_id)))
    return pins;
  return null;
}

function waiverWait(raisedAtMs) {
  if (!/^(?:0|[1-9][0-9]{0,14})$/.test(raisedAtMs)) return 'Unavailable';
  // The verification has already waited 15 minutes when the queue item is raised.
  const elapsedMinutes = Math.floor(Math.max(0, Date.now() - Number(raisedAtMs)) / 60000);
  const totalMinutes = 15 + elapsedMinutes;
  const hours = Math.floor(totalMinutes / 60);
  const minutes = totalMinutes % 60;
  const minuteText = minutes + (minutes === 1 ? ' minute' : ' minutes');
  const hourText = hours + (hours === 1 ? ' hour' : ' hours');
  return 'At least ' + (hours ? hourText + (minutes ? ' ' + minuteText : '') : minuteText);
}

function authorityRecord(rows) {
  const list = element('dl', undefined, 'authority-record');
  for (const [label, text] of rows) list.append(element('dt', label), element('dd', text));
  return list;
}

function waiverAction(item, label, choice, description) {
  const group = element('div', undefined, 'waiver-action');
  group.append(element('p', description));
  const title = element('label', 'Why, optional');
  const reason = element('textarea');
  reason.id = 'answer-text';
  reason.value = state.draft;
  reason.addEventListener('input', () => { state.draft = reason.value; });
  title.htmlFor = reason.id;
  group.append(title, reason, button(label, () => {
    const text = reason.value;
    sendAnswer(text.trim() ? { choice, text } : { choice }, item);
  }, 'waiver-button'), element('p', waiverLimit, 'hint'));
  return group;
}

function authorityDetail(item) {
  const content = element('div', undefined, 'authority-answer');
  const pins = authorityPins(item);
  if (!pins) {
    content.append(element('p', 'This item does not have a complete record. No answer can be sent.', 'hint'));
    return content;
  }
  if (item.kind === 'merge_go_ahead') {
    content.append(authorityRecord([
      ['Repository', pins.repository_id], ['Pull request', String(pins.pr)], ['Head', pins.head],
      ['Target', pins.target_branch], ['Claim', pins.claim_id],
    ]), element('p', 'Verification state: ' + pins.verification_state));
    content.append(element('h2', 'Open blocking findings'));
    const findings = element('ul', undefined, 'authority-findings');
    findings.setAttribute('aria-label', 'Open blocking findings');
    for (const id of pins.blocking_findings) findings.append(element('li', id));
    if (pins.blocking_findings.length) content.append(findings);
    else content.append(element('p', 'No open blocking findings.'));
    if (item.state === 'pending') {
      if (pins.reviewer === 'assigned') {
        const normal = element('div', undefined, 'go-ahead-action');
        normal.append(element('p', "This go-ahead waits for the reviewer's check of the head shown."),
          button('Go ahead', () => sendAnswer({ choice: 'go_ahead' }, item), 'primary'));
        content.append(normal);
      }
      content.append(waiverAction(item, 'Go ahead without review', 'go_ahead_without_review',
        'This records your go-ahead without waiting for a review of the head shown.'));
    }
  } else {
    const reviewer = pins.expected_request_relay_id === null ? 'no reviewer' :
      (typeof item.actor_address === 'string' && item.actor_address || 'reviewer unavailable');
    const record = authorityRecord([
      ['Claim', pins.claim_relay_id], ['Kind', pins.claim_kind], ['Reviewer', reviewer],
      ['Wait', waiverWait(item.raised_at_ms)],
    ]);
    record.lastElementChild.dataset.waiverWait = '';
    content.append(record, element('p', 'No verification result yet.'));
    if (item.state === 'pending') content.append(waiverAction(item, 'Waive this one verification', 'waive',
      'Work can continue without this verification. The waiver is recorded as yours.'));
  }
  return content;
}

function authorityAnswerStatus(item) {
  if (item.state === 'applying') return 'Your answer is recorded and is being applied.';
  if (item.state === 'resolved') return 'Your answer was applied.';
  const outcome = parsed(item.outcome);
  if (item.state === 'superseded') {
    const reason = outcome?.stale_pin;
    return 'Your answer no longer applies.' + (typeof reason === 'string' ? ' ' + reason : '');
  }
  if (item.state === 'refused') {
    return 'The engine refused your answer.' + (typeof outcome?.code === 'string' ? ' ' + outcome.code : '');
  }
  if (item.state === 'faulted') return 'The engine could not apply your answer.';
  return '';
}

const hostNames = new Map([
  ['codex', 'Codex'],
  ['claude-code', 'Claude Code'],
  ['frank', 'frank'],
  ['other', 'their host'],
]);

function hostNoticeDetail(item, sentence) {
  if (item.kind !== 'notice' || item.subkind !== 'host_unavailable') return null;
  const host = hostNames.get(parsed(item.condition_key)?.host);
  if (!host) return null;

  const parts = [
    element('h1', "Agents on " + host + " can't be told when a relay arrives"),
    element('p', sentence, 'message'),
    element('h2', 'Listed when raised'),
  ];
  const pins = parsed(item.pins);
  const names = parsed(item.fields)?.project_names;
  const list = element('ul');
  if (Array.isArray(pins?.seats) && names && typeof names === 'object' && !Array.isArray(names)) {
    for (const seat of pins.seats) {
      const project = seat?.project_id;
      if (typeof project !== 'string' || !Object.hasOwn(names, project) ||
          typeof names[project] !== 'string' || !names[project]) continue;
      const address = seat.seat_address;
      if (address !== null && typeof address !== 'string') continue;
      list.append(element('li', names[project] + ': ' + (address ?? 'an agent with no address yet')));
    }
  }
  if (list.children.length) parts.push(list);
  if (Number.isSafeInteger(pins?.count) && pins.count > list.children.length) {
    parts.push(element('p', 'and ' + (pins.count - list.children.length) + ' more'));
  }
  return parts;
}

function detailView({ item, events, projectNames }) {
  const section = element('section', undefined, 'detail');
  const back = button('Back to the list', () => {
    if (canAct()) views.show('list');
  }, 'back');
  const lines = messageLines(item, projectLabel(item.project_id, projectNames));
  section.append(back);
  if (item.kind === 'notice' && events.some(event => event.event_kind === 'opened')) {
    const status = element('p', 'Opened: this notice is cleared from the list. It stays in the history.', 'status');
    status.setAttribute('role', 'status');
    section.append(status);
  }
  const hostDetail = hostNoticeDetail(item, lines[0]);
  section.append(metadata(item, projectNames), ...(hostDetail ?? [
    element('h1', lines[0] || kindName(item)),
    element('p', lines.slice(1).join('\n'), 'message'),
  ]));
  const isQuestion = item.kind === 'question';
  const isAuthority = item.kind === 'merge_go_ahead' || item.kind === 'verification_held';
  const status = isQuestion ? answerStatus(item) : isAuthority ? authorityAnswerStatus(item) : '';
  if (status) {
    const warning = ['refused', 'faulted', 'superseded'].includes(item.state);
    const line = element('p', status, warning ? 'status warning' : 'status');
    line.setAttribute('role', 'status');
    section.append(line);
  }
  if (typeof item.answer?.answer === 'string') {
    const recorded = parsed(item.answer.answer);
    const parts = [recorded?.choice, recorded?.text].filter(part => typeof part === 'string' && part);
    section.append(element('h2', 'Recorded answer'),
      element('p', parts.length ? parts.join('\n') : item.answer.answer, 'message'));
  }
  if (item.state !== 'pending' && state.draft) {
    const draft = state.draft;
    section.append(element('h2', 'Your draft'), element('p', draft, 'message'), copyButton('Copy my text', draft));
  }
  if (isQuestion && item.state === 'pending' && item.answer_to) section.append(answerForm(item));
  if (isQuestion && item.state === 'pending' && !item.answer_to) {
    section.append(element('p', 'No answer can be sent: the agent that asked this has left its team.', 'hint'),
      button('Dismiss', () => dismissUnroutableQuestion(item)));
  }
  if (isAuthority) section.append(authorityDetail(item));
  if (events.length) {
    const history = element('ol', undefined, 'history');
    for (const event of events) {
      const detail = parsed(event.detail);
      const line = element('li', formatTime(event.at_ms, 'ms') + ' · ' + event.event_kind);
      const eventText = detail?.code ?? detail?.kind;
      if (typeof eventText === 'string') line.append(' · ', element('span', eventText));
      history.append(line);
    }
    section.append(element('h2', 'History'), history);
  }
  return section;
}

function clearRevoke() {
  allows.confirm = null;
}

const revokeUnknown = 'v3 did not confirm the revoke. It may have gone through. Press Revoke to send ' +
  'the same revoke again; a revoke that went through is not done twice.';
const revokeFault = 'v3 hit a fault and did not revoke this allow. Run adt engine status.';

function revokeMessage(result, confirm) {
  if (result?.kind === 'applied') {
    return 'Revoked the allow from ' + confirm.sender + ' to ' + confirm.receiver +
      '. The list below shows any allow now in force.';
  }
  if (result?.kind === 'stale' && result.stale_pin === 'allow_changed') {
    return 'This allow changed after the page read it. Nothing was revoked. The list is read again.';
  }
  if (result?.kind === 'stale' && result.stale_pin === 'source_restored') {
    return confirm.sender + "'s store was put back from a backup after the page read it. " +
      'Nothing was revoked. The list is read again.';
  }
  if (result?.kind === 'refused') {
    if (result.code === 'subject-unknown') {
      return 'This allow is no longer in force. Nothing was revoked. The list is read again.';
    }
    return 'v3 refused the revoke: ' + result.code + '. Nothing was revoked.';
  }
  return revokeFault;
}

async function refreshAllows() {
  if (!allows.readPending || !state.csrf || state.signedOut || state.lost || state.sending) return;
  allows.readPending = false;
  const requestId = ++allows.read;
  const csrf = state.csrf;
  let listing;
  try {
    listing = await api.act('queue.allows', {});
    if (!Array.isArray(listing?.rows) || !Array.isArray(listing?.unreadable)) listing = null;
  } catch {
    listing = null;
  }
  if (requestId !== allows.read || csrf !== state.csrf) return;
  allows.listing = listing;
  allows.failed = !listing;
  render();
}

async function sendRevoke() {
  const confirm = allows.confirm;
  if (!canAct() || !confirm) return;
  // Keep the same canonical request even if a new read no longer has this row.
  confirm.request ??= {
    apply_key: newOperationKey(),
    expected_allow_revision: confirm.row.revision,
    expected_restore_job: confirm.row.restore_job,
    receiver_project_id: confirm.row.receiver_project_id,
    sender_project_id: confirm.row.sender_project_id,
  };
  state.sending = true;
  allows.message = '';
  ++allows.read;
  ++state.request;
  render();
  let final = false;
  try {
    const answer = await api.act('queue.revoke', confirm.request);
    allows.message = revokeMessage(answer, confirm);
    final = true;
  } catch (failure) {
    if (failure.kind === 'network' || failure.error?.cause?.kind === 'revoke_unavailable') {
      allows.message = revokeUnknown;
    } else {
      allows.message = revokeFault;
      final = true;
      if (failure.kind === 'refused' && !await recheckSession() && !state.signedOut) state.lost = true;
    }
  } finally {
    state.sending = false;
    if (final) {
      clearRevoke();
      allows.readPending = true;
    }
    render();
    if (final) await refreshAllows();
  }
}

function renderAllows() {
  const visible = Boolean(state.snapshot && !state.signedOut && !state.itemId);
  allowsPanel.hidden = !visible;
  if (!visible) {
    if (allowsKey) allowsPanel.replaceChildren();
    allowsKey = '';
    return;
  }
  const names = state.snapshot.projectNames;
  const { listing, failed, confirm, message } = allows;
  const key = JSON.stringify([listing, failed, confirm, message, names]);
  if (key !== allowsKey) {
    allowsKey = key;
    const heading = element('h2', 'Allowed always');
    heading.id = 'allowed-always-heading';
    allowsPanel.replaceChildren(heading);
    if (message) {
      const status = element('p', message);
      status.setAttribute('role', 'status');
      allowsPanel.append(status);
    }
    if (listing) {
      for (const row of listing.rows) {
        const sender = projectLabel(row.sender_project_id, names);
        const receiver = projectLabel(row.receiver_project_id, names);
        const line = element('div', undefined, 'allow-row');
        line.append(element('span', sender + ' → ' + receiver + ' allowed ' + formatTime(row.granted_at, 'ms')));
        const revoke = button('Revoke', () => {
          if (!canAct() || allows.confirm) return;
          allows.confirm = { row, sender, receiver, request: null };
          allows.message = '';
          render();
        });
        revoke.dataset.allowControl = 'open';
        line.append(revoke);
        allowsPanel.append(line);
      }
      for (const id of listing.unreadable) {
        allowsPanel.append(element('p', 'Could not read ' + projectLabel(id, names) + "'s allows. Try again later."));
      }
      if (!listing.rows.length && !listing.unreadable.length) {
        allowsPanel.append(element('p', 'No project is allowed to send without asking.'));
      }
    } else if (failed) {
      allowsPanel.append(element('p', 'v3 could not read the allows. Try again later.'));
    }
    if (confirm) {
      const step = element('div', undefined, 'allow-confirm');
      step.setAttribute('role', 'group');
      step.setAttribute('aria-label', 'Confirm revoke');
      step.append(
        element('p', 'Stop allowing ' + confirm.sender + ' to send to ' + confirm.receiver + ' without asking?'),
        element('p', 'Relays not yet delivered will wait for your answer again.'),
        element('p', 'Relays already delivered stay delivered.'),
      );
      const actions = element('div', undefined, 'actions');
      const keep = button('Keep', () => {
        if (!canAct() || allows.confirm?.request) return;
        clearRevoke();
        render();
      });
      keep.dataset.allowControl = 'keep';
      actions.append(button('Revoke', sendRevoke, 'primary'), keep);
      step.append(actions);
      allowsPanel.append(step);
    }
  }
  for (const control of allowsPanel.querySelectorAll('button')) {
    control.disabled = !canAct() || (control.dataset.allowControl === 'open' && Boolean(confirm)) ||
      (control.dataset.allowControl === 'keep' && Boolean(confirm?.request));
  }
}

function render() {
  renderNotice();
  renderAllows();
  const snapshot = state.snapshot;
  const key = JSON.stringify([state.signedOut, state.scope, snapshot]);
  if (key !== viewKey) {
    viewKey = key;
    const focusedAnswer = document.activeElement?.id === 'answer-text';
    const selection = focusedAnswer ? [document.activeElement.selectionStart, document.activeElement.selectionEnd] : null;
    if (state.signedOut) view.replaceChildren();
    else if (!snapshot) view.replaceChildren(element('h1', 'Operator Console'));
    else view.replaceChildren(snapshot.item ? detailView(snapshot) : listView(snapshot));
    const textarea = document.getElementById('answer-text');
    if (selection && textarea) {
      textarea.focus();
      textarea.setSelectionRange(...selection);
    }
  } else {
    const wait = view.querySelector('[data-waiver-wait]');
    if (wait) {
      const text = waiverWait(snapshot.item.raised_at_ms);
      if (wait.textContent !== text) wait.textContent = text;
    }
  }
  for (const control of view.querySelectorAll('button, select')) control.disabled = !canAct();
  const textarea = document.getElementById('answer-text');
  if (textarea) textarea.readOnly = !canAct();
}

async function pages(operation, args, cursor, collect) {
  const values = [];
  const seen = new Set();
  let page = await api.read(operation, args);
  const first = page;
  for (;;) {
    values.push(...page[collect]);
    const next = page.continuation;
    if (!next) return { first, values };
    if (seen.has(next)) throw { kind: 'typed', error: { message: 'The engine repeated a page of results.' } };
    seen.add(next);
    page = await api.read(operation, { ...args, [cursor]: next });
  }
}

async function refresh() {
  if (state.signedOut || state.sending) return;
  const requestId = ++state.request;
  activeRead = requestId;
  const { itemId, scope } = state;
  try {
    if (!state.csrf) await session();
    const csrf = state.csrf;
    // Status supplies labels only. It must not delay or fail the queue read.
    const namesRead = api.read('engine.status').catch(() => null);
    const list = await pages('queue.list', { scope, state: 'pending', page_size: '100' },
      'continuation', 'items');
    const items = list.values.filter(item => item.state === 'pending')
      .sort((a, b) => Number(b.raised_position) - Number(a.raised_position));
    const projects = scope === 'machine'
      ? [...new Set(items.map(item => item.project_id).filter(Boolean))].sort()
      : state.snapshot?.projects ?? [scope];
    const projectNames = state.snapshot?.scope === scope && projectNamesCsrf === csrf
      ? state.snapshot.projectNames : null;
    let next = { items, projects, scope, noticeBound: list.first.queue_event_position, projectNames };
    if (itemId) {
      try {
        const detail = await pages('queue.get', { item_id: itemId, history_page_size: '100' }, 'history_continuation', 'events');
        next = { ...next, item: detail.first.item, events: detail.values };
      } catch (failure) {
        if (failure.error?.cause?.kind !== 'item_not_found') throw failure;
        if (requestId !== state.request) return;
        state.itemId = null;
        state.message = 'That question is no longer available.';
      }
    }
    if (requestId !== state.request) return;
    state.snapshot = next;
    state.sessionRechecked = false;
    state.lost = false;
    void refreshAllows();
    void namesRead.then(result => {
      if (requestId !== state.request || state.scope !== scope || state.itemId !== itemId
          || state.signedOut || state.csrf !== csrf || state.snapshot !== next) return;
      const entries = Array.isArray(result?.projects) ? result.projects
        .filter(project => typeof project?.project_id === 'string'
          && typeof project.name === 'string' && project.name.length > 0)
        .map(project => [project.project_id, project.name]) : [];
      // Stable key order keeps an unchanged mapping from rebuilding the view.
      entries.sort(([a], [b]) => a < b ? -1 : a === b ? 0 : 1);
      projectNamesCsrf = entries.length ? csrf : null;
      state.snapshot = { ...next, projectNames: entries.length ? Object.fromEntries(entries) : null };
      render();
    });
  } catch (failure) {
    if (requestId !== state.request) return;
    state.lost = true;
    render();
    if (failure.kind === 'refused') {
      if (!state.csrf) signOut();
      else await recheckSession();
    } else if (failure.kind === 'typed') {
      state.message = errorText(failure.error);
    }
    if (requestId !== state.request) return;
  } finally {
    if (activeRead === requestId) activeRead = null;
    if (requestId === state.request) {
      state.loading = false;
      render();
    }
  }
}

const views = {
  async show(name, params = {}) {
    const previousId = state.itemId;
    state.itemId = name === 'item' ? params.itemId : null;
    const scope = params.scope ?? state.scope;
    if (scope !== state.scope) clearProjectNames();
    state.scope = scope;
    if (previousId !== state.itemId) state.draft = '';
    state.message = '';
    state.loading = true;
    render();
    await refresh();
    if (!state.loading) {
      const heading = view.querySelector('h1');
      if (heading) {
        heading.tabIndex = -1;
        heading.focus();
      }
    }
  },
};

let timer;
function pollWhenVisible() {
  if (!document.hidden && !state.sending && !state.loading && activeRead === null) refresh();
}
const poll = {
  start() {
    timer = setInterval(pollWhenVisible, 5000);
    document.addEventListener('visibilitychange', pollWhenVisible);
  },
  stop() {
    clearInterval(timer);
    document.removeEventListener('visibilitychange', pollWhenVisible);
  },
};

function isQueueInteger(value) {
  return typeof value === 'string' && /^(?:0|[1-9][0-9]{0,14})$/.test(value);
}

function newOperationKey() {
  return crypto.randomUUID().replaceAll('-', '');
}

async function noticeAction(act, itemId = null, fromItem = null) {
  if (!canAct() || state.itemId !== fromItem) return;
  state.sending = true;
  ++state.request; // Ignore any poll that began before the deliberate action.
  state.message = '';
  render();
  try {
    state.message = await act();
  } catch (failure) {
    if (failure.kind === 'refused') {
      state.message = 'The engine refused the request.';
      if (!await recheckSession() && !state.signedOut) state.lost = true;
    } else if (failure.kind === 'typed') {
      state.message = errorText(failure.error);
    } else {
      state.message = fromItem
        ? 'Could not tell whether the question was dismissed. Checking again.'
        : 'Could not tell whether the notice action was recorded. Checking again.';
      state.lost = true;
    }
  } finally {
    state.sending = false;
    if (!state.signedOut) {
      if (itemId) state.itemId = itemId;
      state.loading = true;
      render();
      await refresh();
      if (itemId && !state.lost) {
        const heading = view.querySelector('h1');
        if (heading) {
          heading.tabIndex = -1;
          heading.focus();
        }
      }
    }
  }
}

function actOnNotice(item, open) {
  return noticeAction(async () => {
    await api.act(open ? 'queue.open' : 'queue.dismiss', {
      expected_revision: item.revision,
      item_id: item.item_id,
      operation_key: newOperationKey(),
    });
    return open ? '' : 'Notice dismissed.';
  }, open ? item.item_id : null);
}

function isCurrentPendingItem(item) {
  const current = state.snapshot?.item;
  // Polls can replace an unchanged snapshot without rebuilding its controls.
  return item && current?.kind === item.kind && current.item_id === item.item_id &&
    state.itemId === item.item_id && current.revision === item.revision &&
    current.state === 'pending' && item.state === 'pending';
}

function dismissUnroutableQuestion(item) {
  if (!isCurrentPendingItem(item) || item.kind !== 'question' || item.answer_to) return;
  return noticeAction(async () => {
    await api.act('queue.dismiss', {
      expected_revision: item.revision, item_id: item.item_id, operation_key: newOperationKey(),
    });
    state.itemId = null;
    return 'Question dismissed.';
  }, null, item.item_id);
}

function dismissNotices(scope, bound) {
  return noticeAction(async () => {
    let result;
    let count = 0n;
    // Keep the rendered high-water mark across every successful continuation.
    do {
      result = await api.act('queue.dismiss-all', {
        operation_key: newOperationKey(),
        scope,
        up_to_event_position: bound,
      });
      count += BigInt(result.count);
    } while (result.more_remaining === 'true');
    return count === 1n ? 'Dismissed 1 notice from the list you saw.' :
      'Dismissed ' + count + ' notices from the list you saw.';
  });
}

async function sendAnswer(answer, item) {
  if (!canAct() || !isCurrentPendingItem(item)) return;
  if (item.kind === 'question') {
    if (!item.answer_to) return;
  } else {
    const pins = authorityPins(item);
    if (!pins) return;
    const allowed = item.kind === 'merge_go_ahead'
      ? (answer.choice === 'go_ahead_without_review' ||
        (answer.choice === 'go_ahead' && pins.reviewer === 'assigned'))
      : item.kind === 'verification_held' && answer.choice === 'waive';
    if (!allowed) return;
  }
  state.sending = true;
  ++state.request; // A read started before this action cannot replace its result.
  state.message = '';
  render();
  try {
    const result = await api.act('queue.answer', {
      answer,
      expected_revision: item.revision,
      item_id: item.item_id,
      operation_key: crypto.randomUUID().replaceAll('-', ''),
    });
    state.draft = '';
    state.snapshot = { ...state.snapshot, item: { ...item, state: result.state, revision: result.revision } };
  } catch (failure) {
    if (failure.kind === 'refused') {
      state.message = 'The engine refused the request.';
      if (!await recheckSession() && !state.signedOut) state.lost = true;
    } else if (failure.kind === 'typed') {
      state.message = errorText(failure.error);
    } else {
      state.message = 'Could not tell whether your answer was recorded. Checking the question again.';
      state.lost = true;
    }
  } finally {
    state.sending = false;
    state.loading = !state.signedOut;
    render();
    await refresh();
  }
}

async function start() {
  const params = new URLSearchParams(location.hash.slice(1));
  if (location.hash) history.replaceState(null, '', location.pathname + location.search);
  const itemId = params.get('item');
  if (itemId && !/^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/.test(itemId)) state.message = 'That question is no longer available.';
  else state.itemId = itemId;
  try {
    await session(params.get('launch'));
  } catch (failure) {
    if (failure.kind !== 'network') {
      signOut();
      return;
    }
    state.lost = true;
    render();
  }
  poll.start();
  if (state.csrf && !document.hidden) await refresh();
}
start();
