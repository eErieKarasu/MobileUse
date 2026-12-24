"""One visually supervised step for the user's explicitly authorized free draws."""
import sys, json, time, hashlib, os
from pathlib import Path
from datetime import datetime
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from app_automation.apps.browndust2.supervised_navigation import read_navigation_evidence
from app_automation.composition import application_adapter
from core.schemas import Decision, GuardVerdict
from core.settings import load_settings
from mobile.adb import ADB
from mobile.device import MobileRuntime
from perception.freshness import validate_freshness
from perception.screenshot import Screenshot
from runtime.policy import SafetyPolicy
root=Path(__file__).resolve().parents[1]
run=root/'logs/2026-09-09/free_draw_supervised_v2'
run.mkdir(parents=True,exist_ok=True)
settings=load_settings(root/'config.local.yaml')
adb=ADB(settings.device.adb_path, settings.device.serial, settings.device.timeout_seconds)
adb.connect()
device=MobileRuntime(adb)
session_path=run/'session.json'
if session_path.is_file():
 session=json.loads(session_path.read_text())
else:
 session=dict(created=time.time(),inputs=0,serial=adb.serial,last_input_outcome=None)
 session_path.write_text(json.dumps(session))
if session['serial'] != adb.serial: raise ValueError('Device changed')
remaining=settings.limits.max_seconds-(time.time()-session['created'])
if remaining<=0 or session['inputs']>=settings.limits.max_steps: raise ValueError('Supervised session limit reached')
device.set_deadline(time.monotonic()+min(45,remaining))
package='com.neowizgames.game.browndust2'
def event(kind,**kw):
 with (run/'actions.jsonl').open('a') as f:
  f.write(json.dumps(dict(timestamp=datetime.now().astimezone().isoformat(),event=kind,**kw),ensure_ascii=False)+'\n'); f.flush(); os.fsync(f.fileno())
