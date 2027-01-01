import { app } from "../../scripts/app.js";
import { api } from "../../scripts/api.js";

const types = { trellis: ".png,.webp,.jpg,.jpeg", rig: ".glb", views: ".glb", segment: ".glb", gemx: ".mp4,.mov,.webm,.mkv" };
function results(node) {
  const id=node.c3dId;
  if (!id) { window.alert("Run this node to create a result."); return; }
  const dialog=document.createElement("dialog");
  dialog.style.cssText="background:#1b1e22;color:white;padding:1.6rem;border:1px solid #505760;border-radius:14px;max-width:86vw;max-height:78vh;overflow:auto;font:15px system-ui";
  const title=document.createElement('h3');
  title.textContent='Comfy3D · '+id;
  const close=document.createElement('button');
  close.textContent='Close';
  close.addEventListener('click',()=>dialog.close());
  dialog.addEventListener('close',()=>dialog.remove(),{once:true});
  dialog.append(close,title);
  for (const f of node.c3dFiles) {
    const link=document.createElement("a");
    const p=new URLSearchParams({filename:f.filename,subfolder:f.subfolder,type:"output"});
    link.href=api.apiURL("/view?"+p);
    link.download=f.filename;
    link.textContent=f.filename+" ("+(f.bytes/1048576).toFixed(2)+" MB)";
    link.style.cssText="display:block;padding:6px;color:#9cd9ff";
    dialog.append(link);
  }
  document.body.append(dialog);
  dialog.showModal();
}
app.registerExtension({
  name:"Comfy3D.Workflows",
  async beforeRegisterNodeDef(ctor, data) {
    if (!data.name.startsWith("Comfy3D_")) return;
    const kind=data.name.slice(8);
    const created=ctor.prototype.onNodeCreated;
    ctor.prototype.onNodeCreated=function(...args) {
      const ret=created?.apply(this,args);
      const node=this;
      for (const slot of (kind==="multiview" ? ["front","left","back","right"] : types[kind] ? ["file"] : [])) {
        const pick=node.addWidget("button","Upload "+slot,null,()=>{
          const input=document.createElement("input");
          input.type="file";
          input.accept=types[kind] || types.trellis;
          input.onchange=async()=>{
            const file=input.files[0];
            if (!file) return;
            try {
              if(!file.size || file.size>511*1024*1024) throw new Error("Select a nonempty file up to 511 MiB.");
              const form=new FormData();
              const name=crypto.randomUUID().replaceAll("-","")+"."+file.name.split(".").pop().toLowerCase();
              form.append("image",file,name);
              const res=await api.fetchApi("/upload/image",{method:"POST",body:form});
              if(!res.ok) throw new Error("Upload failed: "+res.status);
              const w=node.widgets.find(w=>w.name===slot);
              w.value=(await res.json()).name;
              w.callback?.(w.value);
              node.setDirtyCanvas(true,true);
            } catch(e){window.alert(e.message)}
          };
          input.click();
        });
        pick.serialize=false;
      }
      const btn=node.addWidget("button","Download results",null,()=>results(node));
      btn.serialize=false;
      node.size=[Math.max(node.size[0],425),Math.max(node.size[1],node.computeSize()[1]+10)];
      return ret;
    };
    const executed=ctor.prototype.onExecuted;
    ctor.prototype.onExecuted=function(msg) {
      executed?.apply(this,arguments);
      if(msg?.c3d?.length){
        this.c3dId=msg.c3d[0];
        this.c3dFiles=msg.files;
        this.setDirtyCanvas(true,true);
      }
    };
  }
});
