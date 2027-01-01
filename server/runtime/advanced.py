"""Finite job adapters. All services, model and output paths are installation-owned."""
import json
import os
import shutil
from pathlib import Path
from backend import (OUT,WORK,ROOT,WEIGHTS,VENDOR,NAME,FILE,blender_slot,check_parts,integer,
                     condition_views,input_file,read,run,sha,triangle_target,valid_id,validate_mesh,write)

def previous(jid,tasks):
    valid_id(jid)
    folder=WORK/jid
    if folder.is_symlink() or (folder/"status.json").is_symlink():raise ValueError("Invalid job directory")
    r=read(folder/"status.json")
    if r.get('id')!=jid or r.get('status')!='completed' or r.get('task') not in tasks:
        raise ValueError("Expected a completed " + "/".join(tasks) + " job")
    return r

def copy_checked(r,name,target):
    if not isinstance(name,str) or not FILE.fullmatch(name):raise ValueError('Malformed upstream artifact')
    rows=[f for f in r['files'] if f['filename']==name and f['type']=='output' and f['subfolder']=='comfy3d/'+r['id']]
    f=OUT/r['id']/name
    if len(rows)!=1 or f.parent.is_symlink() or f.is_symlink() or not f.is_file():
        raise ValueError("Missing or unsafe upstream artifact")
    row=rows[0]
    if not 0<row['bytes']<=512*1024**2 or f.stat().st_size!=row['bytes']:raise ValueError("Invalid upstream size")
    shutil.copyfile(f,target)
    if sha(target)!=row['sha256']:raise ValueError("Source artifact failed SHA-256 verification")
    return row['sha256']

def mesh_source(kind,job,p):
    dst=job/'input.glb'
    name=p['file'];part=p.get('part','')
    only=kind=="rig" and p.get("mode")=="weights"
    from backend import TASK_RE
    if isinstance(name,str) and TASK_RE.fullmatch(name):
        r=previous(name,["rig"] if only else ["trellis","multiview","segment"])
        if part:
            if not NAME.fullmatch(part) or r["task"]!="segment":raise ValueError("Expected a segment part")
            item=r.get("info",{}).get("parts",{}).get(part)
            if not item:raise ValueError("Unknown part, use a segment --split job")
            base=item["filename"]
        else:
            base={"trellis":"model.glb","multiview":"model.glb","segment":"generated.glb","rig":"rigged.glb"}[r['task']]
        copy_checked(r,base,dst)
    else:
        if part:raise ValueError("Use a split segment job ID with a part")
        shutil.copyfile(input_file(name,{'.glb'}),dst)
    n=validate_mesh(dst)["skins"]
    if only:
        import struct
        with dst.open('rb') as stream:
            stream.seek(12)
            length=struct.unpack("<I",stream.read(4))[0]
            stream.seek(20)
            skin=json.loads(stream.read(length)).get("skins",[])
            if len(skin)!=1 or not 1<=len(skin[0]["joints"])<=512 or "inverseBindMatrices" not in skin[0]:
                raise ValueError("Weights mode requires one bound skin with at most 512 joints")
    if (only and n!=1) or (not only and n):
        raise ValueError("Use a GLB with one bound skeleton in weights mode and a static GLB otherwise")
    return dst

def mesh_info(job,glb,check,fixed=None,clean=False):
    path=job/'mesh-report.json'
    run([ROOT/'.venv/bin/python',ROOT/'mesh_metrics.py',glb,path]+([fixed] if fixed else ['--clean-trellis'] if clean else []),
        job,check,env=dict(os.environ,CUDA_VISIBLE_DEVICES=""),limit=90)
    metrics=read(path)
    if fixed and not metrics.get("same_skeleton_topology"):raise ValueError("Rest skeleton was changed")
    return path,metrics

