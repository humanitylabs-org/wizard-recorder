// One phone notification for a recording still unsent after 10 minutes (wizard-recorder#51): live/due-notify.mjs.
import test from 'node:test';
import assert from 'node:assert/strict';
import { cleanBase, waiting, notifyArgs, post, NOTIFY_AFTER_MS } from './due-notify.mjs';

const now = Date.parse('2026-12-07T12:00:00Z');
const ago = (ms) => new Date(now - ms).toISOString();

test('only a recording that waited 10 minutes, unsent, not notified and not being sent notifies', () => {
  const due = {
    mt_old: { agent: 'private', at: ago(NOTIFY_AFTER_MS + 1000) },
    mt_new: { agent: 'private', at: ago(NOTIFY_AFTER_MS - 1000) },
    mt_told: { agent: 'private', at: ago(3600e3), notifiedAt: ago(1000) },
    mt_sent: { agent: 'private', at: ago(3600e3) },
    mt_busy: { agent: 'private', at: ago(3600e3) },
    mt_none: { agent: 'none', at: ago(3600e3) },
    mt_failed_now: { agent: 'private', at: ago(3600e3), notifyFailedAt: ago(60e3) },
    mt_failed_long: { agent: 'private', at: ago(3600e3), notifyFailedAt: ago(6 * 60e3) },
  };
  const got = waiting(due, { now, delivered: { mt_sent: 'send_1' }, leases: { mt_busy: { at: now - 5000 } } });
  assert.deepEqual(got.sort(), ['mt_failed_long', 'mt_old']);
  assert.deepEqual(waiting({ mt_x: { agent: 'private', at: ago(30e3) } }, { now, afterMs: 20e3 }), ['mt_x'], 'the wait is configurable for QA');
});

test('the item says what waits, is tagged for Recorder, and its tap sends that meeting', () => {
  const a = notifyArgs({ meetingId: 'mt_abc', title: 'Weekly sync', agentLabel: 'Private agent', base: 'https://wizard.example.com/mizel/' });
  assert.equal(a.title, 'Meeting ready to send to Private agent');
  assert.match(a.message, /Weekly sync.*hasn’t reached your Private agent yet/);
  assert.equal(a.app, 'mizel');
  assert.equal(a.link, 'https://wizard.example.com/mizel/live/?send=mt_abc#/m/mt_abc');
  assert.equal(notifyArgs({ meetingId: 'mt_abc', title: 'x', agentLabel: 'Private agent' }).link, undefined, 'no address yet: a tap opens Recorder');
});

test('only a plain https address is kept as the tap link base', () => {
  assert.equal(cleanBase('https://wizard.example.com/mizel/'), 'https://wizard.example.com/mizel/');
  assert.equal(cleanBase('https://wizard.example.com:8443/mizel/live/index.html'), 'https://wizard.example.com:8443/mizel/live/');
  for (const bad of ['http://box/mizel/', 'https://u:p@box/', 'https://box/?q=1', 'https://box/#x', 'javascript:alert(1)', 42, '']) assert.equal(cleanBase(bad), null, String(bad));
});

test('posts one MCP notify call and reads whether Notifications took it', async () => {
  const seen = [];
  const ok = await post('http://notifications:8080/mcp', { title: 't' }, { fetchImpl: async (url, o) => { seen.push([url, JSON.parse(o.body)]); return { ok: true, text: async () => 'event: message\ndata: {"jsonrpc":"2.0","id":1,"result":{"content":[]}}' }; } });
  assert.equal(ok, true);
  assert.equal(seen[0][0], 'http://notifications:8080/mcp');
  assert.deepEqual(seen[0][1].params, { name: 'notify', arguments: { title: 't' } });
  assert.equal(await post('u', {}, { fetchImpl: async () => ({ ok: true, text: async () => '{"result":{"isError": true}}' }) }), false);
  assert.equal(await post('u', {}, { fetchImpl: async () => ({ ok: false, text: async () => '' }) }), false);
});
