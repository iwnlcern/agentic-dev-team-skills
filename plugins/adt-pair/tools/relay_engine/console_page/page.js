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
const allowWatches = new Map();
let allowsKey = '';
let viewKey = '';
let noticeKey = '';
let activeRead = null;
let projectNamesCsrf = null;
let projectOptions = [];
let statusSequence = 0;
let appliedStatus = 0;
let projectRecord = { token: null, kept: null, failedAfter: 0 };
let folders = null;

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
  projectOptions = [];
  if (folders) updateFolderProjects();
  projectNamesCsrf = null;
  if (state.snapshot?.projectNames) state.snapshot = { ...state.snapshot, projectNames: null };
}

function currentRecovery(owner, attempt) {
  return folders === owner && !state.signedOut && owner.recoveryAttempt === attempt;
}

async function session(launch, owner = null, attempt = owner?.recoveryAttempt) {
  const options = launch ? {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ launch }),
  } : undefined;
  const result = await request('/api/session', options);
  if (owner && !currentRecovery(owner, attempt)) return;
  if (typeof result?.csrf_token !== 'string' || !result.csrf_token) throw { kind: 'network' };
  if (projectRecord.token !== result.csrf_token) {
    projectRecord = { token: result.csrf_token, kept: null, failedAfter: 0 };
    updateProjectsSection();
  }
  if (projectNamesCsrf !== result.csrf_token) clearProjectNames();
  state.csrf = result.csrf_token;
}

