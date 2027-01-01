"""Host-local Comfy Bridge GPU inventory, operator grants and atomic preferences."""
from pathlib import Path
import contextlib,fcntl,hashlib,json,os,sys,tempfile,time,re,copy
from gpu import ROOT,CONFIG,ID,DEFAULT,smi,resolve,select,permitted
folder=ROOT/".private"/"gpu-pool"
hardware=folder/"hardware.json"
preference=folder/"selection.json"
state=folder/"running.json"
def put(p,obj):
    folder.mkdir(exist_ok=True,parents=True,mode=0o700)
    with tempfile.NamedTemporaryFile("w",dir=folder,delete=False) as f:
        json.dump(obj,f,allow_nan=False,indent=2);f.flush();os.fsync(f.fileno())
    os.replace(f.name,p)
def read(p):return json.loads(p.read_text())
def bus(s):
    parts=s.lower().split(':')
    return f'{int(parts[0],16):04x}:'+':'.join(parts[1:])
def protected(pid):
    try:return not Path('/proc',str(int(pid)),'cgroup').read_text().strip().endswith('/comfy-3d.service')
    except (ValueError,OSError):return True
def activity():
    own=set();foreign=set()
    for uid,pid in smi('compute-apps=gpu_uuid,pid'):
        (foreign if protected(pid) else own).add(uid)
    return own,foreign
def hardware_data():return read(hardware)['gpus']
def base_policy(uid):
    policy=read(CONFIG)
    meta=hardware_data().get(uid)
    if not meta or not meta['allowed'] or policy.get('version')!=1 or not isinstance(policy.get('gpu'),list) or not isinstance(policy.get('protected_gpus'),list):
        raise ValueError("GPU is not authorized for this service")
    select(policy,uid,[(uid,meta['model'])])
    return policy
def config():
    if preference.exists():return read(preference)
    policy,uid,model=resolve()
    return {'version':1,'revision':0,'selected':{uid:1}}
def verify(mapping):
    if not isinstance(mapping,dict) or len(mapping)<1:raise ValueError('Select at least one GPU')
    meta=hardware_data()
    seen={x[0]:x for x in smi('gpu=uuid,name,memory.total,pci.bus_id')}
    for uid,limit in mapping.items():
        m=meta.get(uid);row=seen.get(uid)
        if not row or not m or m['bus']!=bus(row[3]) or row[1]!=m['model']:raise ValueError('GPU identity changed. Refresh the server hardware map.')
        base_policy(uid)
        if type(limit)!=int or limit not in (1,2) or (limit==2 and int(row[2])<81920):raise ValueError("Unsupported concurrency")
    return mapping
def inventory():
    meta=hardware_data();own,other=activity();pref=config()
    active=read(state) if state.exists() else {}
    if active and (not active.get('pid') or not Path('/proc',str(active['pid'])).exists()):active={}
    rows=[]
    for idx,uid,name,addr,used,total,pct in smi('gpu=index,uuid,name,pci.bus_id,memory.used,memory.total,utilization.gpu'):
        busid=bus(addr);m=meta.get(uid,{})
        allowed=m.get('allowed',False) and busid==m['bus'] and name==m['model']
        if allowed:
            try:base_policy(uid)
            except ValueError:allowed=False
        rows.append(dict(index=int(idx),uuid=uid,name=name,bus=busid,slot=str(m.get('label','?')) if m.get('bus')==busid else '?',
            used=int(used),total=int(total),load=int(pct) if pct.isnumeric() else None,allowed=allowed,external=uid in other,
            own=uid in own,limit=pref['selected'].get(uid,0),running=active.get('counts',{}).get(uid,0)))
    return dict(ok=True,revision=pref['revision'],pending=bool(active and active.get('revision')!=pref['revision']),gpus=sorted(rows,key=lambda v:v['slot']))
def save(req):
    with (folder/'write.lock').open('a') as f:
        fcntl.flock(f,fcntl.LOCK_EX)
        old=config()
        if type(req.get('revision'))!=int or old['revision']!=req['revision']:raise ValueError('Settings changed on another client. Refresh.')
        selection=verify(req['selected'])
        _,others=activity()
        if any(u in others and selection[u]>old['selected'].get(u,0) for u in selection):raise ValueError('Selected GPU is now in use by another process.')
        if selection!=old['selected']:
            put(preference,dict(version=1,revision=old['revision']+1,selected=selection))
    return inventory()
def worker_policy(uid):
    m=hardware_data()[uid]
    if not os.environ.get("BRIDGE_WORKER_UUID")==uid or not os.environ.get('CUDA_VISIBLE_DEVICES')==uid or protected(os.getpid()):
        raise RuntimeError("Invalid CUDA worker binding")
    if uid in activity()[1]:raise RuntimeError("Device occupied by another application. Retry on an idle GPU.")
    policy=base_policy(uid)
    return policy,uid,m
if __name__=='__main__':
    try:
        if sys.argv[1:]==['show']:out=inventory()
        elif sys.argv[1:]==['save']:out=save(json.load(sys.stdin))
        else:raise ValueError('Expected show or save')
        print(json.dumps(out))
    except Exception as e:
        print(json.dumps({'ok':False,'error':str(e)[:180]}))
        sys.exit(1)
