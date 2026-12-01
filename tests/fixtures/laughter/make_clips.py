"""Synthetic two-person test clips for wizard-recorder#34. Speech: espeak-ng (two voices). Laughter: Wikimedia
Commons 'Laughter(s).ogg' (CC0). Coughs: 'Cough 1.ogg', 'Short coughs.ogg' (public domain). Water: public domain."""
import subprocess, numpy as np, json, sys, wave
R=16000
def load(p, a=None, b=None):
    raw=subprocess.run(['ffmpeg','-v','error','-i',p,'-ac','1','-ar',str(R),'-f','s16le','-'],capture_output=True,check=True).stdout
    x=np.frombuffer(raw,np.int16).astype(np.float32)/32768
    return x[int((a or 0)*R): int(b*R) if b else None]
def say(text, voice):
    raw=subprocess.run(['espeak-ng','-v',voice,'-s','155','--stdout',text],capture_output=True,check=True).stdout
    p='/tmp/s.wav'; open(p,'wb').write(raw); return load(p)
def norm(x, peak=0.5): return x*(peak/max(1e-6,np.abs(x).max()))
def sil(s): return np.zeros(int(s*R),np.float32)
A,B='en-us+m3','en-gb+f4'
LS='/w/src/laughter_s.ogg'
def build(parts):
    out=[]; t=0; truth=[]
    for kind,x in parts:
        if kind in ('laugh','cough','noise'): truth.append((kind, round(t,2), round(t+len(x)/R,2)))
        out.append(x); t+=len(x)/R
    return np.concatenate(out), truth
def save(name, x, truth):
    with wave.open(f'/w/clips/{name}.wav','wb') as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(R); w.writeframes((np.clip(x,-1,1)*32767).astype(np.int16).tobytes())
    json.dump(truth, open(f'/w/clips/{name}.json','w'))
    print(name, round(len(x)/R,1), truth)
short=norm(load(LS,37.0,38.9),0.45); long_=norm(load(LS,52.0,57.2),0.45); mid=norm(load(LS,19.4,20.7),0.45)
cough=norm(load('/w/src/short_coughs.ogg'),0.5); cough2=norm(load('/w/src/cough1.ogg',7.0,9.8),0.5)
x,t=build([('s',say('So I told the board we should create a new clump for the dark telos.',A)),('s',sil(.3)),
  ('laugh',short),('s',sil(.3)),
  ('s',say('That is the funniest thing I have heard all week.',B)),('s',sil(.5)),
  ('s',say('Honestly, I think',A)),('laugh',mid),('s',say('we should do it anyway.',A)),('s',sil(.4)),
  ('laugh',long_),('s',sil(.4)),
  ('s',say('Okay, let us move on to the budget.',B)),('s',sil(.3)),('cough',cough),('s',sil(.3)),
  ('s',say('The budget is fine.',A)),('s',sil(.6))])
save('two_people_laughing',x,t)
x,t=build([('s',sil(.5)),('laugh',norm(load(LS,42.3,46.6),0.45)),('s',sil(.5))])
save('laughter_only',x,t)
water=norm(load('/w/src/water.ogg',0,30),0.05)
x,t=build([('s',say('Good morning. Can you hear me all right?',A)),('s',sil(.4)),('s',say('Yes, loud and clear. Shall we start with the roadmap?',B)),
  ('s',sil(.3)),('cough',cough2),('s',sil(.3)),('s',say('Sure. The first item is the release schedule for next month.',A)),('s',sil(.5)),
  ('s',say('I think we can ship it on the fourteenth.',B)),('s',sil(.6))])
x=x+np.resize(water,len(x))
save('no_laughter',x,t+[('noise',0,round(len(x)/R,2))])
