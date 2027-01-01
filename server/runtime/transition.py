"""One explicitly requested SOMA transition, with original clips preserved outside the seam."""
import os,sys,json,math
from pathlib import Path
import numpy as np
import torch
from scipy.spatial.transform import Rotation as R

ROOT=Path(os.environ['ROOT'])
sys.path.insert(0,str(ROOT))
RUNTIME=ROOT/'vendor/kimodo'
os.environ.update(HF_HUB_OFFLINE="1",TRANSFORMERS_OFFLINE="1",TEXT_ENCODER_MODE="local",
                  HF_HOME=str(RUNTIME/'cache/huggingface'))
from kimodo.skeleton import SOMASkeleton30,SOMASkeleton77
from kimodo.exports.motion_io import complete_motion_dict,save_kimodo_npz
from kimodo.exports.bvh import save_motion_bvh
from modules.kimodo.infer import save_json,local_encoder,installation,verify_checkpoint
from modules.kimodo.guide import ground_metrics
FPS=30
SK=SOMASkeleton77()
SM=SOMASkeleton30()
NAMES=list(SK.bone_order_names)
REV='54fc563aeaaf819a753d72cc9fdc6713989cdd43'

def tt(a): return torch.tensor(np.ascontiguousarray(a),dtype=torch.float32)
def rv(a): return R.from_matrix(a.reshape(-1,3,3)).as_rotvec().reshape(a.shape[:-2]+(3,))
def mat(x): return R.from_rotvec(x.reshape(-1,3)).as_matrix().reshape(x.shape[:-1]+(3,3)).astype('f')
def yaw(a): return R.from_euler('y',a).as_matrix().astype('f')
def tran(a): return a.swapaxes(-1,-2)
def vecnorm(x): return np.linalg.norm(x,axis=-1)
def mix(a,b,t):
    # Exponential interpolation on the shortest SO(3) arc, never element-wise matrix blends.
    return a @ mat(rv(tran(a) @ b)*t[:,None,None])

def check(r,p):
    if not 1<=len(p)<=9000 or r.shape!=(len(p),77,3,3) or p.shape!=(len(r),3):
        raise ValueError("Expected a bounded SOMA-77 motion")
    if not np.isfinite(p).all() or not np.isfinite(r).all() or np.abs(p).max()>10000:
        raise ValueError("Motion out of bounds")
    if np.max(np.abs(r @ tran(r)-np.eye(3)))>0.002 or np.min(np.linalg.det(r))<.998:
        raise ValueError("A rotation is not on SO(3)")

def native_clip(path,item):
    fps=float(item['fps'])
    if not 1<=fps<=240 or not 1<=item["frames"]<=9000: raise ValueError("Bad frame metadata")
    with np.load(path,allow_pickle=False) as f:
        if item["task"]=="gemx":
            p=f["world_transl"][0].astype('f')
            body=f["world_body_pose"][0].reshape(len(p),76,3)
            g=f["world_global_orient"][0].reshape(len(p),1,3)
            r=mat(np.concatenate([g,body],axis=1))
        else:
            r=f["local_rot_mats"].astype('f');p=f["root_positions"].astype('f')
    check(r,p)
    if item["frames"]!=len(p): raise ValueError("Source count mismatch")
    return r,p

def read_clip(path,item,first,index):
    fps=float(item["fps"])
    r,p=native_clip(path,item)
    if index==-1 and first:index=len(r)-1
    if not 0<=index<len(r):raise ValueError("Cut outside clip")
    lo,hi=(0,index) if first else (index,len(r)-1)
    n=round((hi-lo)*FPS/fps)+1
    if not 4<=n<=9000: raise ValueError("Keep 4 to 9000 frames per side at 30 Hz")
    item.update(source_range=[lo,hi],output_count=n)
    if fps==FPS:return r[lo:hi+1].copy(),p[lo:hi+1].copy()
    at=np.linspace(lo,hi,n);i=at.astype(int);j=np.minimum(hi,i+1);t=at-i
    return mix(r[i],r[j],t).astype('f'),(p[i]+(p[j]-p[i])*t[:,None]).astype('f')

def fk30(r,p):
    gr,xyz,_=SM.fk(SM.from_SOMASkeleton77(tt(r)),tt(p))
    return gr.numpy(),xyz.numpy()

def heading(xyz):
    across=xyz[:,SM.bone_order_names.index('RightLeg')]-xyz[:,SM.bone_order_names.index('LeftLeg')]
    if np.any(vecnorm(across[:,[0,2]])<1e-5):raise ValueError('Degenerate hip direction')
    return np.arctan2(across[:,2],-across[:,0])

