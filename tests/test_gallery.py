"""Offline checks for the local viewer and its copied mesh commands."""

import json
import shlex
import shutil
import subprocess
import tempfile
import unittest
from contextlib import chdir
from importlib.resources import files
from pathlib import Path

from comfy_bridge import BridgeError
from comfy_bridge.__main__ import parser
from comfy_bridge.gallery import serve
from comfy_bridge.jobs import preflight


def gallery_commands(jobs):
    # Run the actual formatter without starting the browser or loading Three.js.
    app = files("comfy_bridge").joinpath("web", "app.js").read_text(encoding="utf-8")
    js = app[app.index("const cpuShape ="):app.index("function engine(j)")]
    js += app[app.index("function command(j)"):app.index("function row(el,")]
    js += 'console.log(JSON.stringify(JSON.parse(require("fs").readFileSync(0,"utf8")).map(command)))'
    return json.loads(subprocess.check_output(
        ["node", "-e", js], input=json.dumps(jobs), text=True, timeout=10,
    ))


class GalleryTests(unittest.TestCase):
    def test_running_gallery_owns_its_port(self):
        with tempfile.TemporaryDirectory() as root, serve(root, 0, assets={}) as first:
            with self.assertRaises(BridgeError) as error:
                with serve(root, first.server_port, assets={}):
                    self.fail("Two galleries bound the same port")
            self.assertEqual(error.exception.code, "VIEWER_PORT")

    @unittest.skipUnless(shutil.which("node"), "Node.js needed to run the gallery formatter")
    def test_mesh_commands_pass_preflight_and_keep_active_options(self):
        jobs, expected = [], []
        for engine in (None, "trellis", "pixal3d"):
            for mode in ("auto", "mv-adapter", "native", "ultratex"):
                active = dict(
                    texture=mode, seed=17, quality="max", faces=37000,
                    resolution=1024, max_size_mb=3.5,
                )
                if engine:
                    active.update(engine=engine)
                    if engine == "pixal3d":
                        active.update(fov=33)
                else:
                    active.update(atlas=2048)
                if mode == "auto":
                    active.update(texture_blend="front", texture_seam_correction=True)
                elif mode == "mv-adapter":
                    active.update(texture_blend="legacy", texture_seam_correction=False)
                elif mode == "ultratex":
                    tilt = {None: "auto", "trellis": 0, "pixal3d": 27}[engine]
                    active.update(texture_refs="all", texture_views=10, texture_tilt=tilt)
                expected.append(active)
                # The worker stores defaults even when the CLI forbids those flags.
                options = dict(
                    texture_refs="front", texture_views=6, texture_tilt=-1,
                    texture_blend="front", texture_seam_correction=True,
                ) | active
                if options["texture_tilt"] == "auto":
                    options["texture_tilt"] = -1
                if engine == "trellis":
                    options["fov"] = 33
                info = dict(options=options, source_views={"front": True, "back": True})
                jobs.append(dict(task="multiview" if engine else "trellis", note={}, info=info))
        cli = parser()
        with tempfile.TemporaryDirectory() as root, chdir(root):
            for name in ("front.png", "back.png"):
                Path(name).write_bytes(b"dummy")
            for job, opts, command in zip(jobs, expected, gallery_commands(jobs), strict=True):
                with self.subTest(command=command):
                    argv = shlex.split(command)
                    self.assertEqual(argv[:2], ["comfy-bridge", job["task"]])
                    args = cli.parse_args(argv[1:])
                    params, uploads, _ = preflight(args)
                    self.assertTrue(args.submit_only)
                    self.assertEqual(set(uploads), {"front", "back"} if "engine" in opts else {"file"})
                    self.assertEqual("--fov" in argv, "fov" in opts)
                    self.assertEqual({k: params[k] for k in opts}, opts)
