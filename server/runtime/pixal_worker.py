"""Pinned ComfyUI core, isolated process. No second HTTP server, no dynamic graphs."""
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

job = Path(sys.argv[1]).resolve()
root = Path(os.environ["ROOT"])
weights = Path(os.environ["WEIGHTS"]) / "native"
request = json.loads((job / "multi.json").read_text())
sys.path.insert(0, str(root / "ComfyUI"))
sys.argv = [sys.argv[0], "--offline", "--disable-smart-memory", "--disable-metadata",
            "--models-directory", str(weights), "--temp-directory", str(job / "temp")]
import comfy.options
comfy.options.enable_args_parsing()
import torch
import numpy as np
from PIL import Image
import folder_paths
import nodes
import comfy.model_management as mm
from comfy_extras import nodes_trellis2 as t
from comfy_extras.nodes_mesh_postprocess import (RemeshMesh,DecimateMesh,MeshSmoothNormals,UnwrapMesh,
    BakeTextureFromVoxel,ApplyTextureToMesh)
from comfy_extras.nodes_save_3d import mesh_item_to_glb_bytes
from comfy_extras.nodes_model_advanced import ModelSamplingSD3, RescaleCFG
from comfy_extras.nodes_custom_sampler import CFGOverride

def core(cls,*a,**kw):
    if getattr(cls,"hidden",None) is None:
        cls.hidden=SimpleNamespace(unique_id=None, prompt=None, extra_pnginfo=None)
    return cls.execute(*a,**kw).result

def patch(model, until, factor):
    model=core(CFGOverride,model,1.0,until,1.0)[0]
    return RescaleCFG().patch(model,factor)[0]

def sample(model,seed,steps,cfg,cond,lat,scheduler="normal"):
    return nodes.KSampler().sample(model,seed,steps,cfg,"euler",scheduler,cond[0],cond[1],lat)[0]

@torch.inference_mode()
def main():
    if not torch.cuda.is_available() or torch.cuda.device_count()!=1:
        raise RuntimeError("Expected exactly one leased CUDA device")
    for name in ("clip_vision","diffusion_models","vae","background_removal"):
        folder_paths.add_model_folder_path(name,str(weights/name),is_default=True)
    seed=request["seed"]
    pics={}
    single=request["directions"]==["front"]
    for view in request["directions"]:
        if single:
            with Image.open(job / "conditioned-front.png") as img:
                data = np.array(img.convert("RGB"), dtype=np.float32) / 255.
                pics[view] = torch.from_numpy(data[None])
        else:
            with Image.open(job / (view + ".png")) as img:
                a = np.array(img.convert("RGBA"), dtype=np.float32) / 255.
                pics[view] = torch.from_numpy(a[None, ..., :3] * a[None, ..., 3:])
    clip=nodes.CLIPVisionLoader().load_clip("dino_v3_L_naf_fp32.safetensors")[0]
    cond=(core(t.Pixal3DConditioning,clip,pics['front'],request['fov']) if single
          else core(t.Pixal3DMultiViewConditioning,clip,request['fov'],**pics))
    print("Encoded",list(pics),flush=True)
    del clip,pics
    checkpoint="pixal3d_int8_convrot.safetensors" if single else "pixal3d_multiview_int8_convrot.safetensors"
    model=nodes.UNETLoader().load_unet(checkpoint,"default")[0]
    sn=nodes.VAELoader().load_vae("trellis_2_shape_vae_bf16.safetensors")[0]
    tx=nodes.VAELoader().load_vae("trellis_2_texture_vae_bf16.safetensors")[0]
    structure=ModelSamplingSD3().patch(patch(model,.667,.7),5.)[0]
    ss=sample(structure,seed+14,12,7.5,cond,core(t.EmptyTrellis2LatentStructure,1)[0])
    vox=core(t.VaeDecodeStructureTrellis2,ss,sn,"32")[0]
    sc=core(t.Trellis2ShapeStage,*cond,vox)
    sm=patch(model,.769,.5)
    lat=sample(sm,seed,20,7.5,sc,sc[2])
    if request['resolution']==1024:
        sc=core(t.Trellis2UpsampleStage,cond[0],cond[1],lat,sn,1024)
        lat=sample(sm,seed,12,7.5,sc,sc[2],"simple")
    mesh,subs=core(t.VaeDecodeShapeTrellis,lat,sn)
    tc=core(t.Trellis2TextureStage,*sc[:2],lat)
    tex=sample(model,seed+1,12,1.,tc,tc[2])
    paint=core(t.VaeDecodeTextureTrellis,tex,tx,subs)[0]
    mm.unload_all_models()
    mm.soft_empty_cache()
    # Reconstruct a welded outer surface first. The raw decoder may emit
    # overlapping shells and tens of thousands of tiny independent UV charts.
    dense=mesh
    mesh=core(RemeshMesh,dense,512,{"sign_mode":"solid","fill":20.,"qef":False},
              1.,0.,False,20,.01,20000000)[0]
    print("Remeshed",mesh.faces.shape,flush=True)
    (job/"simplification.json").write_text(json.dumps({"triangles":int(mesh.faces.shape[-2])}))
    mesh=core(DecimateMesh,mesh,request["faces"],{"placement_mode":"midpoint"})[0]
    mesh=core(MeshSmoothNormals,mesh,180.)[0]
    mesh=core(UnwrapMesh,mesh,"pec",2048,2,.0002)[0]
    tex=core(BakeTextureFromVoxel,mesh,paint,2048,dense)
    mesh=core(ApplyTextureToMesh,mesh,*tex)[0]
    mesh=core(MeshSmoothNormals,mesh,180.)[0]
    glb=mesh_item_to_glb_bytes(mesh,0,{})
    if not glb:
        raise RuntimeError("Pixal3D returned no surfaces")
    (job/'model.glb').write_bytes(glb)
    print("GLB",len(glb),"peak MiB",torch.cuda.max_memory_allocated()/2**20,flush=True)
if __name__=="__main__": main()