def mb(job,r,p,report):
    # Tensor shapes and conventions per NVIDIA MotionBricks SOMA N1 ONNX specification.
    sys.path.insert(0,str(ROOT/'vendor/motionbricks/ort'))
    import onnxruntime as ort
    wd=Path(os.environ["WEIGHTS"])/"motionbricks"/REV
    config=json.loads((wd/"soma_n1.json").read_text())
    if config["joint_names"]!=list(SM.bone_order_names):raise ValueError("Model joint order mismatch")
    gr,xyz=fk30(r,p)
    # Kimodo exports rotations in the standard T-pose. The ONNX wrapper accepts
    # capture-space rotations and internally converts them to standard space.
    with np.load(wd/'soma_model_rig.npz',allow_pickle=False) as rig:
        basis=rig['standard_offsets'] @ tran(rig['capture_offsets'])
    gr=gr @ basis
    hd=heading(xyz)
    near=np.array([1,2,3,3,5,6,7,7])
    da=hd[near]-hd
    dp=p[near]-p
    centered=xyz[:,1:]-p[:,None,:]*np.array([1,0,1],dtype='f')
    feeds={
        "global_root_values":np.column_stack([p,np.cos(hd),np.sin(hd)])[None].astype('f'),
        "local_root_values":np.column_stack([np.arctan2(np.sin(da),np.cos(da))*FPS,dp[:,0]*FPS,dp[:,2]*FPS,p[:,1]])[None].astype('f'),
        "local_poses":np.concatenate([centered.reshape(8,-1),tran(gr[:,:,:,:2]).reshape(8,-1)],axis=1)[None].astype('f'),
        "has_global_root_values":np.ones((1,8),np.int32),
        "has_local_root_values":np.array([[1,1,1,0,1,1,1,0]],np.int32),
        "has_local_poses":np.ones((1,8),np.int32),
        "allowed_pred_num_tokens":np.array([[0,0,1,1,1,1,1,1,1,0,0]],np.int32),
    }
    opt=ort.SessionOptions()
    opt.log_severity_level=3
    opt.intra_op_num_threads=min(8,os.cpu_count() or 1)
    opt.enable_profiling=True
    opt.profile_file_prefix=str(job/"runtime-profile")
    s=ort.InferenceSession(str(wd/config["onnx_filename"]),sess_options=opt,
                           providers=[('CUDAExecutionProvider',{'device_id':0})])
    s.disable_fallback()
    if s.get_providers()[0]!="CUDAExecutionProvider":raise RuntimeError("CUDA provider unavailable")
    pred,n=s.run(["pred_global_motions","pred_num_tokens"],feeds)
    trace=Path(s.end_profiling())
    gpu_ops=[x['args'].get('op_name','') for x in json.loads(trace.read_text()) if x.get('args',{}).get('provider')=='CUDAExecutionProvider']
    if not any('MatMul' in op or 'Gemm' in op or 'Attention' in op for op in gpu_ops):
        raise RuntimeError("CUDA inference could not be confirmed")
    count=int(n.item())
    if not 6<=count<=16:raise ValueError("Bad model length")
    y=pred[0,3:4*count-3]
    if not np.isfinite(y).all():raise ValueError("Invalid model output")
    xy=y[:,92:272].reshape(-1,30,2,3)
    x=xy[:,:,0];x=x/np.maximum(vecnorm(x)[...,None],1e-9)
    z=np.cross(x,xy[:,:,1]);z=z/np.maximum(vecnorm(z)[...,None],1e-9)
    global_rots=np.stack([x,np.cross(z,x),z],axis=-1)
    local=SM.global_rots_to_local_rots(tt(global_rots @ tran(basis)))
    report.update(revision=REV,precision="fp32",tokens=count,cuda_ops=len(gpu_ops),
                  onnxruntime=ort.__version__,timing="model-selected")
    return SM.to_SOMASkeleton77(local).numpy().astype('f'),y[:,:3].copy()

