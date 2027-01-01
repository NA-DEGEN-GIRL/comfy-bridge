import * as T from "/lib/build/three.module.min.js";
import { OrbitControls } from "/lib/examples/jsm/controls/OrbitControls.js";
import { GLTFLoader } from "/lib/examples/jsm/loaders/GLTFLoader.js";
import { RoomEnvironment } from "/lib/examples/jsm/environments/RoomEnvironment.js";
const V = (x = 0, y = 0, z = 0) => new T.Vector3(x, y, z);
const mat = (color, r = 0.59, metal = 0.04) =>
  new T.MeshStandardMaterial({ color, roughness: r, metalness: metal });
const unitY = V(0, 1, 0);
function addMesh(parent, shape, material) {
  const mesh = new T.Mesh(shape, material);
  parent.add(mesh);
  return mesh;
}
function link(mesh, a, b, width) {
  const d = b.clone().sub(a);
  mesh.position.copy(a).lerp(b, 0.5);
  mesh.scale.set(width, Math.max(0.0001, d.length()), width);
  mesh.quaternion.setFromUnitVectors(unitY, d.normalize());
}
function addShadow(scene, w, h, y) {
  const tile = document.createElement("canvas");
  tile.width = tile.height = 256;
  const g = tile.getContext("2d"),
    fill = g.createRadialGradient(128, 128, 0, 128, 128, 128);
  fill.addColorStop(0, "rgba(0,0,0,0.83)");
  fill.addColorStop(0.48, "rgba(0,0,0,0.46)");
  fill.addColorStop(1, "rgba(0,0,0,0)");
  g.fillStyle = fill;
  g.fillRect(0, 0, 256, 256);
  const o = addMesh(
    scene,
    new T.PlaneGeometry(w, h),
    new T.MeshBasicMaterial({
      map: new T.CanvasTexture(tile),
      transparent: true,
      depthWrite: false,
    }),
  );
  o.rotation.x = -Math.PI / 2;
  o.position.y = y;
  return o;
}
function makeMotion(scene, key, clip) {
  const data = clip.positions.map((frame) => frame.map((p) => V(...p)));
  const extent = new T.Box3();
  for (const f of data) for (const p of f) extent.expandByPoint(p);
  const center = extent.getCenter(V());
  // Keep the measured floor fixed. Lifting each clip by its lowest point
  // would hide the difference between a planted foot and one below ground.
  center.y = clip.lowFeet ? 0 : extent.min.y;
  for (const f of data) for (const p of f) p.sub(center);
  const body = new T.Group();
  scene.add(body);
  const mint = key === "gemx" ? 0xf3ab67 : 0x67d6c8,
    dark = key === "gemx" ? 0x9d573e : 0x16756e;
  const accent = mat(mint, 0.37, 0.16),
    deep = mat(dark, 0.55),
    ivory = mat(0xe8ecef, 0.44),
    joint = mat(0x627588, 0.42, 0.32);
  const tint = mat(0x202e40, 0.47, 0.05);
  const ball = new T.SphereGeometry(1, 20, 14),
    cylinder = new T.CylinderGeometry(0.88, 1, 1, 16);
  const updaters = [];
  function sphere(i, r, material, scale = 1) {
    const m = addMesh(body, ball, material);
    m.scale.set(r, r * scale, r);
    updaters.push((f) => m.position.copy(f[i]));
    return m;
  }
  function bone(a, b, r, material, top = 0.88) {
    const m = addMesh(
      body,
      top === 0.88 ? cylinder : new T.CylinderGeometry(top, 1, 1, 18),
      material,
    );
    updaters.push((f) => link(m, f[a], f[b], r));
    return m;
  }
  const torso = addMesh(body, new T.SphereGeometry(1, 32, 22), accent);
  const belt = addMesh(body, ball, tint);
  const head = addMesh(body, ball, ivory);
  const visor = addMesh(body, ball, tint);
  const face = addMesh(body, ball, accent);
  const index = (n) => clip.names.indexOf(n);
  updaters.push((f) => {
    const ax = f[index("LeftArm")]
      .clone()
      .sub(f[index("RightArm")])
      .normalize();
    const ay = f[3].clone().sub(f[0]).normalize(),
      az = ax.clone().cross(ay).normalize();
    ax.crossVectors(ay, az).normalize();
    const q = new T.Quaternion().setFromRotationMatrix(
      new T.Matrix4().makeBasis(ax, ay, az),
    );
    const chest = f[index("LeftArm")].clone().lerp(f[index("RightArm")], 0.5);
    torso.quaternion.copy(q);
    torso.position.copy(chest).lerp(f[1], 0.37);
    torso.scale.set(0.177, 0.187, 0.111);
    belt.position.copy(f[0]).lerp(f[1], 0.17);
    belt.scale.set(0.15, 0.105, 0.098);
    belt.quaternion.copy(q);
    const eye = f[9].clone().lerp(f[10], 0.5),
      y = f[7].clone().sub(f[6]).normalize(),
      x = f[9].clone().sub(f[10]).normalize(),
      z = x.clone().cross(y).normalize();
    if (z.dot(eye.clone().sub(f[6])) < 0) z.negate();
    x.crossVectors(y, z).normalize();
    const hq = new T.Quaternion().setFromRotationMatrix(
      new T.Matrix4().makeBasis(x, y, z),
    );
    head.position.copy(f[6]).lerp(f[7], 0.33).addScaledVector(z, 0.02);
    head.scale.set(0.091, 0.119, 0.099);
    head.quaternion.copy(hq);
    visor.position.copy(head.position).addScaledVector(z, 0.056);
    visor.scale.set(0.088, 0.044, 0.061);
    visor.quaternion.copy(hq);
    face.position.copy(head.position).addScaledVector(z, 0.113);
    face.scale.set(0.046, 0.009, 0.009);
    face.quaternion.copy(hq);
  });
  bone(0, 2, 0.091, tint, 0.87);
  bone(3, 6, 0.046, joint);
  sphere(1, 0.096, tint);
  for (const side of ["Left", "Right"]) {
    const [s, e, w, u, k, a, t, q] = [
      "Arm",
      "ForeArm",
      "Hand",
      "Leg",
      "Shin",
      "Foot",
      "ToeBase",
      "ToeEnd",
    ].map((n) => index(side + n));
    bone(3, s, 0.073, accent);
    sphere(s, 0.065, accent);
    bone(s, e, 0.054, ivory, 0.75);
    sphere(e, 0.046, joint);
    bone(e, w, 0.049, ivory, 0.63);
    sphere(w, 0.032, tint);
    const palm = index(side + "HandMiddle2");
    bone(w, palm, 0.04, accent, 0.9);
    sphere(palm, 0.032, accent);
    for (
      let i = w + 1;
      i < clip.names.length && clip.names[i].startsWith(side + "Hand");
      i++
    ) {
      if (clip.parents[i] >= w) {
        bone(clip.parents[i], i, 0.009, ivory);
        sphere(i, 0.0085, ivory);
      }
    }
    sphere(u, 0.077, tint);
    bone(u, k, 0.078, ivory, 0.72);
    sphere(k, 0.058, joint);
    bone(k, a, 0.061, ivory, 0.53);
    sphere(a, 0.036, tint);
    bone(a, t, 0.049, deep, 0.86);
    bone(t, q, 0.046, accent, 0.7);
    sphere(t, 0.045, accent);
  }
  const grid = new T.GridHelper(8, 32, 0x50647a, 0x344558);
  grid.material.transparent = true;
  grid.material.opacity = 0.31;
  grid.material.depthWrite = false;
  grid.position.y = -0.044;
  scene.add(grid);
  const shade = addShadow(scene, 0.98, 0.68, -0.037);
  return (n) => {
    const f = data[n % data.length];
    for (const fn of updaters) fn(f);
    shade.position.x = f[0].x;
    shade.position.z = f[0].z;
  };
}
function rigOverlay(object, scene) {
  const overlay = new T.Group();
  scene.add(overlay);
  const teal = new T.MeshBasicMaterial({
    color: 0x4ef5e0,
    depthTest: false,
    depthWrite: false,
    toneMapped: false,
  });
  const white = new T.MeshBasicMaterial({
    color: 0xe1fffc,
    depthTest: false,
    depthWrite: false,
    toneMapped: false,
  });
  const edge = new T.MeshBasicMaterial({
    color: 0x06333b,
    depthTest: false,
    depthWrite: false,
    toneMapped: false,
  });
  const cylinder = new T.CylinderGeometry(1, 1, 1, 8),
    ball = new T.SphereGeometry(1, 12, 8);
  const point = (p) => {
    for (const [m, r, o] of [
      [edge, 0.0145, 302],
      [white, 0.0097, 303],
    ]) {
      const node = addMesh(overlay, ball, m);
      node.position.copy(p);
      node.scale.setScalar(r);
      node.renderOrder = o;
    }
  };
  object.updateMatrixWorld(true);
  object.traverse((b) => {
    if (!b.isBone) return;
    const v = b.getWorldPosition(V());
    point(v);
    if (b.parent.isBone) {
      const a = b.parent.getWorldPosition(V());
      for (const [m, r, o] of [
        [edge, 0.0082, 300],
        [teal, 0.0045, 301],
      ]) {
        const shape = addMesh(overlay, cylinder, m);
        link(shape, a, v, r);
        shape.renderOrder = o;
      }
    }
  });
  return overlay;
}
export function partColor(name, parts) {
  const names = Object.keys(parts || {})
    .filter((n) => n !== "unclassified")
    .sort();
  const index = Math.max(0, names.indexOf(name));
  const colors = [
    "#ff7648",
    "#39cbe8",
    "#f5ce51",
    "#b38aff",
    "#69dc90",
    "#ef70b7",
  ];
  return colors[index] || "hsl(" + ((index * 137.5) % 360) + ", 84%, 65%)";
}

