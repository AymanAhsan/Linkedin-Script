'use strict';

const api = window.outreach;
const main = document.querySelector('main');
const notice = document.querySelector('#notice');
const routes = { overview: 'Overview', people: 'People', jobs: 'Jobs', watchlist: 'Watchlist',
  activity: 'Activity', settings: 'Settings' };
const labels = {
  connection_sent: 'Invitation pending', connected: 'Connected', manual: 'Managed manually',
  connection_requested: 'Invitation sent', accepted: 'Invitation accepted', message_sent: 'Message sent',
  first_message: 'Message sent', follow_up_sent: 'Follow-up sent', replied: 'Replied',
  legacy_reply: 'Reply recorded', referral_submitted: 'Referral submitted', dismissed: 'Dismissed',
  connection_note: 'Connection note', referral_request: 'Referral request',
  recruiter_message: 'Recruiter message', follow_up: 'Follow-up',
};
const commandLabels = {
  login: 'LinkedIn sign-in', search: 'Search LinkedIn', continue: 'Send queued invitations',
  'check-replies': 'Check accepted invitations', 'send-messages': 'Send due follow-ups',
  'message-connections': 'Message existing connections', 'daily-sequence': 'Run daily sequence',
  view_queue: 'Show prospect queue', 'sync-jobs': 'Sync job sources', 'add-job': 'Add job',
  'view-jobs': 'Show jobs', 'review-jobs': 'Print job review', 'edit-draft': 'Save draft',
  'record-outcome': 'Record outcome', 'add-contact': 'Add contact', 'confirm-contact': 'Confirm employer',
  'set-company-policy': 'Save company policy', 'job-watchlist': 'Refresh watchlist',
  'gmail-login': 'Gmail sign-in', 'draft-job': 'Prepare outreach',
  'connect-for-job': 'Find referral contacts',
};
const prospectStatuses = ['queued', 'connection_sent', 'connected', 'messaged', 'replied', 'manual'];
const jobStatuses = ['new', 'review', 'rejected', 'applied', 'interview', 'dismissed'];
const events = ['connection_requested', 'accepted', 'message_sent', 'replied', 'referral_submitted',
  'applied', 'interview', 'follow_up_sent', 'dismissed'];
const sendEvent = { connection_note: 'connection_requested', referral_request: 'message_sent',
  recruiter_message: 'message_sent', follow_up: 'follow_up_sent' };
const metrics = {
  recent: ['Recent connections', 'Past 30 days', 'Accepted invitations and known connections from the past 30 days.',
    'No recent connections', 'Check accepted invitations to update your connection history.'],
  pending: ['Pending invitations', 'Awaiting acceptance', 'Invitations awaiting a recorded acceptance.',
    'No pending invitations', 'Sent invitations will appear here until acceptance is recorded.'],
  sent: ['Sent messages', 'All recorded sends', 'Recorded first messages and follow-ups.',
    'No sent messages recorded', 'Follow-ups sent here and manually logged job outreach appear in this list.'],
  replies: ['Recorded replies', 'All recorded replies', 'Replies logged in the job workflow and prospect history.',
    'No replies recorded', 'Open a job contact to record a reply after you receive it.'],
};
const emptyData = { prospects: [], jobs: [], events: [], contactFacts: [], watchlist: [], reviewOrder: [], card: null };
const state = {
  route: 'overview', metric: 'recent', settings: {}, data: emptyData, activity: [],
  peopleFilter: new Set(), peopleSearch: '', jobStatus: '', jobSearch: '', jobId: null,
  activityId: null, loading: true, error: null, request: 0, activityKey: '', inviteLimits: {},
};
const b = (tag, className, ...children) => {
  const element = document.createElement(tag);
  if (className) element.className = className;
  element.append(...children.filter(child => child !== null && child !== undefined));
  return element;
};
const text = value => labels[value] || (value ? value.charAt(0).toUpperCase() + value.slice(1).replaceAll('_', ' ') : '—');
const help = message => b('p', 'help', message);
const heading = (title, subtitle, action) => b('div', 'page-head',
  b('div', '', b('h1', '', title), subtitle ? b('p', 'lede', subtitle) : null), action);
const latest = () => state.activity.find(record => record.status === 'running');
const busy = () => Boolean(latest());
const recordTitle = record => record.command !== 'connect-for-job' ? commandLabels[record.command]
  : `${record.send ? 'Send referral invitations' : 'Preview referral contacts'} · job #${record.jobId}`;
const prettyError = error => String(error.message || error).replace(/^Error invoking remote method '[^']+': Error: /, '');
const button = (label, callback, { kind = 'button', lock = false } = {}) => {
  const element = b('button', kind, label);
  element.type = 'button';
  element.onclick = callback;
  if (lock) {
    element.dataset.busy = '';
    element.disabled = busy();
  }
  return element;
};
const link = (label, url) => url
  ? button(label, () => act(() => api.openLink(url)), { kind: 'text-button' })
  : b('span', '', label);
