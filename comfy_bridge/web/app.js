import { panel, motionData, partColor } from "./scene.js";
const $ = (q) => document.getElementById(q);
const create = (tag, cls = "", text = "") => {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  n.textContent = text;
  return n;
};
function button(label, fn, cls = "") {
  let b = create("button", cls, label);
  b.type = "button";
  b.onclick = fn;
  return b;
}
function anchor(url, label, cls) {
  const n = create("a", cls, label);
  n.href = url;
  n.download = url.split("/").pop();
  return n;
}
const groups = {
  모두: [],
  "3D 생성": ["multiview", "trellis"],
  리깅: ["rig"],
  "부위 분리": ["segment", "views"],
  모션: ["transition", "kimodo", "gemx"],
  음성: ["speech"],
};
const engines = {
  trellis: "TRELLIS.2",
  kimodo: "Kimodo",
  gemx: "GEM-X",
  rig: "SkinTokens",
  views: "Blender",
};
const tasks = {
  trellis: "이미지 한 장으로 생성",
  multiview: "여러 시점으로 생성",
  rig: "자동 리깅",
  views: "12개 시점 렌더",
  segment: "부위 분리",
  kimodo: "글로 만든 모션",
  gemx: "영상에서 추출한 모션",
  transition: "동작 연결",
  speech: "음성 합성",
};
const codes = {
  trellis: "IMAGE TO 3D",
  multiview: "MULTI-VIEW",
  rig: "RIGGING",
  views: "VIEWS",
  segment: "SEGMENTATION",
  kimodo: "TEXT TO MOTION",
  gemx: "VIDEO TO MOTION",
  transition: "MOTION TRANSITION",
  speech: "TEXT TO SPEECH",
};
const label = (j) =>
  j.note.title ||
  (j.task === "speech" && typeof j.info.text === "string" &&
    j.info.text.replace(/\[[^\]]*\]/g, "").replace(/\s+/g, " ").trim().slice(0, 48)) ||
  (j.info.options?.prompt || tasks[j.task] || j.task).slice(0, 48) +
    " · " +
    j.id.slice(0, 6);
const category = (j) =>
  Object.keys(groups).find((g) => groups[g].includes(j.task)) || "모두";
const cpuShape = (j) => j.task === "segment" && j.info.engine === "cpu_shape";
function engine(j) {
  if (j.task === "speech") return j.info.model || "음성 합성";
  if (j.task === "segment") return cpuShape(j) ? "CPU 형상 분리" : "GeoSAM2";
  if (j.task === "transition")
    return j.info.engine === "kimodo" ? "Kimodo" : "MotionBricks";
  return engines[j.task] ||
    ((j.info.engine || "").toLowerCase().includes("pixal") ? "Pixal3D" : "TRELLIS.2");
}
const num = (n) => Number(n).toLocaleString("ko-KR");
const material = (mode) =>
  mode === "mv-adapter" || mode === "mvadapter" ? "MV-Adapter" :
  mode === "ultratex" ? "UltraTex" : mode === "native" ? "기본 재질" : null;
const dur = (j) =>
  j.info.frames && j.info.fps
    ? (j.info.frames / j.info.fps).toFixed(2) + "초"
    : null;
const src = (j, file) => "/asset/" + j.id + "/" + file;
const extra = (j, suffix) => j.extra.find((k) => k.endsWith(suffix));
const has = (j, f) => j.files.some((x) => x.filename === f);
const match = (j, re) =>
  j.files.filter((x) => re.test(x.filename)).map((x) => x.filename);
const mainFile = (j) =>
  match(j, /^(model|rigged|generated)\.glb$/)[0] ||
  match(j, /\.bvh$/)[0] ||
  match(j, /\.npz$/)[0] ||
  j.files[0].filename;
const isMotion = (j) => ["kimodo", "gemx", "transition"].includes(j.task);
const pretty = (k) =>
  ({
    "input-front.png": "정면",
    "input-back.png": "뒷면",
    "input-right.png": "오른쪽",
    "input-left.png": "왼쪽",
  })[k] ?? String(k.match(/\d+/)?.[0] * 1);