def multiview(job,p,policy,check):
    from PIL import Image,ImageOps
    from view_padding import pad_view
    kind=p["engine"]
    size=integer(p["resolution"],512,1024)
    fov=float(p["fov"])
    if (kind not in ("trellis","pixal3d") or size not in (512,1024) or not 1<=fov<=170 or
        (kind=='trellis' and fov!=20) or (kind=='pixal3d' and size!=1024)):
        raise ValueError("Unsupported engine, resolution or FOV")
    seed=integer(p["seed"],0,2147483647)
    angles={"front":0,"left":90,"back":180,"right":270}
    single=kind=="pixal3d" and p.get("front") and not any(p.get(v) for v in ("left","back","right"))
    sources={};previews=[];padding={}
    for key in angles:
        if not p.get(key):continue
        src=input_file(p[key],{".png",".jpg",".jpeg",".webp"})
        sources[key]=sha(src)
        with Image.open(src,formats=["PNG","JPEG","WEBP"]) as image:
            if max(image.size)>4096 or min(image.size)<32:
                raise ValueError(f"Use 32 to 4096 pixels per side for the {key} view.")
            img=ImageOps.exif_transpose(image).convert("RGBA")
            if img.getchannel("A").getextrema()[1]==0:raise ValueError("A view is entirely transparent")
            # Keep original thumbnails. The model and UltraTex share the prepared PNG.
            if kind=="pixal3d" and not single:
                pad_view(img,kind,key,padding).save(job/(key+'.png'))
            else:
                img.save(job/(key+'.png'))
            img.thumbnail((480,480),Image.Resampling.LANCZOS)
            dest=job/("input-"+key+".png")
            img.save(dest);previews.append(dest)
    if "front" not in sources or (not single and len(sources)<2):
        raise ValueError("Supply a front view and, for TRELLIS.2 multiview, another direction")
    spec={"engine":kind,"resolution":size,"seed":seed,"directions":list(sources),
          "faces":triangle_target(p),"fov":fov}
    if "quality" in p:spec["quality"]=p["quality"]
    if single or kind=="trellis":
        conditioning, conditioned=condition_views(job,kind,list(sources),check)
        padding=conditioning.pop("view_padding",{})
        previews.extend(conditioned)
    else:
        conditioning=dict(version="rgba-premultiply-1",device="cpu",dtype="float32",
                          mask="alpha",views={k:{"sha256":sha(job/(k+".png"))} for k in sources})
    write(job/"multi.json",spec)
    glb=job/"model.glb"
    if kind=="pixal3d":
        run([ROOT/".venv/bin/python",ROOT/"pixal_worker.py",job],job,check)
        engine="Pixal3D single INT8 / ComfyUI" if single else "Pixal3D multiview INT8 / ComfyUI"
    else:
        tv=VENDOR/"trellis-mv"
        cmd=[tv/"trellis-cli","--output",glb,"--models",WEIGHTS/"trellis-gguf",
             "--res",size,"--atlas",2048 if size==1024 else 1024,"--seed",seed,
             "--require-gpu","--gpu",0,"--threads",policy['threads'],"--webp","off"]
        if "faces" in p:cmd+=["--faces",spec["faces"]]
        for key in sources:cmd+=["--view",str(job/('conditioned-'+key+'.png'))+":"+str(angles[key])]
        run(cmd,job,check,env=dict(os.environ,LD_LIBRARY_PATH=str(tv)))
        engine="TRELLIS.2 / trellis.cpp multiview"
    info=dict(validate_mesh(glb),engine=engine,source_views=sources,resolution=size,seed=seed)
    if not single:
        info["view_padding"]=padding
    info['conditioning']=conditioning
    if kind=="pixal3d":
        info['fov_degrees']=fov
        info['surface_processing']={"remesh":"solid","resolution":512,"uv_size":2048,
                                    "pre_decimation_triangles":read(job/"simplification.json")["triangles"],
                                    "reference_bake":"dense_surface","target_triangles":spec["faces"]}
    else:
        info['surface_processing']={"target_triangles":spec["faces"],"simplification":"QEM",
                                    "build":"trellis-mv","uv_size":2048 if size==1024 else 1024}
    return [glb,*previews],info

def transition(job,p,policy,check):
    engine=p["engine"]
    prompt=p["prompt"]
    secs=float(p["seconds"])
    seed=integer(p["seed"],0,2147483647)
    if engine not in ("motionbricks","kimodo") or p["placement"] not in ("align","world"):
        raise ValueError("Unknown engine or placement")
    if not isinstance(prompt,str) or len(prompt)>1200 or not (secs==0 or .4<=secs<=6):
        raise ValueError("Invalid prompt or duration")
    if engine=="motionbricks" and (secs or prompt or seed!=42):
        raise ValueError("Use Kimodo for a custom prompt, duration or seed")
    req=dict(engine=engine,placement=p["placement"],seed=seed,seconds=secs,prompt=prompt,sources=[],
             end_frame=integer(p["end_frame"],-1,1000000),start_frame=integer(p["start_frame"],0,1000000))
    for field,target in (("from_id","a.npz"),("to_id","b.npz")):
        r=previous(p[field],["kimodo","gemx","transition"])
        info=r["info"]
        n=integer(info["frames"],1,9000);fps=float(info["fps"])
        start,end=(0,n-1 if req["end_frame"]<0 else req["end_frame"]) if field=="from_id" else (req["start_frame"],n-1)
        if not 1<=fps<=240 or not 0<=start<=end<n or round((end-start)*30/fps)<3:
            raise ValueError("Invalid cut. Keep at least four frames per side after conversion to 30 Hz")
        digest=copy_checked(r,"motion.npz",job/target)
        req["sources"].append(dict(id=r["id"],task=r["task"],fps=fps,frames=n,sha256=digest))
    write(job/"transition.json",req)
    run([VENDOR/'kimodo/.venv/bin/python',ROOT/'transition.py',job],job,check,limit=900)
    report=read(job/"transition-report.json")
    keep=("engine","fps","frames","interior_frames","join_frames","placement","measured","sources",
          "slerp_reference","second_yaw_deg","second_translation_m","uncorrected_endpoint_distance_m",
          "hand_policy","units","report_file","motion_review")
    if engine=="kimodo":
        keep+=("model","model_revision","model_sha256")
    return ([job/k for k in ("motion.npz","motion.bvh","motion-data.json","transition-report.json")],
            {key:report[key] for key in keep})