const pill = (label, tone = '') => {
  const element = b('span', 'pill', label);
  element.dataset.tone = tone;
  return element;
};
const tone = value => ['connected', 'replied', 'completed', 'interview', 'accepted'].includes(value) ? 'positive'
  : ['review', 'connection_sent', 'running', 'new'].includes(value) ? 'attention'
    : ['failed', 'rejected'].includes(value) ? 'error' : '';
const status = value => pill(text(value), tone(value));
function showNotice(message = '', isError = false) {
  notice.hidden = !message;
  notice.dataset.error = String(isError);
  notice.replaceChildren(message);
  if (message) notice.append(button('Dismiss', () => showNotice(), { kind: 'text-button' }));
}
async function act(operation) {
  try { return await operation(); }
  catch (error) { showNotice(prettyError(error), true); return undefined; }
}
function date(value) {
  if (!value) return '—';
  const parsed = new Date(value.replace(' ', 'T'));
  if (Number.isNaN(parsed.getTime())) return value;
  if (/^\d{4}-\d{2}-\d{2}$/.test(value)) {
    return new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeZone: 'UTC' }).format(parsed);
  }
  return new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' }).format(parsed);
}
function time(value) {
  const element = value ? b('time', 'nowrap', date(value)) : b('span', 'muted', '—');
  if (value) element.dateTime = value;
  return element;
}
function panel(title, subtitle, body, action) {
  return b('section', 'panel', b('header', 'panel-head',
    b('div', '', b('h2', '', title), subtitle ? help(subtitle) : null), action), body);
}
function empty(title, message, action) {
  return b('div', 'empty', b('strong', '', title), b('p', '', message), action);
}
function table(columns, rows) {
  const headingRow = b('tr', '', ...columns.map(column => {
    const cell = b('th', '', column);
    cell.scope = 'col';
    return cell;
  }));
  const body = b('tbody', '', ...rows.map(row => b('tr', '', ...row.map(cell => b('td', '', cell)))));
  const scroll = b('div', 'table-scroll', b('table', '', b('thead', '', headingRow), body));
  scroll.tabIndex = 0;
  scroll.setAttribute('aria-label', `Table of ${columns.join(', ')}`);
  return scroll;
}
function nav(route, focus = true) {
  const didChange = state.route !== route;
  state.route = route;
  if (didChange) showNotice();
  render();
  if (didChange) document.querySelector('.workspace').scrollTop = 0;
  if (focus) main.focus();
}

async function run(name, options = {}, { stay = false, refresh = true } = {}) {
  if (!state.settings.workspace) {
    nav('settings');
    showNotice('Choose the outreach checkout before running commands.', true);
    return;
  }
  const id = await act(() => api.run(name, options));
  if (id === undefined) return;
  if (!stay) {
    state.activityId = id;
    nav('activity');
  } else {
    showNotice(`${commandLabels[name]} started. See Activity for command output.`);
  }
  if (refresh) pendingRefresh.add(id);
  const completed = state.activity.find(record => record.id === id && record.status !== 'running');
  if (completed) afterRun(completed);
}
const pendingRefresh = new Set();
function afterRun(record) {
  if (!pendingRefresh.delete(record.id)) return;
  if (state.route !== 'activity') showNotice(record.status === 'completed'
    ? `${recordTitle(record)} completed.`
    : `${recordTitle(record)} ${record.status}. See Activity for details.`, record.status === 'failed');
  refresh({ preserveActivity: true });
}