function sub(j) {
  if (j.task === "speech")
    return [engine(j), j.info.language, (j.info.takes?.length || 0) + "개 음성"]
      .filter(Boolean).join(" · ");
  return [
    engine(j),
    material(j.info.texture?.applied),
    dur(j) ||
      (j.info.mesh?.triangles
        ? num(j.info.mesh.triangles) + "면"
        : j.info.faces
          ? num(j.info.faces) + "면"
          : j.task === "multiview"
            ? "멀티뷰"
            : j.task === "rig"
              ? "리깅"
              : j.task === "views"
                ? "12시점"
                : "GLB"),
  ].filter(Boolean).join(" · ");
}
let all = [],
  group = "모두",
  active,
  second,
  models = [],
  generation = 0,
  playing = true,
  spinning = false,
  wire = false,
  emphasis = true,
  selectedFile = null,
  frames = 0,
  t0 = 0,
  sec = 0,
  speed = 1,
  view = 0;
let resize = new ResizeObserver(() => models.forEach((m) => m.scene?.resize()));
resize.observe($("panels"));
const filtered = () =>
  all.filter((j) => group === "모두" || groups[group].includes(j.task));
function compatible(j, k) {
  return (
    j.id !== k.id &&
    j.task !== "speech" && k.task !== "speech" &&
    ((isMotion(j) && isMotion(k)) ||
      (!isMotion(j) &&
        !isMotion(k) &&
        k.task !== "views" &&
        j.task !== "views"))
  );
}
function candidate(j) {
  const options = all.filter((k) => compatible(j, k));
  return (
    options.find((k) => k.id === j.note.compare) ||
    options.find((k) => j.note.series && k.note.series === j.note.series) ||
    options.find((k) => k.task === j.task) ||
    options[0]
  );
}
function drawList() {
  const nav = $("categories");
  nav.replaceChildren();
  for (const g of Object.keys(groups)) {
    if (g !== "모두" && !all.some((j) => groups[g].includes(j.task))) continue;
    nav.append(
      button(
        g,
        () => {
          group = g;
          const j = filtered()[0];
          if (j) select(j, false);
        },
        g === group ? "active" : "",
      ),
    );
  }
  let rows = filtered();
  $("count").textContent = rows.length;
  $("list").replaceChildren();
  $("sub").textContent = second
    ? "목록에서 A를, 오른쪽 선택 상자에서 B를 바꿀 수 있어요."
    : "결과를 선택해 입력과 실행 옵션을 확인하세요.";
  for (const j of rows) {
    const b = button(
      "",
      () => {
        select(j, !!second);
        $("workspace").scrollIntoView({ block: "start" });
      },
      "card" +
        (active.id === j.id ? " active" : second?.id === j.id ? " pair" : ""),
    );
    b.dataset.id = j.id;
    const cover = create("div", "cover"),
      desc = create("div", "desc");
    let url = extra(j, ".webp") || extra(j, j.id + ".png") || j.cover;
    if (!url) {
      const first = match(j, /^mask-preview-|^color_|^input-front/)[0];
      if (first) url = src(j, first);
    }
    if (url) {
      let im = create("img");
      im.loading = "lazy";
      im.alt = "";
      im.src = url;
      cover.append(im);
    } else if (j.task === "speech" && j.info.text)
      cover.append(create("span", "excerpt", j.info.text));
    else cover.append(create("span", "placeholder", engine(j)));
    cover.append(create("span", "badge", j.task));
    desc.append(create("b", "", label(j)), create("small", "", sub(j)));
    b.append(cover, desc);
    $("list").append(b);
  }
}
function command(j) {
  let p = j.info.options || {},
    q = (v) =>
      /^[\p{L}\p{M}\p{N} .,?_-]+$/u.test(v) ? '"' + v + '"' : '"YOUR_PROMPT"';
  if (j.note.command) return j.note.command;
  let s = "comfy-bridge " + j.task;
  if (cpuShape(j)) {
    s += " " + (j.info.source_id || "model.glb");
    if (p.part) s += " --part " + p.part;
    return s + " --submit-only";
  }
  if (j.task === "kimodo") s += " " + q(p.prompt || "motion");
  if (j.task === "gemx") s += " input.mp4";
  if (j.task === "trellis") s += " front.png";
  if (j.task === "multiview") {
    s += " front.png";
    for (const k of ["left", "back", "right"])
      if (j.info.source_views?.[k]) s += " --" + k + " " + k + ".png";
  }
  if (j.task === "rig" || j.task === "views")
    s += " " + (j.info.source_id || "model.glb");
  if (j.task === "transition") s += " " + p.from_id + " " + p.to_id;
  if (j.task === "segment")
    s += " " + (p.context_id || "VIEWS_ID") + " --parts parts.json";
  // Mesh receipts include worker defaults even for inactive texture modes.
  let meshKeys;
  if (j.task === "trellis" || j.task === "multiview") {
    meshKeys = ["quality", "faces", "resolution", "seed", "texture", "max_size_mb"];
    if (j.task === "trellis") meshKeys.push("atlas");
    else {
      meshKeys.push("engine");
      if (p.engine === "pixal3d") meshKeys.push("fov");
    }
    if (p.texture === "ultratex")
      meshKeys.push("texture_refs", "texture_views", "texture_tilt");
    else if (["auto", "mv-adapter", "mvadapter"].includes(p.texture || "auto"))
      meshKeys.push("texture_blend", "texture_seam_correction");
  }
  for (const [key, v] of Object.entries(p)) {
    if (
      (meshKeys && !meshKeys.includes(key)) ||
      ["context_id", "parts", "from_id", "to_id"].includes(key) ||
      (key === "prompt" && j.task === "kimodo") ||
      v == null ||
      v === "" ||
      (j.task === "transition" &&
        p.engine === "motionbricks" &&
        ["seed", "seconds"].includes(key))
    )
      continue;
    let flag = key.replaceAll("_", "-");
    if (typeof v === "boolean") {
      if (v) s += " --" + flag;
      else if (j.task === "gemx" || key === "texture_seam_correction")
        s += " --no-" + flag;
    } else if (key === "texture_tilt" && v === -1) s += " --texture-tilt auto";
    else s += " --" + flag + " " + (key === "prompt" ? q(v) : v);
  }
  return s + " --submit-only";
}
function row(el, a, b, color) {
  let r = create("div", "entry");
  r.append(create("span", "", a), create("b", "", b));
  if (color) {
    const dot = create("span", "", "● ");
    dot.style.color = color;
    dot.setAttribute("aria-hidden", "true");
    r.firstChild.prepend(dot);
  }
  el.append(r);
}
function imageViewer(title, url) {
  const d = $("light");
  d.querySelector("img").src = url;
  d.querySelector("p").textContent = title;
  d.showModal();
}
$("light").querySelector("button").onclick = () => $("light").close();
$("light").onclick = (e) => {
  if (e.target === $("light")) $("light").close();
};
function copy(b, v) {
  return navigator.clipboard
    .writeText(v)
    .then(() => {
      b.textContent = "복사됨";
      setTimeout(() => (b.textContent = "복사"), 1250);
    })
    .catch(() => (b.textContent = "텍스트 선택"));
}
function details(j = active) {
  const out = $("info"),
    info = j.info,
    m = info.mesh || {},
    q = info.options || {};
  out.replaceChildren();
  out.scrollTop = 0;
  if (second) {
    const tabs = create("div", "controls");
    tabs.style.gap = "6px";
    for (const [index, item] of [active, second].entries())
      tabs.append(
        button(
          (index ? "B" : "A") + " 정보",
          () => details(item),
          j === item ? "active" : "",
        ),
      );
    out.append(tabs);
  }
  const lead = create("div");
  lead.append(
    create("div", "model", engine(j)),
    create("p", "intro", j.note.caption || (cpuShape(j)
      ? "메시의 연결과 굴곡을 따라 부품을 자동으로 나눴어요."
      : tasks[j.task] || "")),
  );
  out.append(lead);
  if (q.prompt) {
    const prompt = create("div", "cut");
    prompt.append(
      create("h3", "", "입력 문장"),
      create("p", "intro", q.prompt),
    );
    out.append(prompt);
  }
  const stats = create("div", "cut");
  if (j.task === "speech") {
    if (info.language) row(stats, "언어", ({ko: "한국어", en: "영어"})[info.language] || info.language);
    if (info.execution) row(stats, "실행 방식", info.execution === "hybrid" ? "GPU + CPU" : "GPU");
    if (typeof info.reference_used === "boolean") row(stats, "목소리 참고", info.reference_used ? "사용" : "없음");
    if (Array.isArray(info.takes)) row(stats, "생성한 음성", info.takes.length + "개");
  }
  if (info.source_views)
    row(stats, "입력", Object.keys(info.source_views).length + "개 시점");
  if (info.resolution || q.resolution)
    row(stats, "생성 해상도", num(info.resolution || q.resolution));
  if (j.task === "trellis" || j.task === "multiview") {
    const texture = info.texture || {};
    const requested = texture.requested || q.texture;
    if (requested)
      row(stats, "재질 요청", requested === "auto" ? "자동" : material(requested) || requested);
    row(stats, "적용된 재질", material(texture.applied) || "기록 없음");
    if (texture.fallback_reason)
      stats.append(create("p", "intro", "기본 재질로 전환한 이유 · " + texture.fallback_reason));
  }
  if (m.triangles) row(stats, "삼각형", num(m.triangles) + "개");
  if (m.vertices) row(stats, "내보낸 정점", num(m.vertices) + "개");
  if (m.images)
    row(
      stats,
      "내장 텍스처",
      m.images +
        "개" +
        (m.texture_sizes?.[0] ? " · " + m.texture_sizes[0].join(" × ") : ""),
    );
  if (m.joints) {
    row(stats, "관절", m.joints + "개");
    row(stats, "가중치 없는 정점", m.unweighted + "개");
    row(stats, "기존 뼈대 보존", info.preserved_bind ? "예" : "새로 생성");
  }
  if (info.faces) row(stats, "원본 삼각형", num(info.faces) + "개");
  if (cpuShape(j) && info.parts)
    row(stats, "자동 분리", num(Object.keys(info.parts).length) + "개 부품");
  if (info.parts)
    for (const [name, r] of Object.entries(info.parts))
      row(
        stats,
        name === "unclassified" ? "선택 밖의 면" : name,
        num(r.faces) + "면",
        name === "unclassified" ? null : partColor(name, info.parts),
      );
  if (dur(j)) row(stats, "전체 길이", dur(j) + " · " + info.frames + "프레임");
  if (info.interior_frames) {
    row(stats, "생성한 중간 구간", info.interior_frames + "프레임");
    row(stats, "이음새 프레임", info.join_frames.join(" → "));
    row(
      stats,
      "이음새의 평균 관절 속도 변화",
      info.measured.joint_velocity_jump_mean_m_s
        .map((x) => x.toFixed(2))
        .join(" / ") + " m/s",
    );
  }
  if (j.finished > j.started)
    row(stats, "처리 시간", (j.finished - j.started).toFixed(1) + "초");
  if (j.submitted && j.started > j.submitted)
    row(stats, "대기 시간", (j.started - j.submitted).toFixed(1) + "초");
  if (has(j, "motion.bvh"))
    row(stats, "BVH 단위", "cm · 미터로 가져올 때 ×0.01");
  if (j.task !== "speech" && j.note.score) row(stats, "사선 실루엣 IoU", j.note.score);
  out.append(stats);
  if (j.task === "speech" && info.direction) {
    const direction = create("div", "cut");
    direction.append(create("h3", "", "연기 지시"), create("p", "intro", info.direction));
    out.append(direction);
  }
  if (m.topology_by_mesh_node?.length) {
    const checks = create("details", "files");
    checks.append(create("summary", "", "메시 검사 결과"));
    for (const [key, name] of [
      ["boundary_edges", "열린 경계 모서리"],
      ["nonmanifold_edges", "면 3개 이상이 공유하는 모서리"],
      ["inconsistent_winding_edges", "면 방향이 어긋난 모서리"],
    ]) {
      row(
        checks,
        name,
        num(m.topology_by_mesh_node.reduce((sum, r) => sum + r[key], 0)) + "개",
      );
    }
    row(checks, "면적이 거의 없는 삼각형", num(m.degenerate_triangles) + "개");
    checks.append(
      create(
        "p",
        "intro",
        "메시 노드 안에서 위치가 정확히 같은 정점을 합쳐 계산합니다.",
      ),
    );
    out.append(checks);
  }
  let img = match(j, /^input-.*\.png$/);
  if (j.task === "segment" && !cpuShape(j)) img = match(j, /^mask-preview-.*\.png$/);
  if (j.task === "views") img = match(j, /^color_.*\.png$/);
  const still = extra(j, ".input.png");
  if (img.length || still) {
    const block = create("div", "cut");
    block.append(
      create(
        "h3",
        "",
        j.task === "segment" && !cpuShape(j)
          ? "시점별 마스크"
          : j.task === "views"
            ? "시점 선택"
            : "입력 이미지",
      ),
    );
    const grid = create("div", "thumbs");
    const images = img.map((f) => [pretty(f), src(j, f)]);
    if (still) images.unshift(["원본", still]);
    for (let i = 0; i < images.length; i++) {
      const [name, url] = images[i],
        b = button(
          "",
          () => {
            if (j.task === "views") {
              view = i;
              render();
            } else imageViewer(name, url);
          },
          j.task === "views" && view === i ? "active" : "",
        );
      const t = create("img");
      t.src = url;
      t.alt = name;
      b.append(t, document.createTextNode(name));
      grid.append(b);
    }
    block.append(grid);
    out.append(block);
  }
  if (j.task === "segment" && info.parts && Object.keys(info.parts).length) {
    const box = create("div");
    box.append(create("h3", "", "부품별 보기"));
    const opts = create("select");
    opts.setAttribute("aria-label", "표시할 부품");
    opts.style.width = "100%";
    opts.append(new Option("전체 부품", "generated.glb"));
    for (const [name, r] of Object.entries(info.parts))
      if (r.filename && has(j, r.filename))
        opts.append(
          new Option(name === "unclassified" ? "나머지 면" : name, r.filename),
        );
    opts.value = (j === active && selectedFile) || "generated.glb";
    opts.onchange = () => {
      active = j;
      second = null;
      selectedFile = opts.value;
      render();
    };
    box.append(opts);
    stats.after(box);
  }
  if (j.task !== "speech") {
    const file = (j === active && selectedFile) || mainFile(j);
    out.append(anchor(src(j, file), file + " 받기", "download"));
    const how = create("div", "cut"),
      cmd = command(j),
      txt = create("code", "code", cmd),
      line = create("div", "entry");
    const cp = button("복사", () => copy(cp, cmd), "copy");
    line.append(create("h3", "", "실행 예시"));
    if (!/[\r\n\u0000-\u001f$&|;<>\x60%!^'()\\]/.test(cmd)) line.append(cp);
    how.append(line, txt);
    out.append(how);
  }
  const report = create("details", "files");
  report.append(
    create("summary", "", num(j.files.length) + "개 결과 파일과 실행 기록"),
  );
  for (const f of [...j.files, { filename: "receipt.json" }]) {
    const a = anchor(src(j, f.filename), "", "file");
    a.append(create("span", "", f.filename));
    if (f.bytes)
      a.append(
        create(
          "small",
          "",
          f.bytes > 1048576
            ? (f.bytes / 1048576).toFixed(1) + " MB"
            : Math.ceil(f.bytes / 1024) + " KB",
        ),
      );
    report.append(a);
  }
  const idline = create("div", "entry");
  let bid = button("복사", () => copy(bid, j.id), "copy");
  idline.append(create("span", "", "작업 ID"), bid);
  report.append(idline, create("code", "code", j.id));
  out.append(report);
  if (!cpuShape(j) && q.parts) {
    const d = create("details", "files");
    d.append(
      create("summary", "", "선택에 쓴 좌표"),
      create("code", "code", JSON.stringify(q.parts, null, 2)),
    );
    out.append(d);
  }
}
async function get(url, kind) {
  const r = await fetch(url);
  if (!r.ok)
    throw Error(
      r.status === 409
        ? "해시 불일치로 열 수 없습니다."
        : "결과 파일을 읽지 못했습니다.",
    );
  return kind === "json" ? r.json() : r.arrayBuffer();
}
function speechPreview(j, place, phase) {
  const { text, takes } = j.info;
  const valid = (t) =>
    t &&
    has(j, t.wav) && t.wav.endsWith(".wav") &&
    has(j, t.ogg) && t.ogg.endsWith(".ogg") &&
    Array.isArray(t.warnings ?? []);
  if (!Array.isArray(takes) || !takes.length || takes.length > 10 || !takes.every(valid)) {
    place.replaceChildren(create("span", "", "음성 파일과 실행 기록이 일치하지 않습니다."));
    return;
  }
  const seeds = create("div", "seeds"),
    audio = create("audio"),
    warning = create("p", "warning"),
    error = create("p", "warning"),
    links = create("div", "controls");
  seeds.setAttribute("role", "group");
  seeds.setAttribute("aria-label", "시드별 음성 재생");
  warning.setAttribute("role", "status");
  error.setAttribute("role", "alert");
  audio.controls = true;
  audio.preload = "metadata";
  function playbackError() {
    error.textContent = "음성을 재생할 수 없습니다. 파일과 실행 기록을 확인하세요.";
  }
  audio.onerror = playbackError;
  function choose(take) {
    audio.pause();
    error.textContent = "";
    audio.src = src(j, take.wav);
    audio.setAttribute("aria-label", "시드 " + take.seed);
    for (const [i, b] of [...seeds.children].entries()) {
      b.classList.toggle("active", takes[i] === take);
      b.setAttribute("aria-pressed", String(takes[i] === take));
    }
    const hints = {
      long_lead_in: "소리가 작게 시작하는 구간이 1초 이상이에요",
      long_tail: "끝에 조용한 구간이 1초 이상 있어요",
      near_silent: "무음이거나 음량이 매우 작아요",
      short_for_text: "대사에 비해 발화가 짧아요. 빠진 말이 있는지 확인하세요",
      peak_at_full_scale: "최대 음량에 닿아서 소리가 깨질 수 있어요",
      generation_limit: "생성 길이 제한에 닿았어요. 끝말을 확인하세요",
      check_ending: "대사 끝을 확인하세요",
    };
    warning.textContent = take.warnings?.length ?
      "주의 · " + take.warnings.map((w) => Object.hasOwn(hints, w) ? hints[w] : w).join(" · ") : "";
    phase.textContent = "시드 " + take.seed + " · 길이 " + Number(take.seconds).toFixed(2) +
      "초 · 합성 " + Number(take.generation_seconds).toFixed(2) + "초";
    links.replaceChildren(
      anchor(src(j, take.wav), "WAV 받기", "download"),
      anchor(src(j, take.ogg), "OGG 받기", "download"),
    );
  }
  for (const take of takes) {
    const label = "시드 " + take.seed + (take.warnings?.length ? " · 주의" : "");
    seeds.append(button(label, () => {
      choose(take);
      audio.play().catch((e) => {
        if (e.name !== "AbortError") playbackError();
      });
    }));
  }
  place.className = "speechPlayer";
  place.replaceChildren(create("p", "script", text), seeds, audio, warning, error, links);
  choose(takes[0]);
  return audio;
}
function pane(j, i, token) {
  const pane = create("article", "pane"),
    top = create("div", "paneTop"),
    place = create("div", "stage"),
    foot = create("div", "paneFoot"),
    phase = create("span", "phase");
  const tag = create("span", "index", i ? "B" : "A");
  if (second) {
    let choice = create("select");
    choice.setAttribute("aria-label", (i ? "B" : "A") + " 결과 선택");
    const other = i ? active : second;
    for (const v of all.filter((b) => compatible(other, b)))
      choice.append(new Option(engine(v) + " · " + label(v), v.id));
    choice.value = j.id;
    choice.onchange = () => {
      const picked = all.find((v) => v.id === choice.value);
      if (i) second = picked;
      else active = picked;
      selectedFile = null;
      view = 0;
      render();
    };
    top.append(tag, choice);
  } else
    top.append(
      create("b", "", engine(j)),
      create("span", "meta", j.task + " / " + j.id.slice(0, 8)),
    );
  foot.append(create("span", "", sub(j)), phase);
  place.append(create("span", "", "불러오는 중…"));
  pane.append(top, place, foot);
  $("panels").append(pane);
  const m = { j, place, phase, scene: null, clip: null };
  models.push(m);
  if (j.task === "speech") {
    m.audio = speechPreview(j, place, phase);
    return Promise.resolve();
  }
  if (j.task === "views") {
    const img = create("img");
    img.src = src(j, match(j, /^color_/)[view]);
    img.alt = "시점 " + view;
    place.replaceChildren(img);
    return Promise.resolve();
  }
  return (async () => {
    let raw = null,
      kind = j.task;
    if (isMotion(j)) {
      const path = has(j, "motion-data.json")
        ? src(j, "motion-data.json")
        : has(j, "motion-preview.json")
          ? src(j, "motion-preview.json")
          : extra(j, ".motion.json");
      if (!path) throw Error("이 작업에는 모션 미리보기가 없습니다.");
      m.clip = motionData(await get(path, "json"));
    } else {
      const f = (!i && selectedFile) || mainFile(j);
      if (!f.endsWith(".glb"))
        throw Error("이 파일은 목록에서 내려받을 수 있습니다.");
      raw = await get(src(j, f));
      if (["multiview", "trellis"].includes(j.task))
        kind = j.note.pose || "model";
      if (f.startsWith("part-")) kind = "part";
    }
    if (token !== generation) return;
    const sc = await panel(
      place,
      kind,
      raw,
      m.clip,
      Math.min(window.devicePixelRatio || 1, 1.7),
      j.info.parts,
    );
    if (token !== generation) {
      sc.destroy();
      return;
    }
    m.scene = sc;
    sc.toggle(emphasis);
    sc.wire(wire);
    sc.resize();
    if (i && active.note.angle != null && !isMotion(j))
      sc.pose(active.note.angle + (j.note.yaw || 0) - (active.note.yaw || 0));
    else if (j.note.angle != null) sc.pose(j.note.angle);
    // Preview future jobs without creating files or sending meshes to a renderer.
    if (!j.cover && !extra(j, ".webp") && !selectedFile) {
      const thumb = document.createElement("canvas");
      const frame = sc.gl.domElement;
      thumb.width = 384;
      thumb.height = Math.max(
        1,
        Math.round((384 * frame.height) / frame.width),
      );
      thumb.getContext("2d").drawImage(frame, 0, 0, thumb.width, thumb.height);
      j.cover = thumb.toDataURL("image/webp", 0.86);
      const slot = document.querySelector('[data-id="' + j.id + '"] .cover');
      if (slot) {
        const im = create("img");
        im.src = j.cover;
        im.alt = "";
        slot.querySelector("img,.placeholder")?.remove();
        slot.prepend(im);
      }
    }
  })().catch((e) => {
    if (token === generation) {
      place.replaceChildren(create("span", "", e.message));
      console.error(e);
    }
  });
}
function timeline() {
  const clips = models.filter((m) => m.clip);
  $("timeline").hidden = !clips.length;
  if (!clips.length) return;
  frames = Math.max(...clips.map((m) => m.clip.positions.length / m.clip.fps));
  $("seek").max = Math.round(frames * 1000) - 1;
  $("seek").value = 0;
  $("seams").replaceChildren();
  for (const m of clips) {
    const j = m.j;
    if (!j.info.join_frames) continue;
    const [a, b] = j.info.join_frames,
      total = m.clip.positions.length;
    const track = create("div", "track");
    const cuts = [0, a + 1, b, total];
    ["앞 동작", "연결", "뒤 동작"].forEach((label, i) => {
      const btn = button(label, () => {
        playing = false;
        sec = cuts[i] / m.clip.fps;
        tickMotion();
      });
      btn.style.flex = String(cuts[i + 1] - cuts[i]);
      btn.title = label + " " + cuts[i] + "–" + (cuts[i + 1] - 1);
      track.append(btn);
    });
    track.style.width = (total / m.clip.fps / frames) * 100 + "%";
    $("seams").append(track);
  }
  tickMotion();
}
function tickMotion() {
  $("play").textContent = playing ? "일시 정지" : "재생";
  $("seek").value = Math.round(sec * 1000);
  $("time").textContent = sec.toFixed(2) + " / " + frames.toFixed(2) + " s";
  for (const m of models) {
    if (!m.clip || !m.scene) continue;
    let n = Math.min(m.clip.positions.length - 1, Math.floor(sec * m.clip.fps));
    m.scene.draw(n);
    let join = m.j.info.join_frames,
      which = join ? (n <= join[0] ? 0 : n < join[1] ? 1 : 2) : -1;
    m.phase.textContent =
      (join ? ["앞 동작 · ", "연결 · ", "뒤 동작 · "][which] : "") + n + " F";
    m.phase.classList.toggle("bridge", which === 1);
  }
}
function select(j, compare = false) {
  active = j;
  second = compare ? candidate(j) : null;
  view = 0;
  selectedFile = null;
  render();
}
function clearPanels() {
  for (const m of models) {
    m.scene?.destroy();
    m.audio?.pause();
  }
  models = [];
  $("panels").replaceChildren();
}
async function render() {
  const token = ++generation;
  window.galleryReady = false;
  clearPanels();
  sec = 0;
  t0 = 0;
  playing = true;
  spinning = false;
  wire = false;
  emphasis = true;
  $("timeline").hidden = true;
  const speech = active.task === "speech";
  if (speech) {
    document.body.classList.remove("wide");
    $("wide").textContent = "크게 보기";
  }
  $("modes").hidden = speech;
  $("panels").classList.toggle("speech", speech);
  $("panels").classList.toggle("duo", !!second);
  $("heading").textContent = second
    ? (active.note.compare === second.id && active.note.compareTitle) ||
      "결과 비교"
    : label(active);
  $("kind").textContent = second
    ? "Side by side"
    : codes[active.task] || active.task;
  $("one").classList.toggle("active", !second);
  $("two").classList.toggle("active", !!second);
  $("two").disabled = !candidate(active);
  $("toolbuttons").hidden = speech || active.task === "views";
  $("wire").hidden = isMotion(active);
  $("wire").classList.remove("active");
  $("turn").classList.remove("active");
  const showRig = [active, second].some((j) => j?.task === "rig");
  const showParts = [active, second].some(
    (j) => j?.task === "segment" && (j !== active || !selectedFile?.startsWith("part-")),
  );
  $("colour").hidden = !showRig && !showParts;
  $("colour").classList.add("active");
  $("colour").textContent = showRig
    ? (showParts ? "뼈대와 부품 색상" : "뼈대 표시")
    : "부품별 색상";
  $("hint").textContent = speech
    ? "시드를 누르면 해당 음성을 처음부터 재생합니다."
    : isMotion(active)
      ? "77관절 동작 미리보기 · 드래그로 회전"
      : active.task === "views"
        ? "시점 번호를 선택해 확인하세요."
        : "드래그로 회전 · 휠로 확대";
  const hash = active.id + (second ? "~" + second.id : "");
  history.replaceState(null, "", "#" + hash);
  drawList();
  details();
  await Promise.all(
    (second ? [active, second] : [active]).map((j, i) => pane(j, i, token)),
  );
  if (token !== generation) return;
  if (second && models.every((m) => m.scene)) {
    let syncing = false;
    for (const [idx, m] of models.entries()) {
      const other = models[1 - idx];
      m.scene.ctl.addEventListener("change", () => {
        if (syncing || token !== generation) return;
        syncing = true;
        const a = m.scene,
          b = other.scene;
        const diff = a.camera.position.clone().sub(a.ctl.target);
        diff.applyAxisAngle(
          a.camera.up,
          (other.j.note.yaw || 0) - (m.j.note.yaw || 0),
        );
        b.camera.position.copy(b.ctl.target).add(diff);
        b.camera.zoom = a.camera.zoom;
        b.camera.updateProjectionMatrix();
        b.ctl.update();
        b.draw();
        syncing = false;
      });
    }
  }
  timeline();
  window.galleryReady = true;
}
function frame(ms) {
  const dt = t0 ? Math.min(0.1, (ms - t0) / 1000) : 0;
  t0 = ms;
  if (window.galleryReady && playing && !$("timeline").hidden && frames > 0) {
    sec = (sec + dt * speed) % frames;
    tickMotion();
  }
  if (window.galleryReady && spinning && models[0]?.scene) {
    const s = models[0].scene,
      d = s.camera.position.clone().sub(s.ctl.target);
    s.pose(Math.atan2(d.x, d.z) + dt * 0.46);
  }
  requestAnimationFrame(frame);
}
$("one").onclick = () => select(active);
$("two").onclick = () => select(active, true);
$("play").onclick = () => {
  playing = !playing;
  tickMotion();
};
$("seek").oninput = () => {
  playing = false;
  sec = Number($("seek").value) / 1000;
  tickMotion();
};
$("rate").onchange = () => {
  speed = Number($("rate").value);
};
$("reset").onclick = () => {
  spinning = false;
  $("turn").classList.remove("active");
  for (const m of [...models].reverse()) {
    m.scene?.reset();
    if (m.j.note.angle != null) m.scene?.pose(m.j.note.angle);
  }
};
$("wire").onclick = () => {
  wire = !wire;
  $("wire").classList.toggle("active", wire);
  models.forEach((m) => m.scene?.wire(wire));
};
$("colour").onclick = () => {
  emphasis = !emphasis;
  $("colour").classList.toggle("active", emphasis);
  models.forEach((m) => m.scene?.toggle(emphasis));
};
$("turn").onclick = () => {
  spinning = !spinning;
  $("turn").classList.toggle("active", spinning);
};
$("wide").onclick = () => {
  const wide = document.body.classList.toggle("wide");
  $("wide").textContent = wide ? "기본 크기" : "크게 보기";
};
async function init() {
  const wasReady = window.galleryReady;
  window.galleryReady = false;
  try {
    const data = await get("/api/jobs", "json");
    all = data.items.sort(
      (a, b) =>
        (a.note.order ?? -1) - (b.note.order ?? -1) || b.finished - a.finished,
    );
    $("empty").hidden = !!all.length;
    $("workspace").hidden = !all.length;
    $("issue").textContent = data.skipped
      ? data.skipped +
        "개 폴더에 누락된 파일이나 잘못된 기록이 있어 건너뛰었습니다."
      : "";
    if (!all.length) {
      generation++;
      clearPanels();
      window.galleryReady = false;
      $("categories").replaceChildren();
      return;
    }
    const [a, b] = location.hash.slice(1).split("~");
    active = all.find((j) => j.id === a) || all[0];
    second =
      all.find((j) => j.id === b && compatible(active, j)) ||
      (!a && active.note.startCompare ? candidate(active) : null);
    group = "모두";
    view = 0;
    selectedFile = null;
    render();
  } catch (e) {
    window.galleryReady = wasReady;
    $("issue").textContent = e.message;
    console.error(e);
  }
}
$("refresh").onclick = init;
window.addEventListener("hashchange", init);
window.galleryTools = {
  select: (id) => select(all.find((j) => j.id === id)),
  pose: (a) => models[0].scene?.pose(a),
  seek: (s) => {
    playing = false;
    sec = s;
    tickMotion();
  },
  turn: (a) => models[0].scene?.turn(a),
  state: () => ({
    jobs: all.length,
    models: models.map((m) => [m.j.id, !!m.scene]),
  }),
};
init();
requestAnimationFrame(frame);
