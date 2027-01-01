"""Validate indexed glTF exports and record geometric and skinning checks."""
import json,struct,sys
from pathlib import Path
import numpy as np

def load(path):
    b=path.read_bytes()
    n=struct.unpack_from("<I",b,12)[0]
    d=json.loads(b[20:20+n])
    off=28+n
    def arr(k):
        a=d["accessors"][k];v=d["bufferViews"][a["bufferView"]]
        typ=np.dtype({5120:'i1',5121:'u1',5122:'<i2',5123:'<u2',5125:'<u4',5126:'<f4'}[a["componentType"]])
        size={'SCALAR':1,'VEC2':2,'VEC3':3,'VEC4':4,'MAT4':16}[a['type']]
        at=off+v.get('byteOffset',0)+a.get('byteOffset',0)
        value=np.ndarray((a['count'],size),buffer=b,dtype=typ,offset=at,strides=(v.get('byteStride',typ.itemsize*size),typ.itemsize))
        if a.get('normalized') and typ.kind in 'iu':return value/np.iinfo(typ).max
        return value
    return d,arr

def skeleton(d):
    # A hierarchy fingerprint independent of exporter-assigned names and joint order.
    sig=[]
    for sk in d.get('skins',[]):
        ids=set(sk['joints'])
        if len(ids)!=len(sk['joints']) or not ids: raise ValueError("Bad joint IDs")
        children={i:set(d['nodes'][i].get("children",[]))&ids for i in ids}
        roots=ids-set().union(*children.values())
        seen=set()
        def visit(i):
            if i in seen:raise ValueError("Invalid hierarchy")
            seen.add(i)
            return '('+''.join(sorted(visit(j) for j in children[i]))+')'
        sig.append(''.join(sorted(visit(i) for i in roots)))
        if seen!=ids:raise ValueError("Disconnected skeleton cycle")
    return sorted(sig)

def surface_checks(points, faces):
    # Match split UV/normal vertices only at exactly equal positions, per mesh node.
    xyz=np.vstack(points)
    low,high=xyz.min(0),xyz.max(0)
    unique,remap=np.unique(xyz,axis=0,return_inverse=True)
    t=remap.reshape(-1)[np.vstack(faces)]
    a=t.reshape(-1); b=t[:,[1,2,0]].reshape(-1)
    edges=(np.minimum(a,b).astype('uint64')<<32)|np.maximum(a,b).astype('uint64')
    _,idx,n=np.unique(edges,return_inverse=True,return_counts=True)
    directed=np.bincount(idx.reshape(-1),weights=(a<b))
    ordered=np.sort(t,axis=1)
    num_dup=len(t)-len(np.unique(ordered,axis=0))
    return dict(bounds_local=[low.tolist(),high.tolist()],exact_position_vertices=len(unique),
                unique_edges=int(len(n)),duplicate_face_excess=int(num_dup),
                boundary_edges=int(np.sum(n==1)),nonmanifold_edges=int(np.sum(n>2)),
                inconsistent_winding_edges=int(np.sum((n==2)&(directed!=1))))

def texture_sizes(path,d):
    from PIL import Image
    from io import BytesIO
    sizes=[]
    with path.open("rb") as source:
        source.seek(12); off=28+struct.unpack('<I',source.read(4))[0]
        for image in d.get("images",[]):
            if "bufferView" not in image:
                sizes.append(None);continue
            v=d["bufferViews"][image["bufferView"]]
            source.seek(off+v.get("byteOffset",0))
            with Image.open(BytesIO(source.read(v["byteLength"]))) as im:sizes.append(list(im.size))
    return sizes