async function refresh({ preserveActivity = false } = {}) {
  const request = ++state.request;
  if (!state.settings.workspace) {
    state.loading = false;
    state.error = null;
    state.data = emptyData;
    render();
    return;
  }
  try {
    const data = await api.snapshot(state.jobId);
    if (request !== state.request) return;
    state.data = data;
    state.error = null;
  } catch (error) {
    if (request !== state.request) return;
    state.error = prettyError(error);
  }
  state.loading = false;
  if (preserveActivity && state.route === 'activity') return;
  render();
}
function openJob(id) {
  state.jobId = id;
  nav('jobs');
  refresh();
}
function launchSettings() { nav('settings'); }
function basicAction(name, label = commandLabels[name], primary = false) {
  return button(label, () => run(name), { kind: primary ? 'button primary' : 'button', lock: true });
}
function commandFields(config, initial = {}) {
  const nodes = [];
  const values = {};
  for (const [name, label, type = 'text', choices = [], required = false] of config) {
    let control;
    if (type === 'select') {
      control = b('select', '', b('option', '', required ? 'Choose an option' : 'Any'));
      control.firstChild.value = '';
      for (const choice of choices) {
        const option = b('option', '', Array.isArray(choice) ? choice[1] : text(choice));
        option.value = Array.isArray(choice) ? choice[0] : choice;
        control.append(option);
      }
    } else if (type === 'textarea') {
      control = b('textarea', '');
    } else {
      control = b('input', '');
      control.type = type;
      if (type === 'number') control.min = '1';
    }
    control.name = name;
    control.required = required;
    if (type === 'checkbox') control.checked = Boolean(initial[name]);
    else control.value = initial[name] ?? '';
    values[name] = () => type === 'checkbox' ? control.checked : control.value;
    nodes.push(b('label', `field${type === 'checkbox' ? ' boolean' : type === 'textarea' ? ' wide' : ''}`,
      ...(type === 'checkbox' ? [control, label] : [label, control])));
  }
  return { nodes, values };
}
function commandForm(command, fields, { title, initial, fixed, stay = false, open = false, intro } = {}) {
  const { nodes, values } = commandFields(fields, initial);
  const submit = b('button', 'button primary', commandLabels[command]);
  submit.type = 'submit';
  submit.dataset.busy = '';
  submit.disabled = busy();
  const form = b('form', '', intro ? help(intro) : null, b('div', 'form-fields', ...nodes),
    b('div', 'actions', submit));
  form.onsubmit = event => {
    event.preventDefault();
    const options = Object.fromEntries(Object.entries(values).map(([key, value]) => [key, value()]));
    run(command, { ...options, ...fixed }, { stay });
  };
  if (!title) return form;
  const details = b('details', '', b('summary', '', title), b('div', 'panel-body', form));
  details.open = open;
  return details;
}
function confirmation(title, summary, confirmLabel, command, options = {}, stay = false) {
  const details = b('details', '', b('summary', '', title), b('div', 'panel-body stack', help(summary),
    b('div', 'actions', button(confirmLabel, () => run(command, options, { stay }),
      { kind: 'button primary', lock: true }))));
  return details;
}

function renderOverview() {
  const groups = window.summarizeOutreach(state.data.prospects, state.data.events);
  const metricCards = b('div', 'metrics');
  const body = b('div', '');
  function selectMetric(key) {
    state.metric = key;
    for (const control of metricCards.children) control.setAttribute('aria-pressed', String(control.dataset.metric === key));
    body.replaceChildren(overviewRows(key, groups[key]));
  }
  for (const [key, [label, descriptor]] of Object.entries(metrics)) {
    const metric = button('', () => selectMetric(key), { kind: 'metric' });
    metric.replaceChildren(b('span', 'metric-label', label),
      b('strong', '', state.loading || state.error ? '—' : String(groups[key].length)), b('small', '', descriptor));
    metric.dataset.metric = key;
    metric.setAttribute('aria-controls', 'overview-selection');
    metricCards.append(metric);
  }
  body.id = 'overview-selection';
  selectMetric(state.metric);
  const actions = [
    ['search', 'Find and queue matching prospects.'],
    ['check-replies', 'Update invitations LinkedIn shows as accepted.'],
    ['sync-jobs', 'Fetch configured job sources and prepare drafts.'],
  ];
  const actionList = b('div', '');
  for (const [command, description] of actions) {
    const trigger = command === 'sync-jobs' ? () => nav('jobs') : () => run(command);
    actionList.append(b('div', 'action-row', button(commandLabels[command], trigger,
      { kind: 'text-button', lock: command !== 'sync-jobs' }), help(description)));
  }
  actionList.append(b('div', 'action-row', button('Open People workflow', () => nav('people'), { kind: 'text-button' }),
    help('Run outreach and manage the prospect queue.')));
  return [
    heading('Overview', 'See where your LinkedIn outreach stands and pick up the next action.'),
    !state.settings.workspace && !state.loading
      ? b('div', 'panel panel-body stack', b('h2', '', 'Choose your outreach workspace'),
        help('Select the checkout that contains cli.py to load your local prospects and job referrals.'),
        b('div', 'actions', button('Open Settings', launchSettings, { kind: 'button primary' }))) : null,
    metricCards,
    b('div', 'overview-grid', body, panel('Workflow actions', null, actionList)),
  ];
}
function overviewRows(key, rows) {
  const [name, , explanation, title, message] = metrics[key];
  return panel(name, explanation, rows.length ? table(['Person', 'Activity', 'Recorded'], rows.map(row =>
    [b('div', '', b('strong', '', link(row.name || 'Unknown contact', row.profile_url)),
      help(row.job_company || row.company || 'Company unavailable')),
    status(row.event || (key === 'recent' ? 'connected' : 'connection_sent')), time(row.at)]))
    : empty(state.loading ? 'Loading workspace…' : title, state.loading ? '' : message,
      key === 'replies' ? button('Open Jobs', () => nav('jobs')) : null),
  b('span', 'small muted', `${rows.length} ${rows.length === 1 ? 'record' : 'records'}`));
}

