// wizard-agent-service#1087: the Agent Service refused the orb, Ask and Send, which sent it the Hermes key.
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs'; import http from 'node:http'; import os from 'node:os'; import path from 'node:path';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { agentAuth } from './agent-auth.mjs';

const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'agent-auth-'));
test.after(() => fs.rmSync(dir, { recursive: true, force: true }));
const proofFile = path.join(dir, 'proof');
const SERVICE = 'http://127.0.0.1:8923/wizard/hermes', HERMES = 'http://127.0.0.1:8865';
const key = 'hermes-key', bearer = { headers: { Authorization: 'Bearer hermes-key' } };

test('the proof goes to the Agent Service only, is read on every call and follows no redirect', () => {
  fs.writeFileSync(proofFile, 'a'.repeat(64) + '\n');
  assert.deepEqual(agentAuth(SERVICE, { key, proofFile }), { headers: { 'X-Wizard-Owner-Proof': 'a'.repeat(64) }, redirect: 'error' });
  fs.writeFileSync(proofFile, 'b'.repeat(64));
  assert.equal(agentAuth('http://127.0.0.1:8923/wizard/v1/agents', { key, proofFile }).headers['X-Wizard-Owner-Proof'], 'b'.repeat(64));
  for (const url of [HERMES, HERMES + '/wizardry', 'not an address']) assert.deepEqual(agentAuth(url, { key, proofFile }), bearer);
});
test('without a proof the agent key is sent as before', () => {
  const short = path.join(dir, 'short'); fs.writeFileSync(short, 'too short');
  for (const file of ['', short, path.join(dir, 'missing')]) assert.deepEqual(agentAuth(SERVICE, { key, proofFile: file }), bearer);
  assert.deepEqual(agentAuth(SERVICE, { proofFile: '' }), { headers: {} });
});

const listen = async (handler) => { const s = http.createServer(handler); await new Promise((r) => s.listen(0, '127.0.0.1', r)); return s; };
const until = async (read) => { for (let i = 0; i < 100; i++) { const v = await read().catch(() => null); if (v) return v; await new Promise((r) => setTimeout(r, 100)); } throw new Error('timed out'); };
test('the running service lists agents, asks and sends a recording with the proof alone', async (t) => {
  const proof = 'c'.repeat(64); fs.writeFileSync(proofFile, proof);
  const refused = [], opened = [];
  const agent = await listen(async (req, res) => {
    for await (const _ of req) { /* drain */ }
    const answer = (status, body) => { res.writeHead(status, { 'content-type': 'application/json' }); res.end(JSON.stringify(body)); };
    const route = `${req.method} ${req.url.split('?')[0]}`;
    if (req.headers['x-wizard-owner-proof'] !== proof) { refused.push(route); return answer(401, { error: 'owner_required' }); }
    opened.push(route);
    if (req.url.startsWith('/wizard/v1/agents')) return answer(200, { agents: [{ id: 'hermes', label: 'Hermes', privacy: 'standard', status: 'running' }] });
    if (req.method === 'POST') return answer(200, { run_id: 'run-1' });
    return answer(200, { run_id: 'run-1', status: 'completed', output: 'It is noon' });
  });
  const meetings = await listen((_, res) => res.end(JSON.stringify({ id: 'meet1', title: 'Talk', started_at: '2026-01-01T00:00:00Z', segments: [{ text: 'hello' }], meetings: [] })));
  const free = await listen(() => {}); const port = free.address().port; await new Promise((r) => free.close(r));
  const api = `http://127.0.0.1:${agent.address().port}/wizard/hermes`, data = path.join(dir, 'data');
  const child = spawn(process.execPath, ['server.mjs'], { cwd: path.dirname(fileURLToPath(import.meta.url)), stdio: 'ignore',
    env: { PATH: process.env.PATH, HOME: dir, TINFOIL_API_KEY: 'x', MIZEL_LIVE_REQUIRE_AGENT: '1', WIZARD_OWNER_PROOF_FILE: proofFile, WIZARD_API_URL: api, WIZARD_ORB_API_URL: api,
      MIZEL_LIVE_PORT: String(port), MIZEL_LIVE_DATA: data, MEETINGS_PORT: String(meetings.address().port) } });
  t.after(() => { child.kill(); for (const s of [agent, meetings]) { s.closeAllConnections(); s.close(); } });
  const origin = `http://127.0.0.1:${port}`, get = async (p) => (await fetch(`${origin}/mizel-live${p}`)).json();
  const post = (p, body) => fetch(`${origin}/mizel-live${p}`, { method: 'POST', headers: { Origin: origin }, body: JSON.stringify(body) });
  assert.equal((await until(() => get('/live-health'))).agentConnected, true);
  assert.deepEqual((await get('/agents')).agents.map((a) => a.id), ['hermes']);
  assert.equal((await post('/manual-ask', { meetingId: 'meet1', text: 'What time is it?' })).status, 202);
  await post('/send', { meetingId: 'meet1', agent: 'hermes' });
  await until(async () => (await get('/sends')).sends[0]?.status === 'sent');
  const ask = await until(async () => Object.values(JSON.parse(fs.readFileSync(path.join(data, 'state.json'))).asks).find((a) => a.status !== 'working'));
  assert.equal(ask.answer, 'It is noon');
  assert.deepEqual(refused, []);
  assert.ok(opened.includes('POST /wizard/hermes/v1/runs') && opened.includes('GET /wizard/hermes/v1/runs/run-1'));
});
