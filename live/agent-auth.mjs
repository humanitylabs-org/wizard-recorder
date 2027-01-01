// What this service shows at an agent address (wizard-agent-service#1087).
//
// The Wizard Agent Service (its addresses start with /wizard/) no longer opens for the Hermes key. On a box that has an
// owner proof it opens for that proof: WIZARD_OWNER_PROOF_FILE, read on every call so a new proof needs no restart. The
// orb's chats are the owner's own, so an app token can't read them. Any other address (Hermes itself), and a box
// without a proof, gets the agent key as before.
import { readFileSync } from 'node:fs';

export function ownerProof(file = process.env.WIZARD_OWNER_PROOF_FILE) {
  if (!file) return '';
  try { const t = readFileSync(file, 'utf8').trim(); return /^[\x20-\x7e]{32,}$/.test(t) ? t : ''; } catch { return ''; }
}
function isAgentService(url) {
  try { return `${new URL(url).pathname}/`.startsWith('/wizard/'); } catch { return false; }
}
/** fetch options for `url`. fetch would hand a custom header on to wherever a redirect points, so the proof never follows one. */
export function agentAuth(url, { key = '', proofFile } = {}) {
  const proof = isAgentService(url) ? ownerProof(proofFile) : '';
  if (proof) return { headers: { 'X-Wizard-Owner-Proof': proof }, redirect: 'error' };
  return { headers: key ? { Authorization: 'Bearer ' + key } : {} };
}