function searchField(label, current, change) {
  const input = b('input', '');
  input.type = 'search';
  input.placeholder = label;
  input.setAttribute('aria-label', label);
  input.value = current;
  input.oninput = () => change(input.value);
  return input;
}
function personTable() {
  const search = state.peopleSearch.trim().toLowerCase();
  const rows = state.data.prospects.filter(person => (!state.peopleFilter.size || state.peopleFilter.has(person.status))
    && (!search || [person.name, person.company, person.title].some(value => value?.toLowerCase().includes(search))));
  return rows.length ? table(['Person', 'Status', 'Invited', 'Connected', 'Messaged'], rows.map(person => [
    b('div', '', b('strong', '', link(person.name, person.profile_url)),
      help([person.title, person.company].filter(Boolean).join(' · ') || `Prospect #${person.id}`),
      b('span', 'small muted', `#${person.id}`)),
    status(person.status), time(person.connection_sent_at), time(person.connected_at), time(person.messaged_at),
  ])) : empty('No matching prospects', 'Change the filters or search LinkedIn to add prospects.');
}
const identityFields = [
  ['title', 'Title'], ['kind', 'Role', 'select', ['engineer', 'recruiter']],
  ['team', 'Team'], ['mutual', 'Mutual connection'], ['ccny', 'Shared school', 'checkbox'],
];
function addContactForm(fixed) {
  return commandForm('add-contact', [
    ['name', 'Name', 'text', [], true], ['profileUrl', 'LinkedIn profile URL', 'url', [], true],
    ...(fixed ? [] : [['company', 'Company', 'text', [], true], ['job', 'Job ID', 'number']]),
    ...identityFields, ['connected', 'Already connected', 'checkbox'], ['verified', 'Employer verified', 'checkbox'],
  ], { title: 'Add contact', fixed, stay: Boolean(fixed) });
}
function renderPeople() {
  const body = b('div', '', personTable());
  const update = () => body.replaceChildren(personTable());
  const search = searchField('Search people', state.peopleSearch, value => { state.peopleSearch = value; update(); });
  const filters = prospectStatuses.map(key => {
    const check = b('input', '');
    check.type = 'checkbox';
    check.checked = state.peopleFilter.has(key);
    check.onchange = () => { if (check.checked) state.peopleFilter.add(key); else state.peopleFilter.delete(key); update(); };
    return b('label', 'field boolean', check, text(key));
  });
  return [
    heading('People', 'Manage the local prospect queue and run LinkedIn outreach.',
      basicAction('search', 'Search LinkedIn', true)),
    b('div', 'overview-grid', panel('Prospect queue', 'Select one or more statuses to narrow the queue.',
      b('div', '', b('div', 'filters', search, ...filters), body),
      button('Print queue', () => run('view_queue', { statuses: [...state.peopleFilter] }), { lock: true })),
    b('div', 'stack',
      panel('Outreach actions', null, b('div', 'panel-body stack',
        basicAction('check-replies'),
        confirmation('Send queued invitations', 'Send requests from the queue up to the configured daily limit.',
          'Send invitations', 'continue'),
        confirmation('Send due follow-ups', 'Send the configured follow-up to eligible connected prospects.',
          'Send follow-ups', 'send-messages'),
        commandForm('message-connections', [['limit', 'Maximum profiles', 'number'],
          ['dryRun', 'Dry run', 'checkbox']], { title: 'Message existing connections', initial: { dryRun: true },
          intro: 'A dry run opens matching threads and checks for prior messages. Clear Dry run to send.' }),
        confirmation('Run daily sequence', 'Search, send pending invitations, check acceptances and send due follow-ups.',
          'Run daily sequence', 'daily-sequence'))),
      addContactForm(),
      commandForm('confirm-contact', [['prospectId', 'Prospect ID', 'number', [], true],
        ['company', 'Company', 'text', [], true], ...identityFields.filter(field => field[0] !== 'title')],
      { title: 'Confirm a contact’s employer' }),
    )),
  ];
}