def measure(path):
    d,arr=load(path)
    result={'vertices':0,'triangles':0,'degenerate_triangles':0,'uv_primitives':0,
            'vertex_color_primitives':0,'images':len(d.get("images",[])),'joints':sum(len(s['joints']) for s in d.get('skins',[])),
            'skin_vertices':0,'unweighted':0,'weights_outside_tolerance':0,'max_influences':0,'max_weight_error':0.0}
    result['texture_sizes']=texture_sizes(path,d)
    result['topology_by_mesh_node']=[]
    for node in d['nodes']:
        if 'mesh' not in node:continue
        points=[];faces=[];offset=0
        for p in d['meshes'][node['mesh']]['primitives']:
            if p.get('mode',4)!=4:raise ValueError("Expected triangle primitives")
            attr=p['attributes'];x=arr(attr['POSITION'])
            if not np.isfinite(x).all():raise ValueError("Nonfinite vertex")
            idx=(arr(p["indices"]) if "indices" in p else np.arange(len(x))).reshape(-1,3)
            if not len(idx) or idx.min()<0 or idx.max()>=len(x):raise ValueError("Invalid mesh indices")
            points.append(x);faces.append(idx.astype('int64')+offset);offset+=len(x)
            result['vertices']+=len(x)
            result['triangles']+=len(idx)
            result['uv_primitives']+=int("TEXCOORD_0" in attr)
            result['vertex_color_primitives']+=int("COLOR_0" in attr)
            for k in range(0,len(idx),65536):
                v=x[idx[k:k+65536]].astype('d')
                area=np.linalg.norm(np.cross(v[:,1]-v[:,0],v[:,2]-v[:,0]),axis=-1)
                result['degenerate_triangles']+=int(np.sum(area<=1e-14))
            if 'skin' in node:
                count=len(d['skins'][node['skin']]['joints'])
                blocks=sorted(k.split('_')[1] for k in attr if k.startswith('WEIGHTS_'))
                if not blocks:raise ValueError('Missing weights')
                w=np.column_stack([arr(attr['WEIGHTS_'+i]) for i in blocks])
                j=np.column_stack([arr(attr['JOINTS_'+i]) for i in blocks])
                if len(w)!=len(x) or w.shape!=j.shape or not np.isfinite(w).all() or np.any(w<0) or np.any(j>=count):
                    raise ValueError("Invalid weights or joint references")
                result["skin_vertices"]+=len(w)
                sums=w.sum(1)
                result["unweighted"]+=int(np.sum(sums<=1e-7))
                err=np.abs(sums-1)
                result["weights_outside_tolerance"]+=int(np.sum(err>1e-3))
                result["max_weight_error"]=max(float(err.max()),result["max_weight_error"])
                result["max_influences"]=max(int((w>1e-7).sum(1).max()),result["max_influences"])
        result['topology_by_mesh_node'].append(surface_checks(points,faces))
    if not result['vertices']:raise ValueError("Empty asset")
    result["surface_review"]=summary(result)
    return d,result

def summary(report):
    counts={k:sum(m[k] for m in report["topology_by_mesh_node"]) for k in
        ("unique_edges","boundary_edges","nonmanifold_edges","inconsistent_winding_edges","duplicate_face_excess")}
    flagged=sum(counts[k] for k in ("boundary_edges","nonmanifold_edges","inconsistent_winding_edges"))
    return dict(**counts, flagged_edges=flagged, flagged_pct=round(100*flagged/max(1,counts["unique_edges"]),6),
        degenerate=report["degenerate_triangles"], needs_review=bool(flagged or counts["duplicate_face_excess"] or report["degenerate_triangles"]),
        method="Exact XYZ per mesh node. Boundaries may be intentional. Does not test self-intersections or appearance.")