function segmentName(mesh, root, parser, parts) {
  // GeoSAM2 tags nodes. CPU splits can name the mesh alone, and GLTFLoader
  // may rename it or create a child mesh for each material.
  for (let node = mesh; node && node !== root; node = node.parent) {
    const label = node.userData?.asset_part;
    if (typeof label === "string") return label === "unclassified" ? null : label;
    const index = parser.associations.get(node)?.meshes;
    const meshName = parser.json.meshes?.[index]?.name;
    for (const name of [node.userData?.name, node.name, meshName]) {
      if (name === "unclassified") return null;
      if (name && Object.hasOwn(parts, name)) return name;
    }
  }
  return null;
}

export async function panel(el, key, raw, clip, ratio = 1, parts = {}) {
  const canvas = document.createElement("canvas");
  const gl = new T.WebGLRenderer({
    alpha: true,
    antialias: true,
    canvas,
    preserveDrawingBuffer: true,
    powerPreference: "high-performance",
  });
  gl.setPixelRatio(ratio);
  gl.toneMapping = T.ACESFilmicToneMapping;
  gl.toneMappingExposure = 1.05;
  const scene = new T.Scene();
  let active = true,
    motion = !!clip,
    crown = key === "crown";
  const camera = new T.OrthographicCamera(-1, 1, 1, -1, 0.01, 100);
  const ctl = new OrbitControls(camera, canvas);
  ctl.enablePan = false;
  ctl.minZoom = 0.48;
  ctl.maxZoom = 4;
  ctl.enableDamping = false;
  const target = V(),
    dir = V(0, 0.12, 1);
  let height = 2.3,
    model,
    overlay,
    env,
    animate = () => {},
    frame = 0,
    materialCache = [];
  const hemi = new T.HemisphereLight(0xf8faff, 0xb7c3ef, motion ? 1.25 : 1.32);
  scene.add(hemi);
  function light(col, intensity, pos) {
    const lamp = new T.DirectionalLight(col, intensity);
    lamp.position.set(...pos);
    scene.add(lamp);
  }
  light(0xfff3df, crown ? 2.1 : 1.78, [4, 6, 4]);
  light(0xcbdaff, crown ? 1.65 : 0.88, [-4, 2, 1]);
  light(0xb6d6ff, crown ? 2.8 : 1.9, [-1, 4, -5]);
  if (motion) {
    animate = makeMotion(scene, key, clip);
    target.y = 0.893;
    if (key === "gemx") {
      dir.set(-0.28, 0.16, -1);
      height = 2.29;
      target.y = 0.913;
    } else {
      dir.set(0.73, 0.16, 1);
      height = 2.42;
    }
  } else {
    const manager = new T.LoadingManager();
    manager.setURLModifier((uri) => {
      if (/^(blob:|data:)/.test(uri)) return uri;
      throw Error("External glTF resources are disabled");
    });
    const loader = new GLTFLoader(manager);
    const input = await loader.parseAsync(raw, "");
    model = input.scene;
    scene.add(model);
    model.updateMatrixWorld(true);
    const bounds = new T.Box3().setFromObject(model, true),
      center = bounds.getCenter(V()),
      size = bounds.getSize(V());
    const scale = 2 / Math.max(size.x, size.y, size.z);
    model.scale.multiplyScalar(scale);
    model.position.addScaledVector(center, -scale);
    model.updateMatrixWorld(true);
    if (crown) {
      const pmrem = new T.PMREMGenerator(gl),
        room = new RoomEnvironment();
      env = pmrem.fromScene(room, 0.04);
      scene.environment = env.texture;
      scene.environmentIntensity = 1.6;
      room.dispose();
      pmrem.dispose();
      dir.set(0.55, 0.68, 1);
      height = 2.16;
      addShadow(scene, 2.82, 2.35, (-size.y * scale) / 2 - 0.042);
    } else {
      dir.set(0.16, 0.07, 1);
      height = 2.3;
      if (size.x < size.z) {
        dir.set(1, 0.075, 0.35);
      }
      if (key === "model") {
        dir.set(0.62, 0.22, 1);
        height = 2.45;
      }
      if (key === "portrait") {
        dir.set(1, 0.1, 0.38);
        height = 2.3;
      }
      const pmrem = new T.PMREMGenerator(gl),
        room = new RoomEnvironment();
      env = pmrem.fromScene(room, 0.04);
      scene.environment = env.texture;
      scene.environmentIntensity = 0.49;
      room.dispose();
      pmrem.dispose();
      addShadow(scene, 1.8, 0.8, (-size.y * scale) / 2 - 0.014);
    }
    model.traverse((m) => {
      if (!m.isMesh) return;
      if (!m.geometry.attributes.normal) m.geometry.computeVertexNormals();
      const base = m.material;
      const part = key === "segment" && segmentName(m, model, input.parser, parts);
      if (part) {
        m.material = mat(partColor(part, parts), 0.52, 0.05);
        m.material.side = T.DoubleSide;
        m.material.emissive.copy(m.material.color).multiplyScalar(0.07);
        materialCache.push([m, base, m.material]);
      }
      if (key === "rig") {
        base.color.multiplyScalar(0.58);
      }
      if (base.transparent) {
        base.depthWrite = false;
        base.alphaTest = 0.28;
      }
    });
    if (key === "rig") overlay = rigOverlay(model, scene);
  }
  function draw(n = frame) {
    if (!active) return;
    frame = n;
    animate(n);
    gl.render(scene, camera);
  }
  function reset() {
    camera.position.copy(target).addScaledVector(dir.clone().normalize(), 5);
    ctl.target.copy(target);
    camera.zoom = 1;
    camera.updateProjectionMatrix();
    ctl.update();
    draw();
  }
  function resize() {
    const w = el.clientWidth,
      h = el.clientHeight;
    if (!w || !h) return;
    const aspect = w / h,
      H = height * Math.max(1, (crown ? 1.1 : motion ? 0.87 : 0.95) / aspect);
    gl.setSize(w, h, false);
    camera.top = H / 2;
    camera.bottom = -H / 2;
    camera.left = (-H * aspect) / 2;
    camera.right = (H * aspect) / 2;
    camera.updateProjectionMatrix();
    draw();
  }
  function turn(angle) {
    const d = dir.clone().normalize().applyAxisAngle(unitY, angle);
    camera.position.copy(target).addScaledVector(d, 5);
    ctl.target.copy(target);
    ctl.update();
    draw();
  }
  function toggle(yes) {
    if (overlay) overlay.visible = yes;
    for (const [m, a, b] of materialCache) m.material = yes ? b : a;
    draw();
  }
  function pose(angle) {
    const start = V(Math.sin(angle), 0.08, Math.cos(angle)).normalize();
    camera.position.copy(target).addScaledVector(start, 5);
    ctl.target.copy(target);
    ctl.update();
    draw();
  }
  function wire(value) {
    for (const [, base, highlight] of materialCache)
      base.wireframe = highlight.wireframe = value;
    model?.traverse((m) => {
      if (m.isMesh && m.material) m.material.wireframe = value;
    });
    draw();
  }
  function destroy() {
    active = false;
    ctl.dispose();
    scene.traverse((m) => {
      if (m.geometry) m.geometry.dispose();
      if (m.material) {
        for (const texture of Object.values(m.material))
          if (texture?.isTexture) texture.dispose();
        m.material.dispose();
      }
    });
    env?.dispose();
    gl.dispose();
    gl.forceContextLoss();
    canvas.remove();
  }
  el.replaceChildren(canvas);
  reset();
  resize();
  ctl.addEventListener("change", () => draw());
  return {
    gl,
    scene,
    camera,
    ctl,
    draw,
    turn,
    reset,
    resize,
    toggle,
    destroy,
    model,
    key,
    pose,
    wire,
  };
}