function jobsTable() {
  const search = state.jobSearch.trim().toLowerCase();
  const rows = state.data.jobs.filter(job => (!state.jobStatus || state.jobStatus === job.status)
    && (!search || [job.title, job.company, job.location, String(job.id)].some(value => value?.toLowerCase().includes(search))));
  return rows.length ? table(['Opening', 'Status', 'Fit', 'Deadline'], rows.map(job => [
    b('div', '', b('strong', '', button(job.title, () => openJob(job.id), { kind: 'text-button' })),
      help(`#${job.id} · ${[job.company, job.location].filter(Boolean).join(' · ')}`)),
    status(job.status), b('div', '', String(job.score), help(text(job.eligibility))), time(job.deadline),
  ])) : empty('No matching jobs', 'Change the filters, sync job sources or add a posting by URL.');
}
function renderJobs() {
  const body = b('div', '', jobsTable());
  const update = () => body.replaceChildren(jobsTable());
  const search = searchField('Search jobs', state.jobSearch, value => { state.jobSearch = value; update(); });
  const filter = b('select', '');
  filter.setAttribute('aria-label', 'Job status');
  for (const key of ['', ...jobStatuses]) {
    const opt = b('option', '', key ? text(key) : 'All statuses');
    opt.value = key;
    filter.append(opt);
  }
  filter.value = state.jobStatus;
  filter.onchange = () => { state.jobStatus = filter.value; update(); };
  const jobForm = commandForm('add-job', [
    ['url', 'Posting URL', 'url', [], true], ['title', 'Title'], ['company', 'Company'],
    ['location', 'Location'], ['descriptionFile', 'Description file path'], ['deadline', 'Deadline', 'date'],
    ['force', 'Move a rejected posting into review', 'checkbox'],
  ], { title: 'Add job by URL', intro: 'For URLs outside Greenhouse or Lever, enter the title and company.' });
  const syncForm = commandForm('sync-jobs', [
    ['source', 'Source name or kind'], ['emlDir', 'Saved email folder path'], ['dryRun', 'Dry run', 'checkbox'],
  ], { title: 'Sync job sources' });
  const policyForm = commandForm('set-company-policy', [
    ['company', 'Company', 'text', [], true], ['referral', 'Referral required before applying', 'select', ['yes', 'no'], true],
    ['evidence', 'How you verified the policy', 'textarea', [], true],
  ], { title: 'Record company referral policy' });
  return [
    heading('Jobs', 'Review openings, prepare referral drafts and record outreach outcomes.',
      state.data.reviewOrder.length && !state.jobId
        ? button('Start review', () => openJob(state.data.reviewOrder[0]), { kind: 'button primary' }) : null),
    state.jobId ? jobDetail(state.data.card?.job.id === state.jobId ? state.data.card : null) : null,
    b('div', 'overview-grid', panel('Job queue', null,
      b('div', '', b('div', 'filters', search, filter), body),
      button('Print jobs', () => run('view-jobs', { statuses: state.jobStatus ? [state.jobStatus] : jobStatuses }), { lock: true })),
    b('div', 'stack', syncForm, jobForm, policyForm,
      commandForm('draft-job', [['jobId', 'Job ID', 'number', [], true],
        ['forceNew', 'Prepare a new first touch if someone was already contacted', 'checkbox']],
      { title: 'Prepare outreach by job ID' }),
      commandForm('review-jobs', [['job', 'Job ID', 'number']], { title: 'Print review queue' }),
      outcomeForm(null, null, events, 'Record outcome by ID'))),
  ];
}
function outcomeForm(jobId, threadId, choices, title) {
  const fields = [['event', 'Outcome', 'select', choices, true]];
  if (!jobId) fields.push(['job', 'Job ID', 'number'], ['thread', 'Contact thread ID', 'number']);
  fields.push(['note', 'Note']);
  const fixed = {};
  if (jobId) fixed.job = jobId;
  if (threadId) fixed.thread = threadId;
  return commandForm('record-outcome', fields, { title, fixed, stay: Boolean(jobId) });
}
function draftCard(draft, jobId) {
  const save = commandForm('edit-draft', [['text', 'Draft text', 'textarea', [], true]],
    { title: 'Edit draft', fixed: { draftId: draft.id }, initial: { text: draft.body }, stay: true });
  const mark = confirmation('Log manual send',
    'Record this only after sending the draft yourself in LinkedIn.', 'Record send', 'record-outcome',
    { job: jobId, thread: draft.thread, event: sendEvent[draft.kind] }, true);
  return panel(`${text(draft.kind)} · ${draft.name}`, `Draft #${draft.id}`,
    b('div', 'panel-body stack', b('p', 'draft-body', draft.body),
      b('div', 'actions', button('Copy draft', () => act(async () => { await api.copy(draft.body); showNotice('Draft copied.'); })),
        link('Open profile', draft.url)), save, mark));
}
function referralSearch(job) {
  const title = 'Find referral contacts';
  if (!state.data.hasOutreachConfig) {
    return panel(title, null, empty('config.json is missing',
      'Copy config.example.json to config.json in the checkout, edit it, then search LinkedIn again.', button('Open Settings', launchSettings)));
  }
  const limit = b('input', '');
  limit.type = 'number';
  limit.min = '1';
  limit.step = '1';
  limit.required = true;
  limit.value = state.inviteLimits[job.id] ?? '1';
  const start = send => {
    if (limit.reportValidity()) run('connect-for-job', { jobId: job.id, limit: limit.value, send });
  };
  const preview = b('button', 'button', 'Preview contacts');
  preview.type = 'submit';
  preview.dataset.busy = '';
  preview.disabled = busy();
  const send = button('', () => start(true), { kind: 'button primary', lock: true });
  const labelSend = () => {
    const count = limit.validity.valid ? Number(limit.value) : null;
    send.textContent = count === 1 ? 'Send 1 invitation'
      : count ? `Send up to ${count} invitations` : 'Send invitations';
  };
  limit.oninput = () => {
    state.inviteLimits[job.id] = limit.value;
    labelSend();
  };
  labelSend();
  const form = b('form', '',
    help(`Preview opens Chrome and lists 2nd and 3rd-degree engineers at ${job.company}. It sends nothing.`),
    b('label', 'field', 'Maximum people', limit),
    b('div', 'actions', preview),
    b('details', '', b('summary', '', 'Send invitations'), b('div', 'panel-body stack',
      help('Runs a new search, so the people can differ from your preview. Invitations go without a note, '
        + 'count toward your daily connection limit and are logged to this job.'),
      b('div', 'actions', send))));
  form.onsubmit = event => {
    event.preventDefault();
    start(false);
  };
  return panel(title, null, b('div', 'panel-body', form));
}
function jobDetail(card) {
  const close = button('Close review', () => { state.jobId = null; state.request += 1; render(); main.focus(); });
  if (!card) {
    return panel(`Job #${state.jobId}`, null, empty('Loading job review…',
      state.error || state.data.settingsError || 'The local review data will appear here.'), close);
  }
  const { job, people, drafts } = card;
  const next = state.data.reviewOrder[state.data.reviewOrder.indexOf(job.id) + 1];
  const jobActions = b('div', 'actions', link('Open posting', job.url), close,
    next ? button('Next job', () => openJob(next), { kind: 'button primary' }) : null);
  const detail = panel(job.title, `#${job.id} · ${[job.company, job.location].filter(Boolean).join(' · ')}`,
    b('div', 'panel-body stack',
      b('div', 'actions', status(job.status), pill(`Fit score ${job.score}`),
        pill(`Eligibility ${text(job.eligibility).toLowerCase()}`)),
      job.deadline ? b('p', '', 'Deadline ', time(job.deadline)) : null,
      card.priority ? help('Priority review') : null,
      card.advice ? b('p', '', card.advice) : null,
      card.flags.length ? help(card.flags.join(' · ')) : null,
      card.duplicate ? b('div', 'actions', help('Possible duplicate of'),
        button(`job #${card.duplicate.id}`, () => openJob(card.duplicate.id), { kind: 'text-button' })) : null,
      card.reasons.length ? b('ul', '', ...card.reasons.map(reason => b('li', '', reason))) : null,
      job.description ? b('details', '', b('summary', '', 'Posting description'),
        b('div', 'panel-body description', job.description)) : null,
      jobActions));
  const contacts = people.length ? people.map(person => b('div', 'stack',
    b('div', '', b('h3', '', link(person.name, person.url)),
      help(`${text(person.role)} · ${text(person.state)} · thread #${person.thread}`),
      person.reason ? help(person.reason) : null),
    outcomeForm(job.id, person.thread, events.filter(event => !['applied', 'interview'].includes(event)), 'Record contact outcome')))
    : [help('Add a contact you know at this company or search LinkedIn.'),
      ...card.links.map(([label, url]) => link(label, url))];
  // The acceptance check only reads invitations the CLI sent; hand-logged ones stay manual.
  const waiting = people.filter(person => person.waiting);
  const checkable = waiting.some(person => state.data.prospects.some(
    prospect => prospect.id === person.prospect_id && prospect.status === 'connection_sent'));
  const allWaiting = !drafts.length && people.length > 0 && waiting.length === people.length;
  const waitingHelp = checkable
    ? 'Check accepted invitations to prepare the referral request once someone accepts.'
    : 'After someone accepts, record Invitation accepted on that contact to prepare the referral request.';
  const checkAction = () => checkable ? b('div', 'actions', basicAction('check-replies')) : null;
  return b('div', 'job-detail', b('div', 'stack', detail,
    ...drafts.map(draft => draftCard(draft, job.id)),
    !drafts.length ? panel('Open drafts', null, allWaiting
      ? empty('Waiting for acceptance', waitingHelp, checkAction())
      : empty('No open drafts',
        'Prepare outreach after adding a contact or recording an invitation acceptance.')) : null),
  b('div', 'stack', panel('Contacts', null, b('div', 'panel-body stack', ...contacts,
    ...card.existing.map(person => b('div', '', link(person.name, person.url), help(`Existing conversation · ${text(person.state)}`))),
    waiting.length && !allWaiting ? b('div', 'stack', help(waitingHelp), checkAction()) : null)),
  ['rejected', 'dismissed'].includes(job.status) ? null : referralSearch(job),
  addContactForm({ company: job.company, job: job.id }),
  commandForm('draft-job', [['forceNew', 'Prepare a new first touch', 'checkbox']],
    { title: 'Prepare outreach', fixed: { jobId: job.id }, stay: true }),
  outcomeForm(job.id, null, ['applied', 'interview'], 'Record job outcome'),
  confirmation('Dismiss job', 'Remove this opening from review and cancel its open drafts.',
    'Dismiss job', 'record-outcome', { job: job.id, event: 'dismissed' }, true)));
}
function renderWatchlist() {
  const companies = state.data.watchlist.map(item => {
    const jobs = item.jobs.map(job => b('div', '',
      button(job.title, () => openJob(job.id), { kind: 'text-button' }), help(`Fit score ${job.score}`)));
    const people = item.people.map(person => b('div', '',
      link(person.name, person.profile_url), help(text(person.relationship))));
    if (!jobs.length) jobs.push(help('No open qualifying jobs.'));
    if (!people.length) people.push(help('No known contacts.'),
      ...item.links.map(([label, url]) => link(label, url)));
    return panel(item.company, null, b('div', 'panel-body stack',
      b('div', 'stack', b('h3', '', 'Qualifying jobs'), ...jobs),
      b('div', 'stack', b('h3', '', 'Known contacts'), ...people)));
  });
  return [
    heading('Watchlist', 'Review qualifying jobs and contacts at the companies you track.', basicAction('job-watchlist')),
    ...(companies.length ? companies : [panel('Watched companies', null,
      empty('No companies on the watchlist', 'Add company names to watchlist in jobs_config.json, then refresh data.',
        button('Open Settings', launchSettings)))]),
  ];
}
function activityList() {
  return state.activity.length ? table(['Command', 'Status', 'Started'], state.activity.map(record => [
    button(recordTitle(record), () => {
      state.activityId = record.id;
      updateActivity(true);
    }, { kind: 'text-button' }), status(record.status), time(record.at),
  ])) : empty('No commands run this session', 'Run a workflow action to see progress and output here.');
}
function promptControls(record) {
  if (record.prompt === 'login') {
    return b('div', 'prompt', b('h3', '', 'Finish signing in to LinkedIn'),
      help('In Chrome, sign in and wait for the LinkedIn feed. Then confirm here to save the session.'),
      b('div', 'actions', button('I’m signed in', () => act(() => api.reply('')), { kind: 'button primary' })));
  }
  if (record.prompt === 'search') {
    return b('div', 'prompt', b('h3', '', 'Prospects are queued'),
      help('Choose whether to send invitations now. Chrome stays open until you close the search.'),
      b('div', 'actions', button('Queue only', () => act(() => api.reply('n')), { kind: 'button primary' }),
        button('Send queued invitations', () => act(() => api.reply('y')))));
  }
  return null;
}
function updateActivity(force = false) {
  const detail = document.querySelector('#activity-detail');
  const list = document.querySelector('#activity-list');
  if (!detail || !list) return;
  const record = state.activity.find(item => item.id === state.activityId) || state.activity[0];
  const key = JSON.stringify([record?.id, record?.status, record?.prompt, record?.answered, record?.stopRequested,
    state.activity.map(item => [item.id, item.status])]);
  if (!force && state.activityKey === key) {
    const log = detail.querySelector('pre');
    if (log && record) {
      const atBottom = log.scrollHeight - log.scrollTop - log.clientHeight < 25;
      log.textContent = record.output || 'Waiting for output…';
      if (atBottom) log.scrollTop = log.scrollHeight;
    }
    return;
  }
  state.activityKey = key;
  const focusedLabel = detail.contains(document.activeElement) ? document.activeElement.textContent : null;
  list.replaceChildren(activityList());
  if (!record) {
    detail.replaceChildren();
    return;
  }
  const log = b('pre', 'log', record.output || 'Waiting for output…');
  log.tabIndex = 0;
  log.setAttribute('aria-label', 'Command output');
  const stopping = record.stopRequested && record.status === 'running';
  const stop = record.status === 'running'
    ? button(stopping ? 'Stopping…' : record.command === 'search' && record.answered ? 'Close search' : 'Stop command',
      () => act(() => api.stop()), { kind: 'button danger' }) : null;
  if (stop) stop.disabled = stopping;
  const prompt = promptControls(record);
  const previewed = record.command === 'connect-for-job' && !record.send && record.status === 'completed';
  detail.replaceChildren(panel(recordTitle(record),
    record.status === 'failed' ? `Exit code ${record.code ?? 'unavailable'}`
      : previewed ? 'Nothing was sent. To invite people, open the job and choose Send invitations.' : null,
    b('div', '', prompt ? b('div', 'panel-body', prompt) : null, log),
    b('div', 'actions', status(record.status), stop,
      record.jobId ? button(`Open job #${record.jobId}`, () => openJob(record.jobId)) : null,
      button('Copy output', () => act(async () => { await api.copy(record.output); showNotice('Output copied.'); })))));
  if (focusedLabel) [...detail.querySelectorAll('button')].find(control => control.textContent === focusedLabel)?.focus();
}
function renderActivity() {
  const list = b('div', '');
  const detail = b('div', '');
  list.id = 'activity-list';
  detail.id = 'activity-detail';
  return [heading('Activity', 'Follow command output and complete browser prompts.'),
    b('div', 'stack', panel('Recent commands', 'Commands run since opening Outreach Desk.', list), detail)];
}
async function pick(kind) {
  await act(async () => {
    const settings = await api.pick(kind);
    const changed = state.settings.workspace !== settings.workspace || state.settings.python !== settings.python;
    state.settings = settings;
    if (changed) {
      state.jobId = null;
      state.inviteLimits = {};
      state.data = emptyData;
      state.loading = true;
      render();
      await refresh();
    }
  });
}
function renderSettings() {
  return [
    heading('Settings', 'Choose the local CLI checkout and sign in where needed.'),
    panel('Workspace', null, b('div', 'panel-body stack',
      b('div', 'settings-row', b('div', '', b('h3', '', 'Outreach checkout'),
        b('p', 'path', state.settings.workspace || 'Choose a folder containing cli.py and the jobs module.')),
      b('div', 'actions', button('Choose folder', () => pick('workspace'), { lock: true }),
        state.settings.workspace ? button('Open folder', () => act(async () => {
          const error = await api.openFolder();
          if (error) throw new Error(error);
        })) : null)),
      b('div', 'settings-row', b('div', '', b('h3', '', 'Python interpreter'),
        b('p', 'path', state.settings.python || 'Python on PATH')),
      button('Choose interpreter', () => pick('python'), { lock: true })),
      b('div', 'actions', pill(state.data.hasOutreachConfig ? 'config.json found' : 'config.json missing',
        state.data.hasOutreachConfig ? 'positive' : 'attention'),
      pill(state.data.hasJobsConfig ? 'jobs_config.json found' : 'Default jobs settings'),
      pill(state.data.databaseExists ? 'state.db found' : 'No state database yet')))),
    panel('Account setup', null, b('div', 'panel-body stack',
      b('div', 'settings-row', b('div', '', b('h3', '', 'LinkedIn'), help('Sign in by hand in Chrome and save the session.')),
        basicAction('login', 'Sign in to LinkedIn')),
      b('div', 'settings-row', b('div', '', b('h3', '', 'Gmail'), help('Connect the configured read-only job-alert source.')),
        basicAction('gmail-login', 'Sign in to Gmail')))),
  ];
}

