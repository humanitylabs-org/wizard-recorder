import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
// Issue #65: an unexpected "not recording" push from the phone is a reason to look, never a Stop in the owner's name.
const source=readFileSync(new URL('./web/app.js',import.meta.url),'utf8');
const body=source.slice(source.indexOf('// Wizard OS phone recorder state'),source.indexOf('// Retry reattaches'));
const stopBody=source.slice(source.indexOf('async function stopRecording('),source.indexOf('async function finishStop('));
function fixture({server='recording',current='live',serverFails=false,info={},captureId='cap-1'}={}){
  const calls=[],diag=[];const engine={captureId,info,session:{getInfo:()=>engine.info}};
  const r={meetingId:'mt_1',engine,phase:'recording',paused:false};
  const ctx={state:{rec:r},PAUSE_LIMIT_MS:1800000,AGENT:'Archimedes',sleep:async()=>{},
    API:{meeting:async(id)=>{calls.push(['meeting',id]);if(serverFails)throw Error('offline');return {id,status:typeof server==='function'?server():server};}},
    WizardApp:{capture:{current:()=>{if(current==='throws')throw Error('no shell');const c=typeof current==='function'?current():current;
      return c==='live'?{id:captureId,active:true,phase:'recording',meta:{}}:c;}}},
    captureDiag:(e,ev,d)=>diag.push(ev),stopRecording:async(o)=>{calls.push(['stopRecording',o]);r.phase='stopping';},
    renderPill(){calls.push(['renderPill']);},renderPillQueue(){},notifyNative(){},live:{pause(){}}};
  vm.createContext(ctx);vm.runInContext(body+';globalThis.T={onNativeState,recheckNativeStop,pausedLabel}',ctx);
  return {ctx,r,engine,calls,diag,stops:()=>calls.filter(c=>c[0]==='stopRecording')};
}
test('not-recording push while the server meeting and the take are live: re-checks, never stops',async()=>{
  const f=fixture();f.ctx.T.onNativeState({recording:false},f.engine);assert.equal(await f.r.recheck,'live');
  assert(f.calls.some(c=>c[0]==='meeting'&&c[1]==='mt_1'));assert.deepEqual(f.stops(),[]);assert.equal(f.r.phase,'recording');
  assert.deepEqual(f.diag,['native_not_recording','native_recheck_live']);
});
test('server meeting already ended (notification Stop): saves it, not in the owner\u2019s name',async()=>{
  const f=fixture({server:'processing'});f.ctx.T.onNativeState({recording:false},f.engine);await f.r.recheck;
  assert.deepEqual(JSON.parse(JSON.stringify(f.stops())),[['stopRecording',{reason:'device_stopped'}]]);
});
test('phone pause limit reached: reason pause_timeout',async()=>{
  const f=fixture({server:'processing'});f.ctx.T.onNativeState({recording:false,pausedMs:1800000,pauseTimeoutMs:1800000},f.engine);await f.r.recheck;
  assert.equal(f.stops()[0][1].reason,'pause_timeout');
});
test('shell no longer holds the take: stops only after every re-check, reason device_stopped',async()=>{
  const f=fixture({current:null});const p=f.ctx.T.recheckNativeStop(f.r,{recording:false});
  assert.equal(f.ctx.T.recheckNativeStop(f.r,{recording:false}),p,'one re-check at a time');await p;
  assert.equal(f.calls.filter(c=>c[0]==='meeting').length,4);assert.equal(f.stops().length,1);assert.equal(f.stops()[0][1].reason,'device_stopped');
});
test('a later push that says recording again ends the re-check without a stop',async()=>{
  let n=0;const f=fixture({current:()=>++n<3?null:'live'});f.ctx.T.onNativeState({recording:false},f.engine);
  assert.equal(await f.r.recheck,'live');assert.deepEqual(f.stops(),[]);
});
test('shell and server both unreachable: unsure is not a stop',async()=>{
  const f=fixture({current:'throws',serverFails:true});f.ctx.T.onNativeState({recording:false},f.engine);
  assert.equal(await f.r.recheck,'live');assert.deepEqual(f.stops(),[]);
});
test('owner Stop after a push wins: the re-check finds the meeting stopping and does nothing',async()=>{
  const f=fixture();f.ctx.T.onNativeState({recording:false},f.engine);f.r.phase='stopping';assert.equal(await f.r.recheck,'gone');assert.deepEqual(f.stops(),[]);
});
test('orb loan: paused pill says talking to the agent; an app loan names the app; a plain pause says Paused',()=>{
  const f=fixture();f.ctx.T.onNativeState({recording:true,paused:true,handoffId:'orb-event-1'},f.engine);
  assert.equal(f.r.paused,true);assert.deepEqual(f.stops(),[]);assert.equal(f.ctx.T.pausedLabel(f.r),'Paused \u00b7 talking to Archimedes');
  f.r.loanId=null;f.engine.info={phase:'handoff',meta:{handoffs:[]}};assert.equal(f.ctx.T.pausedLabel(f.r),'Paused \u00b7 talking to Archimedes');
  f.engine.info={phase:'paused',meta:{handoffs:[{id:'app-1',status:'paused',kind:'app-take',source:'wizard-notes'}]}};
  assert.equal(f.ctx.T.pausedLabel(f.r),'Paused \u00b7 Notes is using the mic');
  f.engine.info={phase:'paused',meta:{handoffs:[{id:'orb-1',status:'captured',endedAt:1}]}};assert.equal(f.ctx.T.pausedLabel(f.r),'Paused');
  f.ctx.T.onNativeState({recording:true,paused:false},f.engine);assert.equal(f.r.paused,false);assert.equal(f.r.loanId,null);
});
test('the owner\u2019s Stop ends the meeting at once with reason user',async()=>{
  const calls=[];const engine={async stop(){calls.push('engine.stop');return {meta:{}};},uploader:{drain:async()=>{}},finalSeq:{me:3},async acknowledge(){calls.push('ack');}};
  const r={meetingId:'mt_1',engine,phase:'recording'};
  const ctx={clearTimeout,state:{rec:r,current:null},document:{querySelector:()=>null},live:{stop(){}},renderPill(){},renderAskBar(){},loadMeetings(){},toast(){},endRecSession(){calls.push('end');},
    API:{stop:async(id,b)=>{calls.push(['stop',id,b.reason]);return {id};}},stoppedHere:null,setCurrent(){},loadMeeting(){},recordingSaveFailed:(r,e)=>{throw e;}};
  vm.createContext(ctx);vm.runInContext('var stoppedHere;'+stopBody+';globalThis.stop=stopRecording',ctx);
  await ctx.stop({type:'click'});
  assert.deepEqual(JSON.parse(JSON.stringify(calls)),['engine.stop',['stop','mt_1','user'],'ack','end']);
  assert.match(source,/class: 'stop', type: 'button'[^\n]*onclick: stopRecording \}/,'Stop button still calls stopRecording directly');
});