function signOut() {
  projectRecord = { token: null, kept: null, failedAfter: 0 };
  folders = null;
  projectOptions = [];
  allowWatches.clear();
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

async function recheckSession(owner = null) {
  if (state.sessionRechecked) return false;
  state.sessionRechecked = true;
  state.csrf = null;
  try {
    await session(undefined, owner);
    return true;
  } catch (failure) {
    if (owner && owner !== folders) return false;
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
  ...['project_held_5d', 'settlement_finished', 'settlement_undone', 'seat_registered', 'seat_replaced', 'seat_stood_down']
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

const terminalQuestion = item => item.subkind === 'project_held_5d';

function kindName(item) {
  if (terminalQuestion(item)) return 'Question from v3';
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
  parts.push(element('time', (terminalQuestion(item) ? 'asked ' : '') + formatTime(item.raised_at_ms, 'ms')));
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
  toolbar.append(heading, label, select, button('Projects', showFolders));
  if (snapshot.items.some(item => item.kind === 'notice' && !terminalQuestion(item)) && isQueueInteger(snapshot.noticeBound)) {
    toolbar.append(button('Dismiss all notices', () => dismissNotices(snapshot.scope, snapshot.noticeBound)));
  }
  section.append(toolbar);
  if (snapshot.items.length === 0) section.append(element('p', 'No pending items.'));
  for (const item of snapshot.items) {
    const lines = messageLines(item, projectLabel(item.project_id, names));
    const row = element('article', undefined, 'queue-item');
    const title = lines[0] || kindName(item);
    if (terminalQuestion(item)) {
      const link = element('a', title);
      link.href = '#item=' + item.item_id;
      link.addEventListener('click', event => {
        event.preventDefault();
        if (canAct()) views.show('item', { itemId: item.item_id });
      });
      const heading = element('h2');
      heading.append(link);
      row.append(metadata(item, names), heading);
      section.append(row);
      continue;
    }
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
  const elapsedMinutes = Math.floor(Math.max(0, Date.now() - Number(raisedAtMs)) / 60000);
  if (elapsedMinutes === 0) return 'In the queue for less than 1 minute';
  const hours = Math.floor(elapsedMinutes / 60);
  const minutes = elapsedMinutes % 60;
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

const permissionChoices = new Map([
  ['allow_always', 'Allow always (that direction only)'],
  ['allow_once', 'Allow once (this relay only)'],
  ['deny', 'Deny (this relay only)'],
]);

const permissionReasons = new Map([
  ['body_changed', 'the relay changed after you saw it'],
  ['relay_not_held', 'the relay is no longer waiting for your answer'],
  ['allow_changed', 'the standing allows for this direction changed'],
  ['destination_unavailable', 'the receiving project is not available'],
  ['source_restored', 'the sending project was put back from a backup'],
]);

function permissionDetail(item, sender, receiver) {
  const texts = parsed(item.texts);
  const key = parsed(item.condition_key);
  const pending = item.state === 'pending';
  const missing = 'not recorded for this request';
  const stopped = 'Cross-project relay held: the receiving project is stopped.';
  const reasons = [texts?.caused_by, texts?.sentence === stopped ? stopped : null].filter(Boolean);
  const record = authorityRecord([
    ['From', sender + ', seat ' + (item.actor_address ?? missing)],
    ['To', receiver + ', seats ' + (texts?.recipients ?? missing)],
    ['Relay', texts?.subject ?? 'subject ' + missing],
    ['Body digest', key?.body_sha256],
    [pending ? 'Why it is held' : 'Why it was held when you were asked', reasons[0] ?? 'reason ' + missing],
  ]);
  if (reasons.length > 1) record.append(element('dd', reasons[1]));
  const content = element('div', undefined, 'permission-detail');
  content.append(record);
  if (pending) {
    const offer = (choice, label, explanation, style) => {
      const group = element('div', undefined, 'go-ahead-action');
      group.append(element('p', permissionChoices.get(choice) + ': ' + explanation),
        button(label, () => sendAnswer({ choice }, item), style));
      content.append(group);
    };
    offer('allow_always', 'Allow always', 'You give permission for this direction until you revoke it. ' +
      'It covers every later relay from ' + sender + ' to ' + receiver +
      ', and you can revoke it in Allowed always.', 'primary');
    offer('allow_once', 'Allow once', 'You give permission for this relay only. The next one asks you again.');
    offer('deny', 'Deny', 'this relay is not delivered. The next one asks you again.', 'waiver-button');
  }
  return content;
}

function authorityAnswerStatus(item) {
  if (item.kind === 'cross_project_permission' && item.state === 'cleared') {
    return 'This request was closed. It no longer waits for your answer.';
  }
  if (item.state === 'applying') return 'Your answer is recorded and is being applied.';
  if (item.state === 'resolved') return 'Your answer was applied.';
  const outcome = parsed(item.outcome);
  if (item.state === 'superseded') {
    const reason = outcome?.stale_pin;
    if (item.kind === 'cross_project_permission') {
      const phrase = permissionReasons.get(reason);
      return 'Your answer no longer applies' + (phrase ? ': ' + phrase : '') + '.';
    }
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

const approvalChanges = new Map([
  ['slip-issued', 'permission given'], ['slip-revoked', 'permission withdrawn'],
  ['branch-bound', 'branch tied to a bundle'], ['claim-recorded', 'approval claim recorded'],
  ['verification-approved', 'review approved'], ['verification-objected', 'review objection'],
  ['waiver', 'waiver'], ['reviewer-assigned', 'reviewer assigned'],
  ['verification-interrupted', 'review interrupted'], ['reviewer-withheld', 'reviewer held'],
]);

function heldDetail(section, item, events, project, status) {
  if (item.state === 'cleared') {
    const result = parsed(events.find(event => event.event_kind === 'cleared')?.detail);
    if (result?.answer !== 'no' || !Array.isArray(result.unread)) return;
    const sentences = ['Your answer was applied: the unfinished change was discarded.'];
    const numbers = result.unread;
    if (numbers.length === 1) {
      sentences.push('Number ' + numbers[0] + ' was discarded without a notice, because v3 could not read it.');
    } else if (numbers.length) {
      sentences.push('Numbers ' + numbers.join(', ') + ' were discarded without a notice, because v3 could not read them.');
    }
    if (status) {
      sentences.push(status.state === 'served' ? project + ' is served again.' :
        project + ' is not served yet; run adt engine status to see why.');
    }
    section.append(element('p', sentences.join(' '), 'status'),
      element('h2', 'Recorded answer'), element('p', 'No, the store was not put back from a backup', 'message'));
    return;
  }
  if (item.state !== 'pending') return;
  const fields = parsed(item.fields);
  if (!Array.isArray(fields?.entries)) return;
  const table = element('table');
  const header = table.createTHead().insertRow();
  for (const title of ['Number', 'What it was', 'Subject', 'Run and change']) header.append(element('th', title));
  const body = table.createTBody();
  const limits = ['None of these numbers was finished.'];
  for (const entry of fields.entries) {
    const row = body.insertRow();
    row.append(element('td', entry.number));
    if (entry.cause) {
      row.append(element('td', 'could not be read (' + entry.cause + ')'), element('td', '—'), element('td', 'not known'));
      limits.push('v3 cannot read number ' + entry.number + ', so it cannot tell which run or change started it.');
    } else {
      row.append(element('td', approvalChanges.get(entry.kind) ?? entry.kind), element('td', entry.subject),
        element('td', 'run ' + entry.runtime_instance_id.slice(0, 8) + '…, change ' + entry.transaction));
    }
  }
  const start = new Date(fields.minted_at);
  const zone = new Intl.DateTimeFormat('en-US', { timeZoneName: 'short' })
    .formatToParts(start).find(part => part.type === 'timeZoneName').value;
  const message = text => element('p', text, 'message');
  section.append(
    message("Until you answer, " + project + "'s agents cannot send relays, get approvals, or commit or push where v3's permission is needed. Other projects are not affected."),
    element('h2', 'What v3 can read of the unfinished change'), table, element('p', limits.join(' '), 'hint'),
    element('h2', "Have you put " + project + "'s store back from a backup since its current approval record started?"),
    message('v3 recorded that start as ' + localTime(start) + ' ' + zone + '. If you cannot be sure for the whole time since then, you are not sure: leave ' + project + ' held.'),
    message('v3 cannot tell by itself whether a store was put back by hand. Only your answer tells it.'),
    message("No: No discards " + project + "'s unfinished approval changes listed above. It affects only " + project +
      '. You get a notice for each part v3 could read, and v3 then tries to start ' + project +
      " again; the page says when it is served. If v3 then finds that " + project + "'s store does not match its approval record, it changes nothing."));
  if (typeof status?.name === 'string' && status.name) {
    const name = /^[a-zA-Z0-9_.-]+$/.test(status.name) ? status.name : "'" + status.name.replaceAll("'", "'\\''") + "'";
    section.append(commandLine('Run this in your terminal: ', 'adt store resolve-reservation --project ' + name),
      element('p', 'The terminal asks you to confirm it is you before it acts.', 'hint'));
  }
  section.append(message('Yes, or not sure: do not run the command, and leave ' + project +
    ' held. In this release, nothing else can release it; the steps for a store put back from a backup come with the full release. Never put a store file back by hand.'));
}

function detailView({ item, events, projectNames, projectStatus }) {
  const section = element('section', undefined, 'detail');
  const back = button('Back to the list', () => {
    if (canAct()) views.show('list');
  }, 'back');
  const sender = projectLabel(item.project_id, projectNames);
  const isPermission = item.kind === 'cross_project_permission';
  const receiver = isPermission && projectLabel(parsed(item.condition_key)?.receiver_project_id, projectNames);
  const lines = messageLines(item, sender);
  section.append(back);
  if (item.kind === 'notice' && events.some(event => event.event_kind === 'opened')) {
    const status = element('p', 'Opened: this notice is cleared from the list. It stays in the history.', 'status');
    status.setAttribute('role', 'status');
    section.append(status);
  }
  const hostDetail = hostNoticeDetail(item, lines[0]);
  section.append(metadata(item, projectNames), ...(hostDetail ?? [
    element('h1', lines[0] || kindName(item)),
    isPermission ? permissionDetail(item, sender, receiver) : element('p', lines.slice(1).join('\n'), 'message'),
  ]));
  if (terminalQuestion(item)) heldDetail(section, item, events, sender, projectStatus);
  const isQuestion = item.kind === 'question';
  const isAuthority = item.kind === 'merge_go_ahead' || item.kind === 'verification_held';
  const status = isQuestion ? answerStatus(item) : (isAuthority || isPermission) ? authorityAnswerStatus(item) : '';
  if (status) {
    const warning = ['refused', 'faulted', 'superseded'].includes(item.state);
    const line = element('p', status, warning ? 'status warning' : 'status');
    line.setAttribute('role', 'status');
    section.append(line);
  }
  if (typeof item.answer?.answer === 'string') {
    const recorded = parsed(item.answer.answer);
    const choice = isPermission ? permissionChoices.get(recorded?.choice) : recorded?.choice;
    const parts = [choice, recorded?.text].filter(part => typeof part === 'string' && part);
    section.append(element('h2', 'Recorded answer'),
      element('p', parts.length ? parts.join('\n') : item.answer.answer, 'message'));
  }
  if (isPermission && item.state === 'resolved' && parsed(item.answer?.answer)?.choice === 'allow_always') {
    section.append(element('p', sender + ' → ' + receiver +
      ' now appears in Allowed always, where Revoke ends it.', 'hint'));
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
  const visible = Boolean(state.snapshot && !state.signedOut && !state.itemId && !folders);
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

const unregisterRetry = new Set([
  'checkout_busy', 'checkout_lock_failed', 'checkout_id_file_unreadable',
  'runtime_not_ready', 'checkout_folder_missing', 'checkout_folder_unreadable',
]);
const forgetRetry = new Set([
  'project_not_served', 'record_unavailable', 'record_unknown', 'record_ended_route_open',
  'route_unknown', 'record_ended_marker_owed', 'marker_unknown',
]);

function unregister(entry) {
  const { checkout_id, git_common_dir, worktree_path } = entry;
  return folderAct('unregister', { checkout_id, git_common_dir, worktree_path }, entry);
}

function forget(entry) {
  return folderAct('forget', { checkout_id: entry.checkout_id }, entry);
}

function folderAnswer(action, result, entry) {
  const box = element('div', undefined, 'folder-result');
  box.setAttribute('role', 'status');
  const code = action === 'forget' ? result.answer : result.answer.code;
  box.append(element('code', code), element('p', result.text, 'message'));
  // Retry the selection the operator made, even if a new registration now owns that path.
  if (action === 'unregister' && (result.answer.status === 'partial' ||
      (result.answer.status === 'refused' && unregisterRetry.has(code)))) {
    box.append(element('p', 'Unregister again sends the entry you picked: the same registration and the same folder, also after that entry has left the list.', 'hint'),
      button('Unregister again', () => unregister(entry)));
  } else if (action === 'forget' && forgetRetry.has(code)) {
    box.append(button('Remove again', () => forget(entry)));
  } else if (action === 'forget' && code === 'checkout_folder_present') {
    box.append(button('Unregister', () => unregister(entry)));
  }
  return box;
}

function confirmRemoval(entry) {
  const box = element('div', undefined, 'folder-confirm');
  const { project, repository, worktree_path, git_common_dir } = entry;
  box.append(element('p', 'Project: ' + project + ' · Repository: ' + (repository ?? 'Name unavailable') +
    ' · Folder: ' + worktree_path),
  element('p', 'Remove this registration? When you confirm, the kit checks ' + git_common_dir +
    ": if a folder with this registration's recorded identity is there, nothing is removed and you are sent to Unregister instead. " +
    'A different folder at that path, such as a new clone, is left as it is. No folder or file is changed. ' +
    "If the checkout was moved rather than deleted, its agents' commits and merges there are refused until you register it again where it is now."));
  const actions = element('div', undefined, 'actions');
  actions.append(button('Remove registration', () => forget(entry)), button('Cancel', () => box.remove()));
  box.append(actions);
  folders.confirm.replaceChildren(box);
  actions.lastChild.focus();
}

function folderList({ checkouts, truncated_line }) {
  const list = element('section');
  list.append(element('h2', 'Registered folders: ' + checkouts.length));
  if (truncated_line !== null) list.append(element('p', truncated_line, 'message'));
  const table = element('table');
  const head = table.createTHead().insertRow();
  for (const label of ['Project', 'Repository', 'Folder', 'Registered']) head.append(element('th', label));
  for (const entry of checkouts) {
    const group = table.createTBody();
    const row = group.insertRow();
    row.append(element('td', entry.project), element('td', entry.repository ?? 'Name unavailable'));
    row.insertCell().append(element('code', entry.worktree_path));
    row.append(element('td', formatTime(entry.created_at, 'ms')));
    const cell = group.insertRow().insertCell();
    cell.colSpan = 4;
    const actions = element('div', undefined, 'actions');
    actions.append(button('Unregister', () => unregister(entry)),
      button('Remove registration', () => confirmRemoval(entry)));
    cell.append(actions);
  }
  list.append(table);
  return list;
}

function showFolders() {
  if (!canAct()) return;
  const section = element('section', undefined, 'folders');
  const form = element('form');
  const project = element('select');
  const repository = element('input');
  const path = element('input');
  for (const [label, field] of [['Project', project], ['Repository', repository], ['Folder', path]]) {
    const group = element('div');
    const caption = element('label', label);
    field.id = 'folder-' + label.toLowerCase();
    caption.htmlFor = field.id;
    field.required = true;
    group.append(caption, field);
    form.append(group);
  }
  const submit = element('button', 'Register this folder', 'primary');
  submit.type = 'submit';
  form.append(submit, element('span', "Type or paste the folder's full path.", 'hint'));
  form.addEventListener('submit', event => {
    event.preventDefault();
    void folderAct('register', { project: project.value, repository: repository.value, worktree_path: path.value });
  });
  const back = button('← Back to the list', () => {
    folders = null;
    viewKey = '';
    views.show('list');
  }, 'back');
  const heading = element('h1', 'Projects');
  heading.tabIndex = -1;
  const projects = projectsSection(projectRecord);
  folders = { form, project, projects, projectsKey: projectsKey(projectRecord), back,
    recovering: false, recoveryAttempt: 0,
    list: element('div'), confirm: element('div'), answer: element('div') };
  section.append(back, heading, projects, folders.list, form, folders.confirm, folders.answer);
  state.message = '';
  view.replaceChildren(section);
  heading.focus();
  updateFolderProjects();
  void refreshProjectNames();
  void refreshFolders();
}

// Keep the latest successful observation independently from the selector and queue.
function applyStatusRecord({ order, token, result, failure }) {
  if (state.signedOut || token !== state.csrf) return false;
  const { kept, failedAfter } = projectRecord;
  if (order <= (kept?.order ?? 0)) return false;
  if (failure) {
    if (order <= failedAfter) return false;
    projectRecord.failedAfter = order;
  } else {
    projectRecord.kept = { order, token, projects: result.projects, time: localTime(new Date()).slice(-5) };
    if (order > failedAfter) projectRecord.failedAfter = 0;
  }
  return true;
}

function projectState(project) {
  if (project.state === 'not_served_yet') return 'not served yet';
  if (project.state === 'stopped' && project.stopped_since) {
    return 'stopped since ' + formatTime(project.stopped_since, 'stop');
  }
  return typeof project.state === 'string' ? project.state : '';
}

function projectsSection({ kept, failedAfter }) {
  const section = element('section');
  const rows = kept?.projects.filter(row => typeof row?.project_id === 'string' && row.project_id) ?? [];
  const complete = kept && rows.length === kept.projects.length;
  section.append(element('h2', complete && !failedAfter ? 'Projects: ' + rows.length : 'Projects'));
  if (rows.length) {
    const table = element('table');
    table.createTHead().insertRow().append(element('th', 'Project'), element('th', 'State'));
    const body = table.createTBody();
    for (const project of rows) {
      const cell = element('td');
      if (typeof project.name === 'string' && project.name) cell.textContent = project.name;
      else cell.append('Name unavailable ', element('code', project.project_id));
      body.insertRow().append(cell, element('td', projectState(project)));
    }
    section.append(table);
  }
  if (kept && !complete) section.append(element('p', 'Some projects could not be shown.', 'message'));
  if (rows.some(row => row.state === 'held')) {
    section.append(commandLine('A held project is not served. To see why, run ', 'adt engine status', '.'));
  }
  if (failedAfter) {
    let message = 'v3 could not read the projects.';
    if (rows.length) {
      message = 'v3 could not read the projects this time. The states above were read at ' + kept.time + '.';
    } else if (complete) {
      message = 'v3 could not read the projects this time. At ' + kept.time + ' this store had no active projects.';
    }
    const warning = element('p', message + ' It tries again while Projects is visible.', 'status warning');
    warning.setAttribute('role', 'status');
    section.append(warning);
  } else if (!kept) section.append(element('p', 'Reading the projects.'));
  else if (!rows.length && complete) section.append(element('p', 'This store has no active projects.'));
  return section;
}

// A new receipt time only affects the display when the status becomes stale.
function projectsKey({ kept, failedAfter }) {
  return JSON.stringify([kept?.projects, Boolean(failedAfter), failedAfter ? kept?.time : null]);
}

function updateProjectsSection() {
  if (!folders) return;
  const key = projectsKey(projectRecord);
  if (key === folders.projectsKey) return;
  const next = projectsSection(projectRecord);
  const focused = folders.projects.querySelector('button') === document.activeElement;
  folders.projects.replaceWith(next);
  folders.projects = next;
  folders.projectsKey = key;
  const copy = next.querySelector('button');
  if (copy) {
    copy.disabled = !canAct();
    if (focused) copy.focus();
  }
}

async function readProjectStatus() {
  const order = ++statusSequence;
  const token = state.csrf;
  let result = null;
  let failure = null;
  try {
    result = await api.read('engine.status');
    if (!Array.isArray(result?.projects)) failure = 'malformed';
  } catch (error) {
    failure = error.kind;
  }
  const entries = failure ? [] : result.projects
    .filter(project => typeof project?.project_id === 'string'
      && typeof project.name === 'string' && project.name.length > 0)
    .map(project => [project.project_id, project.name]);
  const status = { order, token, result, entries, failure };
  if (applyStatusRecord(status)) updateProjectsSection();
  return status;
}

function applyProjectOptions({ order, entries }) {
  if (order < appliedStatus) return;
  appliedStatus = order;
  projectOptions = entries.map(([, name]) => name);
  if (!folders) return;
  updateFolderProjects();
}

async function refreshProjectNames() {
  const current = folders;
  const status = await readProjectStatus();
  if (folders !== current || state.csrf !== status.token || state.signedOut) return;
  applyProjectOptions(status);
  // Only a refused folder read can recheck the session.
  if (status.failure === 'refused' && status.order === statusSequence) {
    state.lost = true;
    render();
  }
}

function updateFolderProjects() {
  const select = folders.project;
  if (select.options.length === projectOptions.length + 1 &&
      projectOptions.every((name, i) => select.options[i + 1].value === name)) return;
  const selected = select.value;
  select.replaceChildren(element('option', ''));
  for (const name of projectOptions) {
    const option = element('option', name);
    option.value = name;
    select.append(option);
  }
  select.value = projectOptions.includes(selected) ? selected : '';
}

async function refreshFolders() {
  const current = folders;
  state.loading = true;
  render();
  try {
    const listing = await api.read('checkout.list');
    if (current !== folders) return;
    current.list.replaceChildren(folderList(listing));
    state.lost = false;
    state.sessionRechecked = false;
  } catch (failure) {
    if (current !== folders) return;
    state.lost = true;
    if (failure.kind === 'refused') {
      if (state.sessionRechecked) signOut();
      else await recheckSession(current);
    } else if (failure.kind === 'typed') state.message = errorText(failure.error);
  } finally {
    if (current === folders) {
      state.loading = false;
      render();
    }
  }
}

async function folderAct(action, args, entry) {
  if (!folders || !canAct()) return;
  const current = folders;
  current.confirm.replaceChildren();
  current.answer.replaceChildren();
  state.sending = true;
  state.message = '';
  render();
  try {
    const result = await api.act('checkout.' + action, args);
    if (current !== folders) return;
    current.answer.append(folderAnswer(action, result, entry));
    if (action === 'register' && result.answer.status === 'ok') current.form.reset();
  } catch (failure) {
    if (failure.kind === 'typed') {
      const box = element('div', undefined, 'folder-result');
      box.setAttribute('role', 'status');
      box.append(element('code', failure.error.code),
        element('p', failure.error.message ?? failure.error.text, 'message'));
      current.answer.append(box);
    } else if (failure.kind === 'refused') {
      state.message = 'The engine refused the request.';
      await recheckSession();
    } else {
      const line = element('p', 'The page could not tell whether the folder action was recorded.', 'status warning');
      line.setAttribute('role', 'status');
      current.answer.append(line);
    }
  } finally {
    state.sending = false;
    if (current === folders) await refreshFolders();
  }
}

function render() {
  allowsPanel.hidden = Boolean(folders);
  if (folders) {
    renderNotice();
    for (const control of view.querySelectorAll('button, select, input')) {
      control.disabled = control === folders.back ? state.sending : !canAct();
    }
    return;
  }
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

function finishAllowWatch(id) {
  allowWatches.delete(id);
  allows.readPending = true;
  void refreshAllows();
}

async function checkAllowWatch(id, watch, requestId, openId, openItem) {
  let item = openItem;
  if (id !== openId) {
    try {
      const detail = await api.read('queue.get', { item_id: id, history_page_size: '100' });
      item = detail.item;
    } catch (failure) {
      if (failure.error?.cause?.kind !== 'item_not_found') return;
      item = null;
    }
  }
  if (requestId !== state.request || allowWatches.get(id) !== watch) return;
  if (item?.state === 'applying') return;
  // A read can reach the engine before an answer whose response was lost.
  if (watch.unknown && item?.state === 'pending' && item.revision === watch.revision) return;
  finishAllowWatch(id);
}

async function recoverToken(owner) {
  const attempt = ++owner.recoveryAttempt;
  owner.recovering = true;
  try {
    await session(undefined, owner, attempt);
    if (!currentRecovery(owner, attempt)) return;
    state.message = '';
    render();
  } catch (failure) {
    if (!currentRecovery(owner, attempt)) return;
    if (failure.kind === 'refused') return signOut();
    state.lost = true;
    if (failure.kind === 'typed') state.message = errorText(failure.error);
    render();
  } finally {
    if (currentRecovery(owner, attempt)) owner.recovering = false;
  }
}

async function refresh() {
  if (state.signedOut || state.sending) return;
  if (folders) {
    if (!state.csrf) {
      const owner = folders;
      if (owner.recovering) return;
      await recoverToken(owner);
      if (folders !== owner || state.signedOut || !state.csrf) return;
    }
    void refreshProjectNames();
    if (state.lost) await refreshFolders();
    return;
  }
  const requestId = ++state.request;
  activeRead = requestId;
  const { itemId, scope } = state;
  try {
    if (!state.csrf) await session();
    const csrf = state.csrf;
    // Status supplies labels and the current terminal question context. It must not delay or fail the queue read.
    const namesRead = readProjectStatus();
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
    void namesRead.then(status => {
      if (requestId !== state.request || state.scope !== scope || state.itemId !== itemId
          || state.signedOut || state.csrf !== csrf || state.snapshot !== next) return;
      applyProjectOptions(status);
      const { result, entries } = status;
      // Stable key order keeps an unchanged mapping from rebuilding the view.
      entries.sort(([a], [b]) => a < b ? -1 : a === b ? 0 : 1);
      projectNamesCsrf = entries.length ? csrf : null;
      const projectStatus = next.item && terminalQuestion(next.item) && Array.isArray(result?.projects)
        ? result.projects.find(entry => entry?.project_id === next.item.project_id) : undefined;
      state.snapshot = { ...next, projectStatus, projectNames: entries.length ? Object.fromEntries(entries) : null };
      render();
    });
    if (allowWatches.size) {
      await Promise.all([...allowWatches].map(([id, watch]) =>
        checkAllowWatch(id, watch, requestId, itemId, next.item)));
    }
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
  } else if (item.kind === 'cross_project_permission') {
    if (!permissionChoices.has(answer.choice)) return;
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
  const watchAllow = item.kind === 'cross_project_permission' && answer.choice === 'allow_always';
  try {
    const result = await api.act('queue.answer', {
      answer,
      expected_revision: item.revision,
      item_id: item.item_id,
      operation_key: crypto.randomUUID().replaceAll('-', ''),
    });
    if (watchAllow) {
      if (result.state === 'applying') {
        allowWatches.set(item.item_id, { revision: item.revision, unknown: false });
      } else {
        finishAllowWatch(item.item_id);
      }
    } else {
      allowWatches.delete(item.item_id);
    }
    state.draft = '';
    state.snapshot = { ...state.snapshot, item: { ...item, state: result.state, revision: result.revision } };
  } catch (failure) {
    if (failure.kind === 'refused') {
      state.message = 'The engine refused the request.';
      if (!await recheckSession() && !state.signedOut) state.lost = true;
    } else if (failure.kind === 'typed') {
      const late = item.kind === 'cross_project_permission' && failure.error?.code === 'E_QUEUE_STATE' &&
        ['revision_mismatch', 'item_not_pending'].includes(failure.error.cause?.kind);
      state.message = late
        ? 'Your answer was not recorded: this request changed or was closed before your answer arrived.'
        : errorText(failure.error);
    } else {
      if (watchAllow) allowWatches.set(item.item_id, { revision: item.revision, unknown: true });
      state.message = 'Could not tell whether your answer was recorded. Checking the question again.';
      state.lost = true;
    }
  } finally {
    state.sending = false;
    if (watchAllow) void refreshAllows();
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
