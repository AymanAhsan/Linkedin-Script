'use strict';

const prospectStatuses = ['queued', 'connection_sent', 'connected', 'messaged', 'replied', 'manual', 'email_required'];
const jobStatuses = ['new', 'review', 'rejected', 'applied', 'interview', 'dismissed'];
const events = ['connection_requested', 'accepted', 'message_sent', 'replied', 'referral_submitted',
  'applied', 'interview', 'follow_up_sent', 'dismissed'];
const kinds = ['engineer', 'recruiter'];

const option = (key, flag, type = 'text', values) => ({ key, flag, type, values });
const argument = (key, type = 'text', values) => ({ key, type, values, required: true });
const commands = {
  login: [],
  search: [],
  continue: [],
  'connect-for-job': [argument('jobId', 'id'), option('limit', '--limit', 'id'), option('send', '--send', 'boolean')],
  'check-replies': [],
  'send-messages': [],
  'message-connections': [option('limit', '--limit', 'id'), option('dryRun', '--dry-run', 'boolean')],
  'daily-sequence': [],
  view_queue: [option('statuses', '--status', 'list', prospectStatuses)],
  'sync-jobs': [option('dryRun', '--dry-run', 'boolean'), option('source', '--source'), option('emlDir', '--eml-dir')],
  'add-job': [
    argument('url', 'url'), option('title', '--title'), option('company', '--company'),
    option('location', '--location'), option('descriptionFile', '--description-file'),
    option('deadline', '--deadline', 'date'), option('force', '--force', 'boolean'),
  ],
  'view-jobs': [option('statuses', '--status', 'list', jobStatuses)],
  'review-jobs': [option('job', '--job', 'id')],
  'edit-draft': [argument('draftId', 'id'), { ...option('text', '--text'), required: true }],
  'record-outcome': [argument('event', 'choice', events), option('job', '--job', 'id'),
    option('thread', '--thread', 'id'), option('note', '--note')],
  'add-contact': [
    argument('name'), argument('profileUrl', 'linkedin'),
    { ...option('company', '--company'), required: true }, option('job', '--job', 'id'),
    option('title', '--title'), option('kind', '--kind', 'choice', kinds),
    option('connected', '--connected', 'boolean'), option('verified', '--verified', 'boolean'),
    option('ccny', '--ccny', 'boolean'), option('mutual', '--mutual'), option('team', '--team'),
  ],
  'confirm-contact': [
    argument('prospectId', 'id'), { ...option('company', '--company'), required: true },
    option('kind', '--kind', 'choice', kinds), option('mutual', '--mutual'),
    option('team', '--team'), option('ccny', '--ccny', 'boolean'),
  ],
  'set-company-policy': [
    argument('company'), { ...option('referral', '--referral-before-apply', 'choice', ['yes', 'no']), required: true },
    { ...option('evidence', '--evidence'), required: true },
  ],
  'job-watchlist': [],
  'gmail-login': [],
  'draft-job': [argument('jobId', 'id'), option('forceNew', '--force-new', 'boolean')],
};

function verifiedUrl(value, linkedInOnly = false) {
  let url;
  try {
    url = new URL(value);
  } catch {
    throw new Error('Enter a valid web URL.');
  }
  if (!['https:', 'http:'].includes(url.protocol) || url.username || url.password) {
    throw new Error('Use an HTTP or HTTPS link without credentials.');
  }
  if (linkedInOnly && (url.protocol !== 'https:' || !/(^|\.)linkedin\.com$/i.test(url.hostname)
    || !url.pathname.startsWith('/in/'))) {
    throw new Error('Enter a LinkedIn profile URL.');
  }
  return url.href;
}

function checkedValue(field, raw) {
  const invalid = () => { throw new Error(`Invalid value for ${field.key}.`); };
  if (field.type === 'boolean') {
    if (typeof raw !== 'boolean') invalid();
    return raw;
  }
  if (field.type === 'list') {
    if (!Array.isArray(raw) || !raw.every(value => field.values.includes(value))) invalid();
    return [...new Set(raw)];
  }
  if (!['string', 'number'].includes(typeof raw)) invalid();
  const value = String(raw).trim();
  if (!value || value.length > 10000 || value.includes('\0')) invalid();
  if (field.type === 'id' && (!/^\d+$/.test(value) || !Number.isSafeInteger(Number(value)) || Number(value) < 1)) invalid();
  if (field.type === 'choice' && !field.values.includes(value)) invalid();
  if (field.type === 'date' && !/^\d{4}-\d{2}-\d{2}$/.test(value)) invalid();
  if (field.type === 'url' || field.type === 'linkedin') return verifiedUrl(value, field.type === 'linkedin');
  if (!field.flag && value.startsWith('-')) invalid();
  return value;
}

function commandArguments(name, parameters = {}) {
  if (!Object.hasOwn(commands, name) || !parameters || typeof parameters !== 'object' || Array.isArray(parameters)) {
    throw new Error('Unknown command.');
  }
  const schema = commands[name];
  if (Object.keys(parameters).some(key => !schema.some(field => field.key === key))) {
    throw new Error('Unknown command option.');
  }
  const args = [name];
  if (name === 'review-jobs') args.push('--no-interactive');
  for (const field of schema) {
    const raw = parameters[field.key];
    if (raw === undefined || raw === null || raw === '') {
      if (field.required) throw new Error(`${field.key} is required.`);
      continue;
    }
    const value = checkedValue(field, raw);
    if (field.type === 'boolean') {
      if (value) args.push(field.flag);
    } else if (field.type === 'list') {
      args.push(...value.map(item => `${field.flag}=${item}`));
    } else {
      args.push(field.flag ? `${field.flag}=${value}` : value);
    }
  }
  return args;
}

module.exports = { commandArguments, verifiedUrl };