def observe():
 device.assert_foreground(package)
 reference=device.screenshot()
 ref_time=time.time()
 ref_path=run/(str(time.time_ns())+'_reference.png'); ref_path.write_bytes(reference.png)
 samples=[]
 for _ in range(4):
  device.wait(0.6)
  device.assert_foreground(package)
  sample=device.screenshot()
  sample_path=run/(str(time.time_ns())+'_sample.png'); sample_path.write_bytes(sample.png)
  samples.append(dict(path=str(sample_path),sha256=hashlib.sha256(sample.png).hexdigest()))
 device.wait(0.6)
 device.assert_foreground(package)
 s=device.screenshot()
 p=run/(str(time.time_ns())+'.png'); p.write_bytes(s.png)
 meta=dict(path=str(p),time=ref_time,sha256=hashlib.sha256(s.png).hexdigest(),consumed=False,
           reference=str(ref_path),reference_sha256=hashlib.sha256(reference.png).hexdigest(),samples=samples)
 (run/'latest.json').write_text(json.dumps(meta))
 from PIL import Image
 preview=run/'preview.png'; Image.open(p).resize((952,1520)).save(preview)
 Image.open(ref_path).resize((952,1520)).save(run/'reference_preview.png')
 sheet=Image.new('RGB',(1428,1520))
 for i,path in enumerate([ref_path,*[Path(item['path']) for item in samples],p]):
  sheet.paste(Image.open(path).resize((476,760)),((i%3)*476,(i//3)*760))
 sheet.save(run/'motion_review.png')
 event('observation',**meta)
 print(json.dumps(dict(screenshot=str(p),preview=str(preview),width=s.width,height=s.height)))
if sys.argv[1]=='observe': observe()
elif sys.argv[1]=='tap':
 # Coordinates and bounds use the 952 x 1520 preview; map explicitly to original pixels.
 x,y,l,t,r,b=map(int,sys.argv[2:8]); note=sys.argv[8]
 meta=json.loads((run/'latest.json').read_text())
 if meta['consumed'] or not 0<=time.time()-meta['time']<=120: raise ValueError('Reference used or expired; observe again')
 data=Path(meta['path']).read_bytes()
 if hashlib.sha256(data).hexdigest()!=meta['sha256']: raise ValueError('Reference changed')
 reviewed=Screenshot.from_png(data)
 ref_data=Path(meta['reference']).read_bytes()
 if hashlib.sha256(ref_data).hexdigest()!=meta['reference_sha256']: raise ValueError('Reference changed')
 ref=Screenshot.from_png(ref_data)
 samples=[]; sample_paths=[]
 for item in meta.get('samples',[]):
  sample_path=Path(item['path']); sample_data=sample_path.read_bytes()
  if hashlib.sha256(sample_data).hexdigest()!=item['sha256']: raise ValueError('Motion sample changed')
  samples.append(Screenshot.from_png(sample_data)); sample_paths.append(sample_path)
 if (ref.width,ref.height)!=(1904,3040): raise ValueError('Unexpected orientation/size')
 d=Decision.model_validate(dict(move=dict(action='tap',args=dict(x=x*2,y=y*2)),reason=note,observation=note,target=note,target_bounds=dict(left=l*2,top=t*2,right=r*2,bottom=b*2),confidence=1.0,risks=[],completion_evidence=''))
 device.assert_foreground(package)
 current=device.screenshot(); policy=SafetyPolicy(adapter=application_adapter('browndust2')); policy.validate(d,current)
 before=run/(str(time.time_ns())+'_verified.png'); before.write_bytes(current.png)
 # These flags record Codex's explicit review of both saved full screenshots.
 # The CLI never infers that motion is safe just because pixels moved.
 guard=GuardVerdict(allow=True,screen_safe=True,target_safe=True,risks=[],
                    resource='free' if '--free' in sys.argv else 'none', reason=note,
                    completion_verified=False,same_page=True,target_unchanged=True,
                    background_only_change='--background-reviewed' in sys.argv)
 policy.validate_guard(guard)
 event('supervisor_review',decision=d.model_dump(),guard=guard.model_dump(),reference=meta['reference'],
       reviewed=meta['path'],verified=str(before),reviewer='codex_visual_supervisor',remote_guard_used=False)
 navigation=None
 if '--navigation-label' in sys.argv:
  if '--free' in sys.argv: raise ValueError('Navigation exception cannot be used for free draws')
  d=d.model_copy(update={'target':'抽抽乐'})
  navigation=read_navigation_evidence([Path(meta['reference']),Path(meta['path']),before,*sample_paths],
                                     [ref,reviewed,current,*samples],d.target_bounds,'抽抽乐',10)
  event('navigation_ocr',label=navigation.label,boxes=navigation.boxes,fingerprints=navigation.fingerprints)
 try:
  metrics=validate_freshness(ref,reviewed,current,d,guard,settings.limits.pre_action_change_threshold,navigation,reviewed_samples=samples)
 except ValueError as exc:
  event('freshness_rejected',reason=str(exc),verified=str(before))
  raise
 # OCR adds latency. No input if the post-OCR capture has any new screen changes.
 if navigation is not None:
  final=device.screenshot()
  final_path=run/(str(time.time_ns())+'_after_ocr.png'); final_path.write_bytes(final.png)
  validate_freshness(reviewed,current,final,d,guard,settings.limits.pre_action_change_threshold,
                    read_navigation_evidence([Path(meta['path']),before,final_path,*sample_paths],
                                             [reviewed,current,final,*samples],d.target_bounds,'抽抽乐',10),reviewed_samples=samples)

 event('freshness_passed',**metrics)
 device.assert_foreground(package)
 if not 0<=time.time()-meta['time']<=min(120,settings.limits.max_observation_age_seconds): raise ValueError('Reference expired')
 meta['consumed']=True; (run/'latest.json').write_text(json.dumps(meta))
 session['inputs']+=1
 session['last_input_outcome']='unknown'
 session_path.write_text(json.dumps(session))
 event('action_requested',decision=d.model_dump())
 try: device.tap(x*2,y*2)
 except BaseException:
  event('action_result',outcome='unknown'); raise
 session['last_input_outcome']='runtime_returned'
 session_path.write_text(json.dumps(session))
 event('action_result',outcome='runtime_returned')
 device.wait(2)
 observe()
