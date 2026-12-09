// Speaker labels (humanitylabs-org/wizard-recorder#59, switch speaker-labels): the menu entries, status line and
// speaker groups of the recording view. With the switch off the server sends no `speaker_labels`: nothing shows.
import test from 'node:test';
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import vm from 'node:vm';
const source=readFileSync(new URL('./web/app.js',import.meta.url),'utf8');
const body=source.slice(source.indexOf('// Speaker labels (issue #59): menu entries'),source.indexOf('function closeMenu() {'));
const groups=source.slice(source.indexOf('function groupSegments(segs)'),source.indexOf('const SPEAKER = {'));
function h(tag,attrs={},...kids){return {tag,attrs,kids:kids.flat().filter(k=>k!=null&&k!==false)};}
const text=n=>typeof n==='string'?n:n?[n.attrs?.text||'',...(n.kids||[]).map(text)].join(' '):'';
function fixture(){
  const calls=[];
  const ctx={h,icon:n=>({icon:n}),toast:m=>calls.push(['toast',m]),closeMenu(){},setCurrent(){},renderDoc(){},supportsPlaintextOnly:true,
    API:{speakerLabels:async(id,action,b)=>{calls.push([id,action,b]);return {id};}}};
  vm.createContext(ctx);vm.runInContext(body+groups+';globalThis.t={speakerMenuItems,speakerStatus,speakerTag,groupSegments}',ctx);
  return {t:ctx.t,calls};
}
const meeting=(sl)=>({id:'m1',speaker_labels:sl});
const base={available:true,reason:null,state:'idle',progress:0,labelled:false,show_original:false,speakers:[],check:null};
test('switch off: no menu entries, no status line, groups as before',()=>{
  const {t}=fixture();
  assert.equal(t.speakerMenuItems({id:'m1'}).length,0);
  assert.equal(t.speakerStatus({id:'m1'}),null);
  const g=t.groupSegments([{id:'a',source:'me',start_ms:0,end_ms:5000},{id:'b',source:'me',start_ms:5000,end_ms:9000}]);
  assert.equal(g.length,1);assert.equal(g[0].speaker,undefined);
});
test('Label speakers runs the job; without kept audio it is greyed out and says why',async()=>{
  const {t,calls}=fixture();
  const items=t.speakerMenuItems(meeting(base));
  const label=items.find(i=>text(i).includes('Label speakers'));
  assert.ok(label&&!label.attrs.disabled);
  await label.attrs.onclick();assert.equal(JSON.stringify(calls[0].slice(0,2)),JSON.stringify(['m1','']));
  const off=t.speakerMenuItems(meeting({...base,available:false,reason:"This recording's audio wasn't kept"}));
  const grey=off.find(i=>text(i).includes('Label speakers'));
  assert.equal(grey.attrs.disabled,true);assert.equal(grey.attrs.onclick,null);
  assert.match(text(grey),/audio wasn't kept/);
});
test('a running job offers Cancel and shows its progress; a labelled one offers the original back',async()=>{
  const {t,calls}=fixture();
  const running=meeting({...base,state:'running',progress:0.42,stage:'Listening for speakers'});
  const cancel=t.speakerMenuItems(running).find(i=>text(i).includes('Cancel'));
  await cancel.attrs.onclick();assert.equal(JSON.stringify(calls[0].slice(0,2)),JSON.stringify(['m1','cancel']));
  assert.match(text(t.speakerStatus(running)),/Labelling speakers… 42% · Listening for speakers/);
  const done=meeting({...base,state:'done',labelled:true});
  const orig=t.speakerMenuItems(done).find(i=>text(i).includes('Show original labels'));
  await orig.attrs.onclick();assert.equal(JSON.stringify(calls[1]),JSON.stringify(['m1','view',{original:true}]));
  const back=t.speakerMenuItems(meeting({...base,state:'done',labelled:true,show_original:true})).find(i=>text(i).includes('Show speaker labels'));
  assert.ok(back);
});
test('a labelled call shows the self-check line; groups break where the speaker changes',()=>{
  const {t}=fixture();
  const st=t.speakerStatus(meeting({...base,state:'done',labelled:true,check:{agreement_pct:97.6,speakers:3,longest_mixup_s:0.4}}));
  assert.equal(text(st).trim(),'Speaker labels match your call tracks 98% of the time.');
  const g=t.groupSegments([{id:'a',source:'me',start_ms:0,end_ms:5000,speaker:'Speaker 1',speaker_key:'S1'},
    {id:'b',source:'me',start_ms:5000,end_ms:9000,speaker:'Novaire',speaker_key:'S2'}]);
  assert.equal(JSON.stringify(g.map(x=>[x.speaker,x.speakerKey])),JSON.stringify([['Speaker 1','S1'],['Novaire','S2']]));
  const tag=t.speakerTag({id:'m1'},g[1]);assert.equal(tag.attrs.text,'Novaire');assert.equal(tag.attrs.contenteditable,'plaintext-only');
});