def kim(job,r,p,req,report):
    from hydra.utils import instantiate
    from omegaconf import OmegaConf
    from kimodo.constraints import FullBodyConstraintSet
    from kimodo.tools import seed_everything
    from kimodo.motion_rep.feature_utils import compute_heading_angle
    from filelock import FileLock
    seed_everything(req["seed"])
    with FileLock(RUNTIME/"inference.lock",timeout=0):
        installed=installation(ROOT)
        motion=verify_checkpoint(RUNTIME,installed)
        rev=installed["models"]["mntp"]["revision"]
        encoder=local_encoder(RUNTIME,rev)
        model_path=RUNTIME/"models/motion"
        conf=OmegaConf.merge(OmegaConf.load(model_path/"config.yaml"),{"checkpoint_dir":str(model_path),"text_encoder":None})
        conf=OmegaConf.to_container(conf,resolve=True)
        conf.pop('checkpoint_dir',None)
        model=instantiate(conf,device="cuda")
        model.text_encoder=encoder
        model.eval()
        if model.fps!=FPS or list(model.output_skeleton.bone_order_names)!=NAMES:
            raise ValueError("Incompatible Kimodo release")
        n=round((req["seconds"] or 1.0)*FPS)+8
        prompt=req["prompt"].strip() or "A person moves smoothly from the first pose into the next."
        with torch.inference_mode():
            key=FullBodyConstraintSet.from_dict(model.skeleton,{
                'frame_indices':[0,1,2,3,n-4,n-3,n-2,n-1],
                'local_joints_rot':rv(r).tolist(),'root_positions':p.tolist()})
            hd=compute_heading_angle(key.global_joints_positions[None],model.skeleton)[0,0]
            out=model([prompt],[n],num_denoising_steps=30,num_samples=1,multi_prompt=True,
                      post_processing=True,return_numpy=True,constraint_lst=[key],
                      first_heading_angle=hd.reshape(1))
    local=out['local_rot_mats'].reshape(-1,77,3,3)
    root=out['root_positions'].reshape(-1,3)
    if len(local)!=n or len(root)!=n:raise ValueError("Unexpected Kimodo length")
    report.update(model=motion["repository"].split("/")[-1],model_revision=motion["revision"],
                  model_sha256=motion["sha256"],seed=req["seed"],prompt=prompt,
                  steps=30,conditioned_frames=8,timing="requested interior frames")
    return local[3:-3].copy(),root[3:-3].copy()

def metrics(r,p,joins):
    # Height is measured on the six SOMA foot landmarks, not on the sole of a retargeted mesh.
    gr,xyz,_=SK.fk(tt(r),tt(p))
    x=xyz.numpy();l,k=joins
    step=np.diff(x,axis=0)*FPS
    spin=rv(tran(r[:-1])@r[1:])*FPS
    feet=x[l:k+1,[NAMES.index(a+b) for a in ('Left','Right') for b in ('Foot','ToeBase','ToeEnd')]]
    near=(feet[1:,:,1]<.055)&(feet[:-1,:,1]<.055)
    slip=vecnorm(np.diff(feet[:,:,[0,2]],axis=0))[near]*100
    return {"root_velocity_jump_m_s":[float(vecnorm(step[i,0]-step[i-1,0])) for i in joins],
            "joint_velocity_jump_mean_m_s":[float(vecnorm(step[i]-step[i-1]).mean()) for i in joins],
            "angular_velocity_jump_mean_deg_s":[float(np.rad2deg(vecnorm(spin[i]-spin[i-1]).mean())) for i in joins],
            "lowest_foot_landmark_m":float(feet[:,:,1].min()),"low_foot_pairs":int(len(slip)),
            "low_foot_xz_cm_per_frame":float(slip.mean()) if len(slip) else None}

