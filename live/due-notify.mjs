// One phone notification for a finished recording that still waits for its agent (wizard-recorder#51).
//
// A recording for an agent this server may not open (the Private agent) is sent by one of the owner's devices: the
// Recorder screen, the shell's Ready extension or the WizardOS phone app (they all read live/deliveries/due). When
// none of them has sent it after NOTIFY_AFTER_MS, the live service posts ONE item to the box's Notifications app
// (wizard.md `uses: notifications`, the same `notify` door Messenger uses), tagged `app:mizel`, so the phone shows it
// even while locked. Its tap opens the meeting in Recorder with `?send=<id>`, which sends it at once.
//
// The tap link needs Recorder's own https address, which the box can't see: the screen and the Ready extension tell
// the service (POST live/deliveries/base {base}). Until then the item has no link and a tap opens Recorder itself,
// whose page sends every due recording as soon as it is on screen.

export const APP_ID = 'mizel';
export const NOTIFY_AFTER_MS = 10 * 60 * 1000;
export const RETRY_MS = 5 * 60 * 1000;          // a post the Notifications app did not take is tried again after this
const MEETING_ID = /^[A-Za-z0-9_-]{3,64}$/;
const clip = (text, max) => { const t = String(text ?? '').replace(/\s+/g, ' ').trim(); return t.length <= max ? t : `${t.slice(0, max - 1).trimEnd()}…`; };

/** Recorder's own address as the page sees it (e.g. https://wizard.example.com/mizel/), or null. Only plain https, no user,
 * query or fragment; the path always ends with '/'. */
export function cleanBase(value) {
  if (typeof value !== 'string' || value.length > 500 || /[\s\u0000-\u001f]/.test(value)) return null;
  let u; try { u = new URL(value); } catch { return null; }
  if (u.protocol !== 'https:' || !u.hostname || u.username || u.password || u.search || u.hash) return null;
  const p = u.pathname.endsWith('/') ? u.pathname : u.pathname.replace(/[^/]*$/, '');
  return `https://${u.host}${p}`;
}

/** The due recordings that should notify now: waited NOTIFY_AFTER_MS, not notified yet, nobody sending right now,
 * and no failed post in the last RETRY_MS. */
export function waiting(due, { now = Date.now(), afterMs = NOTIFY_AFTER_MS, delivered = {}, leases = {} } = {}) {
  const out = [];
  for (const [mid, d] of Object.entries(due || {})) {
    if (!d || !MEETING_ID.test(mid) || !d.agent || d.agent === 'none' || delivered[mid] || d.notifiedAt) continue;
    const at = Date.parse(d.at || '');
    if (!Number.isFinite(at) || now - at < afterMs) continue;
    if (leases[mid] && now - leases[mid].at < 120000) continue;
    if (d.notifyFailedAt && now - Date.parse(d.notifyFailedAt) < RETRY_MS) continue;
    out.push(mid);
  }
  return out;
}

/** The Notifications `notify` tool's arguments for one waiting recording. */
export function notifyArgs({ meetingId, title, agentLabel, base }) {
  const agent = clip(agentLabel || 'agent', 40);
  const args = {
    title: clip(`Meeting ready to send to ${agent}`, 120),
    message: clip(`\u201c${clip(title || 'Meeting', 80)}\u201d finished and hasn\u2019t reached your ${agent} yet. Tap to send it now.`, 200),
    priority: 'high',
    app: APP_ID,
  };
  const b = cleanBase(base);
  if (b && MEETING_ID.test(meetingId)) args.link = `${b}live/?send=${meetingId}#/m/${meetingId}`;
  return args;
}

/** One MCP tools/call to the Notifications app. True when it took the item. */
export async function post(url, args, { fetchImpl = fetch, timeoutMs = 10000 } = {}) {
  const r = await fetchImpl(url, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Accept: 'application/json, text/event-stream' },
    body: JSON.stringify({ jsonrpc: '2.0', id: 1, method: 'tools/call', params: { name: 'notify', arguments: args } }),
    signal: AbortSignal.timeout(timeoutMs),
  });
  const text = (await r.text()).slice(0, 65536);
  return r.ok && text.includes('"result"') && !/"isError"\s*:\s*true/.test(text);
}
