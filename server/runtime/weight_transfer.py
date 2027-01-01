"""Keep the exact source mesh, inverse binds, hierarchy, names, morphs and animation.
Use predicted weights only after a one-to-one joint and surface correspondence check.
"""
import json,struct,sys
from pathlib import Path
import numpy as np
from scipy.spatial import cKDTree
from scipy.optimize import linear_sum_assignment
from mesh_metrics import load, skeleton

def rebind(path,proposal,out):
    d,src=load(path)
    m,dst=load(proposal)
    if len(d.get('skins',[]))!=1 or len(m.get('skins',[]))!=1 or len(d["skins"][0]["joints"])>512 or skeleton(d)!=skeleton(m):
        raise ValueError("Weights mode requires one unambiguous skeleton with unchanged topology")
    def joints(doc,arr):
        sk=doc['skins'][0]
        ids=sk['joints']
        mats=arr(sk['inverseBindMatrices']).reshape(-1,4,4).transpose(0,2,1)
        loc=np.linalg.inv(mats)[:,:3,3]
        return loc,{(i,ids.index(c)) for i,idx in enumerate(ids) for c in doc['nodes'][idx].get('children',[]) if c in ids}
    orig,parents=joints(d,src)
    gen,pedges=joints(m,dst)
    D=np.linalg.norm(gen[:,None]-orig[None,:],axis=-1)
    _,mapping=linear_sum_assignment(D)
    if {(mapping[a],mapping[b]) for a,b in pedges}!=parents:raise ValueError("Ambiguous joint mapping")
    maxdist=float(D[np.arange(len(gen)),mapping].max())
    if maxdist>.04*max(1e-6,float(np.ptp(orig,axis=0).max())):raise ValueError("Unreliable joint match")
    def prims(doc):
        return [p for node in doc['nodes'] if node.get('skin')==0 for p in doc['meshes'][node['mesh']]['primitives']]
    pp=prims(d);qq=prims(m)
    if not pp or len(pp)!=len(qq):raise ValueError("Skinned primitive count changed")
    with path.open('rb') as stream:
        stream.seek(12)
        n=struct.unpack('<I',stream.read(4))[0]
        stream.seek(28+n)
        blob=bytearray(stream.read(d['buffers'][0]['byteLength']))
    def add(data,typ):
        blob.extend(b'\0'*(-len(blob)%4))
        d['bufferViews'].append(dict(buffer=0,byteOffset=len(blob),byteLength=data.nbytes,target=34962))
        blob.extend(data.tobytes())
        d['accessors'].append(dict(bufferView=len(d['bufferViews'])-1,componentType=typ,count=len(data),type='VEC4'))
        return len(d['accessors'])-1
    for p,q in zip(pp,qq):
        a,b=p['attributes'],q['attributes']
        v=src(a['POSITION']);w=dst(b['POSITION'])
        if p.get('mode',4)!=4 or q.get('mode',4)!=4:raise ValueError("Expected triangle primitives")
        i=src(p['indices']).reshape(-1) if 'indices' in p else np.arange(len(v))
        j=dst(q['indices']).reshape(-1) if 'indices' in q else np.arange(len(w))
        if len(i)!=len(j):raise ValueError("Triangle count changed")
        eps=max(1e-6,1e-5*float(np.ptp(v,axis=0).max()))
        # Some glTF exporters duplicate UV seams. Compare triangle corners first.
        if np.max(abs(v[i]-w[j]))<eps:
            ix=np.full(len(v),-1,dtype=np.int64); ix[i]=j
            if ix.min()<0:raise ValueError("Unused source vertices")
        else:
            err,ix=cKDTree(w).query(v)
            if err.max()>eps:raise ValueError("Mismatched source positions")
        weights=dst(b['WEIGHTS_0'])[ix].astype('<f4')
        ids=mapping[dst(b['JOINTS_0'])[ix]].astype('<u2')
        if not np.isfinite(weights).all() or np.any(weights<0) or np.any(weights.sum(1)<1e-6):
            raise ValueError("No trustworthy weights for a vertex")
        for key in list(a):
            if key.startswith(("JOINTS_","WEIGHTS_")):del a[key]
        a['JOINTS_0']=add(ids,5123)
        a['WEIGHTS_0']=add((weights/weights.sum(1,keepdims=True)).astype('<f4'),5126)
    d['buffers'][0]['byteLength']=len(blob)
    raw=json.dumps(d,ensure_ascii=False,separators=(',',':'),allow_nan=False).encode()
    raw+=b' '*(-len(raw)%4);blob+=b'\0'*(-len(blob)%4)
    with out.open('xb') as f:
        f.write(struct.pack('<4sIII4s',b'glTF',2,28+len(raw)+len(blob),len(raw),b'JSON'))
        f.write(raw);f.write(struct.pack('<I4s',len(blob),b'BIN\0'));f.write(blob)
    fixed,read=load(out)
    original,old=load(path)
    assert fixed["nodes"]==original["nodes"] and fixed['skins']==original['skins']
    assert np.array_equal(read(fixed['skins'][0]['inverseBindMatrices']),old(original['skins'][0]['inverseBindMatrices']))
    print("Preserved input bind matrices, joint names and hierarchy. Discarded predicted joint drift",maxdist)
if __name__=="__main__":rebind(*map(Path,sys.argv[1:]))