const renderers = { overview: renderOverview, people: renderPeople, jobs: renderJobs,
  watchlist: renderWatchlist, activity: renderActivity, settings: renderSettings };
function render() {
  for (const control of document.querySelectorAll('button[data-route]')) {
    if (control.dataset.route === state.route) control.setAttribute('aria-current', 'page');
    else control.removeAttribute('aria-current');
  }
  document.querySelector('#breadcrumb').textContent = routes[state.route];
  const workspace = document.querySelector('#workspace-status');
  workspace.textContent = state.settings.workspace ? 'Local workspace' : 'Workspace not selected';
  workspace.dataset.ready = String(Boolean(state.settings.workspace) && !state.error);
  main.setAttribute('aria-busy', String(state.loading));
  const warning = state.error || state.data.settingsError;
  main.replaceChildren(...[
    warning && state.route !== 'activity' ? b('div', 'panel panel-body stack',
      b('h2', '', 'Workspace needs attention'), b('p', 'path', warning),
      b('div', 'actions', button('Open Settings', launchSettings))) : null,
    ...renderers[state.route](),
  ].filter(Boolean));
  if (state.route === 'activity') updateActivity(true);
  updateBusy();
}
function updateBusy() {
  const runIndicator = document.querySelector('#run-indicator');
  runIndicator.hidden = !busy();
  if (busy()) runIndicator.textContent = latest().prompt ? 'Browser input needed' : 'Command running';
  for (const control of document.querySelectorAll('[data-busy]')) control.disabled = busy();
}
function applyActivity(activity) {
  state.activity = activity;
  updateBusy();
  if (state.route === 'activity') updateActivity();
  for (const record of activity) {
    if (record.status !== 'running') afterRun(record);
  }
}
for (const control of document.querySelectorAll('button[data-route]')) {
  control.onclick = () => nav(control.dataset.route);
}
document.querySelector('#run-indicator').onclick = () => {
  state.activityId = latest()?.id;
  nav('activity');
};
document.querySelector('#refresh').onclick = () => refresh();
document.querySelector('.skip').onclick = event => { event.preventDefault(); main.focus(); };
api.onActivity(applyActivity);
act(async () => {
  state.settings = await api.settings();
  applyActivity(await api.activity());
  await refresh();
});