def tangent(rots,roots,before,origin):
    """Taper the derivative mismatch over five frames without touching the retained keys."""
    count=min(6,(len(roots)-1)//2)
    offsets=np.arange(1,count,dtype='f')
    envelope=.85*offsets*((count-offsets)/(count-1))**2
    speed=roots[0]-origin
    # Reject extrapolation spikes when the source contains broken frames.
    dp=speed-(roots[1]-roots[0])
    dp*=min(1.,.045/max(float(vecnorm(dp)),1e-8))
    roots[1:count]+=envelope[:,None]*dp
    expected=rots[0]@tran(before)@rots[0]
    axis=rv(expected@tran(rots[1]))
    axis*=np.minimum(1.,.25/np.maximum(vecnorm(axis),1e-8))[:,None]
    rots[1:count]=mat(envelope[:,None,None]*axis)@rots[1:count]

def main(job):
    if not torch.cuda.is_available() or torch.cuda.device_count()!=1: raise RuntimeError('Need one CUDA device')
    req=json.loads((job/'transition.json').read_text())
    a,b=req["sources"]
    ar,ap=read_clip(job/"a.npz",a,True,req["end_frame"])
    br,bp=read_clip(job/"b.npz",b,False,req["start_frame"])
    if len(ar)+len(br)+180>9000:raise ValueError("Combined motion is too long")
    def pair(x,y): return np.concatenate([x[-4:],y[:4]])
    hd=heading(fk30(pair(ar,br),pair(ap,bp))[1])
    turn=0.;shift=np.zeros(3,'f')
    if req['placement']=='align':
        turn=float(np.arctan2(np.sin(hd[3]-hd[4]),np.cos(hd[3]-hd[4])))
        br[:,0]=yaw(turn)@br[:,0]
        bp=bp@yaw(turn).T
        shift=ap[-1]-bp[0];shift[1]=0
        bp+=shift
    r=pair(ar,br);p=pair(ap,bp)
    theta=(math.pi/2 if req['engine']=='motionbricks' else 0)-hd[3]
    anchor=p[3].copy();anchor[1]=0
    r[:,0]=yaw(theta)@r[:,0]
    p=(p-anchor)@yaw(theta).T
    report={"schema":1,"engine":req['engine'],"sources":[a,b],"fps":FPS,"placement":req['placement'],
            "second_yaw_deg":float(np.rad2deg(turn)),"second_translation_m":shift.tolist(),
            "frame_convention":"inclusive native cuts, then resample each retained range to 30 Hz including both endpoints",
            "skeleton":"SOMA77, standard proportions, Y-up meters; source identity and body shape are not transferred",
            "report_file":"transition-report.json",
            "units":{"motion.bvh":"cm","motion.npz":"m","motion-data.json":"m",
                     "up_axis":"Y","bvh_to_meters":0.01},
            "hand_policy":"SO(3) interpolation on joints outside the SOMA30 body model, including fingers"}
    if req["engine"]=="motionbricks":lr,lp=mb(job,r,p,report)
    elif req["engine"]=="kimodo":lr,lp=kim(job,r,p,req,report)
    else:raise ValueError("Unknown transition engine")
    lr=lr.astype('f');lp=lp.astype('f')
    check(lr,lp)
    lr[:,0]=yaw(theta).T@lr[:,0];lp=lp@yaw(theta)+anchor
    t=np.linspace(0.,1.,len(lp),dtype='f')
    w=t*t*(3-2*t)
    base=mix(ar[-1],br[0],w)
    line=ap[-1]+(bp[0]-ap[-1])*w[:,None]
    delta=np.stack([ap[-1]-lp[0],bp[0]-lp[-1]])
    report["uncorrected_endpoint_distance_m"]=vecnorm(delta).tolist()
    lp+=delta[0]*(1-w[:,None])+delta[1]*w[:,None]
    corr=rv(np.stack([ar[-1]@tran(lr[0]),br[0]@tran(lr[-1])]))
    lr=mat((1-w[:,None,None])*corr[0]+w[:,None,None]*corr[1])@lr
    fingers=[i for i,n in enumerate(NAMES) if n not in SM.bone_order_names or ('Hand' in n and n.endswith('End'))]
    lr[:,fingers]=base[:,fingers]
    lr[0],lr[-1]=ar[-1],br[0]
    lp[0],lp[-1]=ap[-1],bp[0]
    tangent(lr,lp,ar[-2],ap[-2])
    tangent(lr[::-1],lp[::-1],br[1],bp[1])
    report["boundary_correction"]="SO(3) endpoint offsets, then taper bounded velocity mismatch over up to 5 interior frames per end"
    report["hand_policy"]="SO(3) interpolation of extra joints and fingers with boundary velocity correction"
    def span(a,x,b):return np.concatenate([a,x[1:-1],b]).astype('f')
    rot=span(ar,lr,br);pos=span(ap,lp,bp)
    check(rot,pos)
    joins=[len(ap)-1,len(ap)+len(lp)-2]
    report.update(frames=len(pos),interior_frames=len(lp)-2,join_frames=joins,
                  output_ranges=[[0,joins[0]],[joins[0]+1,joins[1]-1],[joins[1],len(pos)-1]],
                  measured=metrics(rot,pos,joins),slerp_reference=metrics(span(ar,base,br),span(ap,line,bp),joins),
                  foot_measure="XZ displacement over adjacent pairs with both joint heights below 5.5 cm, not a contact classifier")
    d=complete_motion_dict(tt(rot),tt(pos),SK,FPS)
    if any(not torch.isfinite(x).all() for x in d.values()):raise ValueError("Non-finite export")
    ground,low=ground_metrics(d['posed_joints'].numpy(),NAMES)
    report["motion_review"]={"ground":ground}
    save_kimodo_npz(str(job/'motion.npz'),d)
    save_motion_bvh(str(job/'motion.bvh'),tt(rot),tt(pos),skeleton=SK,fps=FPS,standard_tpose=True)
    save_json(job/'motion-data.json',dict(fps=FPS,joint_names=NAMES,parents=SK.joint_parents.tolist(),
        neutral_joints=SK.neutral_joints.tolist(),global_rotations=d['global_rot_mats'].tolist(),
        root_positions=pos.tolist(),foot_contacts=d['foot_contacts'].tolist(),low_feet=low,
        coordinate_system="SOMA standard T-pose, Y-up meters, +Z forward"))
    save_json(job/'transition-report.json',report)
    print('Written',len(pos),'frames, joins',joins,'peak torch MiB',torch.cuda.max_memory_allocated()/2**20)
if __name__=='__main__':main(Path(sys.argv[1]))