const names = [
    "Hips",
    "Spine1",
    "Spine2",
    "Chest",
    "Neck1",
    "Neck2",
    "Head",
    "HeadEnd",
    "Jaw",
    "LeftEye",
    "RightEye",
    "LeftShoulder",
    "LeftArm",
    "LeftForeArm",
    "LeftHand",
    "LeftHandThumb1",
    "LeftHandThumb2",
    "LeftHandThumb3",
    "LeftHandThumbEnd",
    "LeftHandIndex1",
    "LeftHandIndex2",
    "LeftHandIndex3",
    "LeftHandIndex4",
    "LeftHandIndexEnd",
    "LeftHandMiddle1",
    "LeftHandMiddle2",
    "LeftHandMiddle3",
    "LeftHandMiddle4",
    "LeftHandMiddleEnd",
    "LeftHandRing1",
    "LeftHandRing2",
    "LeftHandRing3",
    "LeftHandRing4",
    "LeftHandRingEnd",
    "LeftHandPinky1",
    "LeftHandPinky2",
    "LeftHandPinky3",
    "LeftHandPinky4",
    "LeftHandPinkyEnd",
    "RightShoulder",
    "RightArm",
    "RightForeArm",
    "RightHand",
    "RightHandThumb1",
    "RightHandThumb2",
    "RightHandThumb3",
    "RightHandThumbEnd",
    "RightHandIndex1",
    "RightHandIndex2",
    "RightHandIndex3",
    "RightHandIndex4",
    "RightHandIndexEnd",
    "RightHandMiddle1",
    "RightHandMiddle2",
    "RightHandMiddle3",
    "RightHandMiddle4",
    "RightHandMiddleEnd",
    "RightHandRing1",
    "RightHandRing2",
    "RightHandRing3",
    "RightHandRing4",
    "RightHandRingEnd",
    "RightHandPinky1",
    "RightHandPinky2",
    "RightHandPinky3",
    "RightHandPinky4",
    "RightHandPinkyEnd",
    "LeftLeg",
    "LeftShin",
    "LeftFoot",
    "LeftToeBase",
    "LeftToeEnd",
    "RightLeg",
    "RightShin",
    "RightFoot",
    "RightToeBase",
    "RightToeEnd",
  ],
  parents = [
    -1, 0, 1, 2, 3, 4, 5, 6, 6, 6, 6, 3, 11, 12, 13, 14, 15, 16, 17, 14, 19, 20,
    21, 22, 14, 24, 25, 26, 27, 14, 29, 30, 31, 32, 14, 34, 35, 36, 37, 3, 39,
    40, 41, 42, 43, 44, 45, 42, 47, 48, 49, 50, 42, 52, 53, 54, 55, 42, 57, 58,
    59, 60, 42, 62, 63, 64, 65, 0, 67, 68, 69, 70, 0, 72, 73, 74, 75,
  ];
