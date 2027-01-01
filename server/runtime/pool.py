"""On-demand loopback ComfyUI replicas sharing immutable models and input/output."""
import asyncio,contextlib,json,os,signal,socket,subprocess,time
from pathlib import Path
import aiohttp
import poolctl as ctl
from backend import interrupt_job
from gpu import ROOT,lease,configure,selection_lock


class SpeechCapacityBusy(BlockingIOError):
    """No safe speech reservation yet. No lane or request ID was acquired."""


class SpeechCapacityUnavailable(RuntimeError):
    """The selected GPUs cannot host the speech model."""


def worker_failed(lane):
    boot = lane["boot"]
    return ((lane["proc"] is not None and lane["proc"].returncode is not None)
            or (boot is not None and boot.done() and (boot.cancelled() or boot.exception() is not None)))


class Pool:
    def __init__(self):
        self.reset()
    def reset(self):
        self.speech_ids=set()
        self.revision=None;self.lanes=[];self.holders={};self.route_lock=asyncio.Lock();self.blocked=False
    def changed(self):
        return self.revision is not None and self.revision!=ctl.config()["revision"]
    def setup(self,stack):
        stack.enter_context(selection_lock())
        pref=ctl.config()
        selection=ctl.verify(pref['selected'])
        _,other=ctl.activity()
        meta=ctl.hardware_data()
        # Prefer the 4500, then spread work across physical cards before a second slot.
        devices=sorted(selection,key=lambda u:(ctl.DEFAULT not in meta[u]['model'],meta[u]['label']))
        self.stack=stack;self.revision=pref['revision']
        for num in (1,2):
            for uid in devices:
                if uid in other or selection[uid]<num:continue
                if num==1:
                    try:stack.enter_context(lease(uid))
                    except BlockingIOError:continue
                    self.holders[uid]=True
                if uid not in self.holders:continue
                self.lanes.append(dict(uid=uid,number=num,slot=meta[uid]['label'],port=18188+len(self.lanes),proc=None,ids=set(),boot=None))
        if not self.lanes:raise BlockingIOError("Selected GPUs in use")
        first=self.lanes[0]
        configure(ctl.base_policy(first["uid"]),first["uid"])
        self.record()
        return first
    def record(self):
        counts={}
        for l in self.lanes:
            counts[l['uid']]=counts.get(l['uid'],0)+len(l['ids'])
        ctl.put(ctl.state,dict(pid=os.getpid(),revision=self.revision,counts=counts))
    def env(self,lane):
        return dict(os.environ,BRIDGE_WORKER_UUID=lane['uid'],CUDA_VISIBLE_DEVICES=lane['uid'],
                 BRIDGE_WORKER_SLOT=lane['slot'],BRIDGE_WORKER_LANE=str(lane['number']))
    async def boot(self,lane,session):
        n=lane['port']
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1);sock.bind(('127.0.0.1',n))
        user=ROOT/'runs'/'pool-users'/str(n);user.mkdir(exist_ok=True,parents=True)
        cmd=[ROOT/'.venv/bin/python','-u',ROOT/'ComfyUI/main.py','--listen','127.0.0.1','--port',str(n),
             '--disable-auto-launch','--offline','--disable-smart-memory','--cache-none','--max-upload-size','512',
             '--input-directory',ROOT/'runs/input','--output-directory',ROOT/'runs/output','--user-directory',user,
             '--temp-directory',os.environ['TMPDIR']+'/comfy-temp-'+str(n),'--models-directory',os.environ['WEIGHTS']+'/native',
             '--database-url','sqlite:///:memory:']
        with (ROOT/'logs'/('comfy-'+str(n)+'.log')).open('ab') as log:
            p=await asyncio.create_subprocess_exec(*cmd,cwd=ROOT/'ComfyUI',env=self.env(lane),stdout=log,stderr=subprocess.STDOUT,start_new_session=True)
        lane['proc']=p
        for _ in range(260):
            if p.returncode is not None:raise RuntimeError("GPU worker startup failed")
            try:
                await self.queue(lane,session);return
            except (OSError,aiohttp.ClientError,TimeoutError):await asyncio.sleep(.4)
        raise TimeoutError("GPU worker startup timed out")
    async def queue(self,lane,session):
        async with session.get('http://127.0.0.1:%s/queue'%lane['port'],timeout=aiohttp.ClientTimeout(total=5)) as r:
            r.raise_for_status();return await r.json()
    def tidy(self):
        change=False
        for lane in self.lanes:
            dead = worker_failed(lane)
            for rid in list(lane["ids"]):
                path=ROOT/"runs/jobs"/rid/"status.json"
                pending = ROOT / "runs/pending" / (rid + ".json")
                if dead:
                    # Restrict recovery to this worker's reservations, even if a
                    # sibling is busy. Keep the dead lane disabled until reset.
                    interrupt_job(pending, ROOT / "runs/jobs", "Assigned ComfyUI worker stopped.", stopped=True)
                if (path.exists() and ctl.read(path).get("status") in ('completed','failed')) or (not path.exists() and not pending.exists()):
                    self.speech_ids.discard(rid)
                    lane['ids'].discard(rid);change=True
        if change:self.record()
    async def assign(self,rid,session,kind=None):
        async with self.route_lock:
            if not self.lanes or self.changed():raise BlockingIOError('Applying settings')
            self.tidy()
            other=(await asyncio.to_thread(ctl.activity))[1]
            if kind == "speech":
                from speech_worker import HYBRID_MIB, RESIDENT_MIB
                memory = await asyncio.to_thread(ctl.smi, "gpu=uuid,memory.free,memory.total")
                free = {uid: int(available) for uid, available, total in memory if int(total) >= HYBRID_MIB}
                if not any(lane["uid"] in free for lane in self.lanes):
                    raise SpeechCapacityUnavailable("Speech needs a selected GPU with at least 28 GiB VRAM.")
            else:
                free={uid:int(v) for uid,v in await asyncio.to_thread(ctl.smi,'gpu=uuid,memory.free')}
            def eligible(l):
                if l['uid'] in other or worker_failed(l):return False
                # A busy lane can free memory before the speech job runs. An idle one cannot.
                if kind == "speech" and (l["uid"] not in free or
                                         (not l["ids"] and free[l["uid"]] < HYBRID_MIB)):
                    return False
                # Reserve the other lane while a speech batch is queued or running.
                if any(sibling is not l and sibling["uid"] == l["uid"] and sibling["ids"]
                       and (kind == "speech" or self.speech_ids.intersection(sibling["ids"]))
                       for sibling in self.lanes):
                    return False
                # A nearly full card may still queue behind the running job.
                # Never start a parallel job on the other lane in that case.
                if not l['ids'] and free.get(l['uid'],0)<36*1024 and any(
                    other_lane['uid']==l['uid'] and other_lane['ids'] for other_lane in self.lanes
                ):return False
                return True
            choices=[l for l in self.lanes if eligible(l)]
            if not choices:
                if kind == "speech":
                    raise SpeechCapacityBusy("Speech needs an exclusive GPU lane and 28 GiB free. Retry when available.")
                raise BlockingIOError("No available GPU")
            if kind == "speech":
                # Recheck free memory in the worker after waiting in this lane.
                def priority(lane):
                    return (len(lane["ids"]), free[lane["uid"]] < RESIDENT_MIB,
                            lane["number"], lane["port"])
                lane = min(choices, key=priority)
                self.speech_ids.add(rid)
            else:
                lane=min(choices,key=lambda l:(len(l['ids']),l['number'],l['port']))
            lane['ids'].add(rid);self.record()
            if not lane['proc'] and lane['boot'] is None:
                lane['boot']=asyncio.create_task(self.boot(lane,session))
        if lane['boot']:await asyncio.shield(lane['boot'])
        return 'http://127.0.0.1:'+str(lane['port'])
    async def queues(self,session):
        self.tidy()
        merged=dict(queue_pending=[],queue_running=[])
        for l in self.lanes:
            if l['boot'] and not l['boot'].done():
                merged['queue_pending'].append(True);continue
            if not l['proc'] or worker_failed(l):
                if l['ids']:
                    merged['queue_pending'].append(True)
                continue
            q=await self.queue(l,session)
            if not isinstance(q, dict) or any(not isinstance(q.get(k), list) for k in merged):
                raise ValueError("Invalid worker queue response")
            for k in merged:merged[k].extend(q[k])
        return merged
    async def shutdown(self):
        for l in self.lanes[1:]:
            if l['boot'] and not l['boot'].done():l['boot'].cancel()
        await asyncio.gather(*(l['boot'] for l in self.lanes if l['boot']),return_exceptions=True)
        for l in self.lanes[1:]:
            if l['proc'] and l['proc'].returncode is None:
                with contextlib.suppress(ProcessLookupError):os.killpg(l['proc'].pid,signal.SIGTERM)
        ctl.state.unlink(missing_ok=True)
        self.reset()
pool=Pool()
