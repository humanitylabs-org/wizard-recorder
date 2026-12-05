// Meeting-side projection only. This module NEVER submits a Wizard message/run.
import fs from 'node:fs';
import path from 'node:path';
const id = v => typeof v === 'string' && /^[A-Za-z0-9_-]{1,160}$/.test(v);
const messageId = v => id(v) || (Number.isSafeInteger(v)&&v>=0);
// The Wizard Agent Service serves a sent file's marker as [WIZARD_FILE_CHIPS_V1] (projectWizardFileMarkers); the
// stored [WIZARD_FILES_V1] form is read too. Before 0.2.15 only the stored form was read, so no ask ever bound.
function audioReferences(message) {
  const text=typeof message.content==='string'?message.content:JSON.stringify(message.content||'');
  const ids=[];
  for(const match of text.matchAll(/\[(WIZARD_FILES_V1|WIZARD_FILE_CHIPS_V1)\]\s*(\[[\s\S]*?\])\s*\[\/\1\]/g)){
    try{for(const f of JSON.parse(match[2]))if(f&&f.id!=null)ids.push(f.id);}catch{/* not a file list */}
  }
  return ids;
}
// A finished ask whose original message never binds stops reading the thread after this many tries
// (wizard-agent-service issue 761: five finished asks re-read their run and thread every 5 s for good).
export const BIND_TRIES=3;
const statuses = ['paused','captured','queued','failed','unconfirmed','sent','cancelled','local'];
export class OrbEvents {
  constructor(file) {
    this.file=file; this.rows={}; this.refreshing=false;
    if(fs.existsSync(file)) this.rows=JSON.parse(fs.readFileSync(file,'utf8')); // corruption must not erase history
  }
  save(rows) {
    fs.mkdirSync(path.dirname(this.file),{recursive:true,mode:0o700});
    const tmp=this.file+'.tmp', fd=fs.openSync(tmp,'w',0o600);
    try {fs.writeFileSync(fd,JSON.stringify(rows));fs.fsyncSync(fd);}finally{fs.closeSync(fd);}
    fs.renameSync(tmp,this.file);
    const dir=fs.openSync(path.dirname(this.file),'r');try{fs.fsyncSync(dir);}finally{fs.closeSync(dir);}
    this.rows=rows;
  }
  upsert(value) {
    if(!value || !id(value.id)||!id(value.meetingId)||!id(value.captureId)||!Number.isFinite(value.atMediaMs)||value.atMediaMs<0||!Number.isSafeInteger(value.clientRevision)||value.clientRevision<1||!statuses.includes(value.status)) throw Error('Invalid orb event');
    const old=this.rows[value.id];
    for(const key of ['meetingId','captureId','atMediaMs','voiceTakeId','deliveryKey','threadId','runId','audioFileId','agent']) if(old?.[key]!=null && value[key]!=null && old[key]!==value[key]) throw Error('Orb event identity conflict: '+key);
    if(old && value.clientRevision<=old.clientRevision) return old;
    const row={...(old||{}),id:value.id,meetingId:value.meetingId,captureId:value.captureId,atMediaMs:value.atMediaMs,clientRevision:value.clientRevision,revision:(old?.revision||0)+1};
    for(const key of ['voiceTakeId','deliveryKey','threadId','runId','audioFileId']) if(value[key]!=null){if(!id(value[key]))throw Error('Invalid '+key);row[key]=value[key];}
    // Caller IDs are hints, never proof of an accepted message. Only refresh binds them.
    if(value.userMessageId!=null && !messageId(value.userMessageId))throw Error('Invalid message id');
    if(value.agent!=null){if(value.agent!==''&&!id(value.agent))throw Error('Invalid agent');row.agent=value.agent;}
    row.steered=value.steered===true;
    for(const key of ['pausedAt','endedAt']) if(value[key]!=null){if(!Number.isSafeInteger(value[key])||value[key]<0)throw Error('Invalid '+key);row[key]=value[key];}
    row.pausedByHandoff=value.pausedByHandoff===true;
    row.question=typeof value.question==='string'?value.question.slice(0,64000):old?.question||'';
    row.status=old?.status==='answered'?'answered':value.status;
    if(old?.status==='cancelled' && row.status!=='cancelled')throw Error('Cancelled event cannot be sent');
    row.updatedAt=new Date().toISOString();
    this.save({...this.rows,[row.id]:row});return row;
  }
  list(mid) {return Object.values(this.rows).filter(r=>r.meetingId===mid).sort((a,b)=>a.atMediaMs-b.atMediaMs||a.id.localeCompare(b.id));}
  async refresh(readRun, readMessages, verifyDelivery) {
    if(this.refreshing)return;this.refreshing=true;
    try {for(const row of Object.values(this.rows)) {
      if(!row.runId||!row.threadId||!row.deliveryKey||row.status==='cancelled'||row.steered)continue;
      // A finished ask with nothing left to bind is never read again (no run read, no thread read).
      const ended=row.status==='answered'||row.runTerminal;
      const unbound=!row.userMessageId&&row.audioFileId&&readMessages&&(row.bindTries||0)<BIND_TRIES;
      if(ended&&!unbound)continue;
      try {
        // Verify against server-owned admission, before reading selected thread history.
        // A steer flag cannot authorize projection of another request's response.
        if(verifyDelivery && !(await verifyDelivery(row)))continue;
        const run=await readRun(row.runId,row);
        if((run.session_id||run.sessionId)!==row.threadId)continue;
        if(!verifyDelivery && run.idempotency_key!==row.deliveryKey)continue;
        if(run.idempotency_key && run.idempotency_key!==row.deliveryKey)continue;
        // The thread is read to bind the ask's own message once its run has ended (the message is in the thread by
        // then), not on every 5 s tick while it runs; a try that finds no single match counts towards BIND_TRIES.
        if(unbound && !messageId(run.user_message_id) && (ended||['completed','failed','cancelled','interrupted'].includes(run.status))){
          const messages=await readMessages(row);
          if(this.rows[row.id].clientRevision!==row.clientRevision)continue;
          const matches=messages.complete===false?[]:messages.filter(m=>m.role==='user'&&audioReferences(m).includes(row.audioFileId));
          const current=this.rows[row.id];
          if(matches.length===1&&messageId(matches[0].id??matches[0].message_id)){
            this.save({...this.rows,[row.id]:{...current,userMessageId:matches[0].id??matches[0].message_id,revision:current.revision+1}});
          } else this.save({...this.rows,[row.id]:{...current,bindTries:(current.bindTries||0)+1}});
        }
        if(row.status==='answered'||row.runTerminal)continue;

        if(!['completed','failed','cancelled','interrupted'].includes(run.status))continue;
        const current=this.rows[row.id];
        if(current.clientRevision!==row.clientRevision || current.status==='cancelled')continue;
        const update={...current,revision:current.revision+1,runTerminal:true,updatedAt:new Date().toISOString(),status:run.status==='completed'?'answered':'failed',answer:run.status==='completed'?String(run.output||'').slice(0,12000):'',error:run.status==='completed'?'':'Existing run ended '+run.status};
        if(messageId(run.user_message_id))update.userMessageId=run.user_message_id;
        if(messageId(run.answer_message_id))update.answerMessageId=run.answer_message_id;
        this.save({...this.rows,[row.id]:update});
      }catch{/* offline: persisted pending link remains retryable after restart */}
    }}finally{this.refreshing=false;}
  }
}
export function discussionMarkdown(rows) {
  const linked=rows.filter(r=>!['cancelled','local','paused'].includes(r.status));
  if(!linked.length)return '';
  const plain=s=>String(s||'').replace(/[\\`*_{}\[\]<>#]/g,'\\$&');
  return '\n\n## Archimedes discussions\n\nAssistant material — not meeting speech or agreed decisions.\n'+linked.map(r=>`\n### ${Math.floor(r.atMediaMs/60000)}:${String(Math.floor(r.atMediaMs/1000)%60).padStart(2,'0')} · ${r.status}\n\n${plain(r.question)||'Question pending transcription'}\n\n${r.threadId?`[Continue in Wizard](/wizard/?session=${encodeURIComponent(r.threadId)})`:'Delivery pending'}${r.answer?'\n\nAssistant answer: '+plain(r.answer):''}\n`).join('');
}
