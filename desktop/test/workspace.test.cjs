'use strict';

const test = require('node:test');
const assert = require('node:assert/strict');
const { commandArguments, verifiedUrl } = require('../commands.cjs');
const { summarize } = require('../overview.js');

test('command parameters become only the configured arguments', () => {
  assert.deepEqual(commandArguments('message-connections', { limit: '3', dryRun: true }),
    ['message-connections', '--limit=3', '--dry-run']);
  assert.deepEqual(commandArguments('view_queue', { statuses: ['queued', 'manual', 'queued'] }),
    ['view_queue', '--status=queued', '--status=manual']);
  assert.deepEqual(commandArguments('review-jobs', { job: 8 }),
    ['review-jobs', '--no-interactive', '--job=8']);
  assert.deepEqual(commandArguments('edit-draft', { draftId: 9, text: '--thread=4\nDraft content' }),
    ['edit-draft', '9', '--text=--thread=4\nDraft content']);
  assert.throws(() => commandArguments('review-jobs', { db: 'other.db' }), /Unknown command option/);
  assert.throws(() => commandArguments('toString'), /Unknown command/);
  assert.throws(() => commandArguments('draft-job', { jobId: -1 }), /Invalid value/);
});

test('referral search previews unless sending is requested', () => {
  assert.deepEqual(commandArguments('connect-for-job', { jobId: 4, limit: '3', send: false }),
    ['connect-for-job', '4', '--limit=3']);
  assert.deepEqual(commandArguments('connect-for-job', { jobId: 4, limit: '1', send: true }),
    ['connect-for-job', '4', '--limit=1', '--send']);
  assert.throws(() => commandArguments('connect-for-job', { limit: 1 }), /jobId is required/);
  assert.throws(() => commandArguments('connect-for-job', { jobId: 4, limit: 0 }), /Invalid value/);
  assert.throws(() => commandArguments('connect-for-job', { jobId: 4, send: 'false' }), /Invalid value/);
});

test('external actions accept safe web URLs and validate LinkedIn profile addresses', () => {
  assert.equal(verifiedUrl('https://www.linkedin.com/in/example/', true), 'https://www.linkedin.com/in/example/');
  assert.throws(() => verifiedUrl('file:///C:/test.txt'), /HTTP or HTTPS/);
  assert.throws(() => verifiedUrl('javascript:alert(1)'), /HTTP or HTTPS/);
  assert.throws(() => verifiedUrl('https://user:password@example.test'), /without credentials/);
  assert.throws(() => verifiedUrl('https://linkedin.com.example.test/in/person', true), /LinkedIn profile/);
});

test('overview distinguishes accepted connections and replies and avoids duplicating a logged first message', () => {
  const prospects = [
    { id: 1, status: 'manual', connection_sent_at: '2026-11-14T11:00:00' },
    { id: 2, status: 'manual', connection_sent_at: '2026-11-14T11:00:00',
      connected_at: '2026-11-18T09:00:00', messaged_at: '2026-11-20T11:00:00' },
    { id: 3, status: 'connected', connected_at: '2026-03-14T11:00:00' },
    { id: 4, status: 'replied', messaged_at: '2026-11-18T08:00:00' },
  ];
  const events = [
    { id: 11, event: 'accepted', prospect_id: 2, at: '2026-11-18T09:00:00' },
    { id: 12, event: 'message_sent', prospect_id: 2, at: '2026-11-20T11:00:00' },
    { id: 13, event: 'follow_up_sent', prospect_id: 2, at: '2026-11-23T11:00:00' },
    { id: 14, event: 'replied', prospect_id: 2, at: '2026-11-24T11:00:00' },
  ];
  const result = summarize(prospects, events, new Date(2026, 10, 28));
  assert.deepEqual(result.recent.map(row => row.id), [2]);
  assert.deepEqual(result.pending.map(row => row.id), [1]);
  assert.deepEqual(result.sent.map(row => row.id), [13, 12, 4]);
  assert.deepEqual(result.replies.map(row => row.id), [14, 4]);
  assert.equal(result.replies[1].at, null);
});