def prune(x,faces):
    # Cancel opposite-oriented excess pairs only inside existing nonmanifold regions.
    xyz,inv=np.unique(x,axis=0,return_inverse=True)
    f=inv.reshape(-1)[faces]
    order=np.sort(f,axis=1)
    drop=(order[:,0]==order[:,1])|(order[:,1]==order[:,2])
    edge=np.minimum(f,np.roll(f,-1,1))*len(xyz)+np.maximum(f,np.roll(f,-1,1))
    _,ix,n=np.unique(edge.reshape(-1),return_counts=True,return_inverse=True)
    interior=(n[ix].reshape(f.shape)>2).all(axis=1)
    _,ix,n=np.unique(order,axis=0,return_counts=True,return_inverse=True)
    ix=ix.reshape(-1)
    for group in np.unique(ix[(n[ix]>1)&interior&~drop]):
        ids=np.flatnonzero(ix==group)
        v=f[ids]
        forward=((v[:,0]<v[:,1])^(v[:,1]<v[:,2])^(v[:,2]<v[:,0]))
        num=min(np.sum(forward),np.sum(~forward))
        for mask in (forward,~forward):drop[ids[mask][:num]]=True
    if not drop.any() or drop.all() or drop.mean()>.005:return
    a,b,c=xyz[f].astype(float).transpose(1,0,2)
    area=np.linalg.norm(np.cross(b-a,c-a),axis=1)
    amount=float(np.sum(area[drop])/max(1e-20,np.sum(area)))
    if amount>.001:return
    return faces[~drop],amount

def repair(path,report):
    before=report["surface_review"]
    meta=dict(policy="conservative-v1",applied=False,before=before)
    report["cleanup"]=meta
    if not before["needs_review"] or before["boundary_edges"]:return report
    d,arr=load(path)
    if len(d["meshes"])!=1 or len(d["meshes"][0]["primitives"])!=1 or d.get("skins") or d.get("animations") or d.get("extensionsUsed"):return report
    p=d["meshes"][0]["primitives"][0]
    if "indices" not in p or p.get("targets"):return report
    a=d["accessors"][p["indices"]]
    v=d["bufferViews"][a["bufferView"]]
    if a["componentType"] not in (5123,5125) or a.get("sparse") or v.get("byteStride") or v.get('buffer',0)!=0:return report
    if sum(i.get("bufferView")==a["bufferView"] for i in d["accessors"]+d.get("images",[]))!=1:return report
    x=arr(p["attributes"]["POSITION"]);f=arr(p["indices"]).reshape(-1,3)
    change=prune(x,f)
    if change is None:return report
    keep,amount=change
    src=path.read_bytes()
    tail=bytearray(src[20+struct.unpack_from('<I',src,12)[0]:])
    at=8+v.get("byteOffset",0)+a.get("byteOffset",0)
    tail[at:at+keep.nbytes]=keep.tobytes()
    a["count"]=int(keep.size)
    if "min" in a:a["min"]=[int(keep.min())]
    if "max" in a:a["max"]=[int(keep.max())]
    js=json.dumps(d,separators=(',',':'),allow_nan=False).encode()
    js+=b' '*(-len(js)%4)
    tmp=path.with_suffix(".prune.tmp")
    try:
        tmp.write_bytes(struct.pack('<4sIII4s',b'glTF',2,20+len(js)+len(tail),len(js),b'JSON')+js+tail)
        _,r=measure(tmp)
        after=r["surface_review"]
        if any(after[k]>before[k] for k in ("boundary_edges","nonmanifold_edges","inconsistent_winding_edges","degenerate","duplicate_face_excess")):return report
        if after["flagged_edges"]>=before["flagged_edges"] or r["triangles"]!=len(keep):return report
        _,check=load(tmp)
        if not all(np.array_equal(check(i),arr(i)) for i in p["attributes"].values()):return report
        original=path.with_name('model-original.glb')
        with original.open("xb") as out:out.write(src)
        tmp.replace(path)
        r["cleanup"]=dict(meta,applied=True,original=original.name,removed=int(len(f)-len(keep)),removed_area_fraction=amount)
        return r
    finally:tmp.unlink(missing_ok=True)

if __name__=='__main__':
    d,result=measure(Path(sys.argv[1]))
    if "--clean-trellis" in sys.argv:
        result=repair(Path(sys.argv[1]),result)
    elif len(sys.argv)>3:
        ref,_=load(Path(sys.argv[3]))
        result['same_skeleton_topology']=skeleton(ref)==skeleton(d)
    Path(sys.argv[2]).write_text(json.dumps(result,indent=2,allow_nan=False))
    print(result)