export function motionData(value) {
  if (value.positions) {
    if (
      value.positions.length === 0 ||
      value.positions.length > 9000 ||
      value.positions.some((f) => f.length !== 77)
    )
      throw Error("Invalid SOMA preview");
    return { positions: value.positions, names, parents, fps: value.fps || 30 };
  }
  const {
    neutral_joints: j,
    parents: p,
    root_positions: root,
    global_rotations: rot,
    joint_names: n,
  } = value;
  if (n.length !== 77 || root.length > 9000 || !root.length)
    throw Error("Missing SOMA joints");
  const positions = root.map((point, i) => {
    const f = [point];
    for (let a = 1; a < n.length; a++) {
      const b = p[a];
      const v = j[a].map((x, k) => x - j[b][k]);
      f.push(
        rot[i][b].map(
          (r, k) => f[b][k] + r[0] * v[0] + r[1] * v[1] + r[2] * v[2],
        ),
      );
    }
    return f;
  });
  const low = value.low_feet;
  const lowFeet = Array.isArray(low) && low.length === root.length &&
    low.every((pair) => Array.isArray(pair) && pair.length === 2 &&
      pair.every((v) => typeof v === "boolean")) ? low : null;
  return { positions, names: n, parents: p, fps: value.fps || 30, lowFeet };
}
