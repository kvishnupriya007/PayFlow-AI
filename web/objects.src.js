/* Renders the 3D objects used as images on the site: open web/objects.html#brain and the canvas is the picture.
   Build: npx esbuild web/objects.src.js --bundle --minify --format=esm --outfile=web/objects.js */
import {
  BoxGeometry, CanvasTexture, CylinderGeometry, DirectionalLight, ExtrudeGeometry, Group, IcosahedronGeometry, LatheGeometry, Mesh, MeshPhysicalMaterial,
  NeutralToneMapping, PerspectiveCamera, PMREMGenerator, Scene, Shape, SRGBColorSpace, TorusGeometry, Vector2, Vector3, WebGLRenderer,
} from "three";
import { RoomEnvironment } from "three/addons/environments/RoomEnvironment.js";

const gloss = (color, more = {}) => new MeshPhysicalMaterial({ color, roughness: 0.3, clearcoat: 0.8, clearcoatRoughness: 0.18, ...more });
function rounded(w, h, r) {
  const s = new Shape(), x = -w / 2, y = -h / 2;
  s.moveTo(x + r, y); s.lineTo(x + w - r, y); s.quadraticCurveTo(x + w, y, x + w, y + r); s.lineTo(x + w, y + h - r); s.quadraticCurveTo(x + w, y + h, x + w - r, y + h);
  s.lineTo(x + r, y + h); s.quadraticCurveTo(x, y + h, x, y + h - r); s.lineTo(x, y + r); s.quadraticCurveTo(x, y, x + r, y); return s;
}
function slab(w, h, d, r, material, bevel = 0.06) {
  const m = new Mesh(new ExtrudeGeometry(rounded(w, h, r), { depth: d, bevelEnabled: true, bevelThickness: bevel, bevelSize: bevel, bevelSegments: 8, curveSegments: 24 }), material);
  m.geometry.center(); return m;
}
function faceTexture(w, h, paint) {
  const c = document.createElement("canvas"); c.width = w; c.height = h; const ctx = c.getContext("2d"); paint(ctx, w, h);
  const t = new CanvasTexture(c); t.colorSpace = SRGBColorSpace; t.anisotropy = 8; return t;
}
function texturedSlab(w, h, d, r, texture, side) {
  const m = slab(w, h, d, r, gloss("#fff"), 0.04), pos = m.geometry.attributes.position, uv = m.geometry.attributes.uv;
  for (let n = 0; n < pos.count; n++) uv.setXY(n, pos.getX(n) / (w + 0.08) + 0.5, pos.getY(n) / (h + 0.08) + 0.5);
  m.material = [gloss("#ffffff", { map: texture, roughness: 0.45, clearcoat: 0.4 }), gloss(side)]; return m;
}
function check(ctx, x, y, s, color = "#fff", width = 0.22) {
  ctx.strokeStyle = color; ctx.lineWidth = s * width; ctx.lineCap = ctx.lineJoin = "round"; ctx.beginPath(); ctx.moveTo(x - s * 0.42, y); ctx.lineTo(x - s * 0.1, y + s * 0.32); ctx.lineTo(x + s * 0.45, y - s * 0.34); ctx.stroke();
}

/* ---------- objects ---------- */
function brain() {
  const g = new Group(), mat = gloss("#256f50", { roughness: 0.32, clearcoat: 1, sheen: 0.5, sheenColor: "#8fdcb6" });
  for (const side of [-1, 1]) {
    const geo = new IcosahedronGeometry(1, 64), p = geo.attributes.position, v = new Vector3();
    for (let i = 0; i < p.count; i++) {
      v.fromBufferAttribute(p, i);
      const fold = Math.sin(7 * v.z + 3 * Math.sin(5 * v.y)) * Math.cos(6 * v.y + 2.5 * Math.sin(4 * v.z)) + 0.45 * Math.sin(11 * v.y + 2 * v.z);
      const ridge = 1 - Math.abs(fold) * 0.5;
      v.multiplyScalar(1 + 0.09 * ridge); v.x *= 0.56; v.y *= 0.78; v.z *= 1.15;
      if (v.y < -0.35) v.y = -0.35 + (v.y + 0.35) * 0.55;
      p.setXYZ(i, v.x + side * 0.5, v.y, v.z);
    }
    geo.computeVertexNormals(); g.add(new Mesh(geo, mat));
  }
  const stem = new Mesh(new CylinderGeometry(0.18, 0.12, 0.6, 32), gloss("#1f5c46")); stem.position.set(0, -0.62, -0.25); stem.rotation.x = 0.4; g.add(stem);
  g.rotation.set(0.12, -0.95, 0); g.scale.setScalar(1.15); return g;
}
function checklist() {
  const g = new Group(), tex = faceTexture(600, 760, (ctx, w, h) => {
    ctx.fillStyle = "#fbfaf6"; ctx.fillRect(0, 0, w, h);
    [150, 330, 510].forEach((y, n) => {
      ctx.fillStyle = "#1d6b4b"; ctx.beginPath(); ctx.roundRect(60, y - 60, 120, 120, 30); ctx.fill(); check(ctx, 120, y, 70);
      ctx.fillStyle = "#cfe3d8"; ctx.beginPath(); ctx.roundRect(220, y - 34, n === 1 ? 260 : 320, 30, 15); ctx.roundRect(220, y + 14, 200, 24, 12); ctx.fill();
    });
  });
  const back = slab(1.9, 2.3, 0.12, 0.16, gloss("#1f6b4d")); back.position.set(0.22, -0.16, -0.2); back.rotation.z = -0.08; g.add(back);
  const front = texturedSlab(1.9, 2.3, 0.06, 0.16, tex, "#e4f1ea"); g.add(front);
  g.rotation.set(-0.2, -0.45, 0.04); return g;
}
function shield() {
  const s = new Shape(); s.moveTo(0, 1.1); s.bezierCurveTo(0.35, 0.86, 0.66, 0.78, 0.95, 0.76); s.bezierCurveTo(0.98, -0.1, 0.66, -0.78, 0, -1.12); s.bezierCurveTo(-0.66, -0.78, -0.98, -0.1, -0.95, 0.76); s.bezierCurveTo(-0.66, 0.78, -0.35, 0.86, 0, 1.1);
  const g = new Group(), body = new Mesh(new ExtrudeGeometry(s, { depth: 0.3, bevelEnabled: true, bevelThickness: 0.1, bevelSize: 0.09, bevelSegments: 8, curveSegments: 32 }), gloss("#1d6b4b", { clearcoat: 1 }));
  g.add(body);
  const tick = new Group(), white = gloss("#f6f3ee");
  const bar = (w, x, y, r) => { const m = new Mesh(new BoxGeometry(w, 0.2, 0.16), white); m.position.set(x, y, 0.45); m.rotation.z = r; tick.add(m); };
  bar(0.5, -0.24, -0.1, -0.8); bar(0.95, 0.2, 0.07, 0.9); g.add(tick);
  g.rotation.set(0.05, -0.4, 0); return g;
}
function envelope() {
  const g = new Group(), W = 2.4, H = 1.6;
  const back = slab(W, H, 0.08, 0.12, gloss("#1f6b4d")); g.add(back);
  const pocket = new Shape(); pocket.moveTo(-W / 2, -H / 2); pocket.lineTo(W / 2, -H / 2); pocket.lineTo(W / 2, H / 2 - 0.05); pocket.lineTo(0, -0.05); pocket.lineTo(-W / 2, H / 2 - 0.05); pocket.closePath();
  const front = new Mesh(new ExtrudeGeometry(pocket, { depth: 0.06, bevelEnabled: true, bevelThickness: 0.04, bevelSize: 0.04, bevelSegments: 6 }), gloss("#2a8a5f")); front.position.z = 0.12; g.add(front);
  const paper = slab(2.0, 1.3, 0.02, 0.06, gloss("#fbfaf6", { roughness: 0.6 }), 0.01); paper.position.set(0, 0.35, 0.06); g.add(paper);
  g.rotation.set(0.1, -0.45, 0); return g;
}
function invoice() {
  const tex = faceTexture(640, 820, (ctx, w, h) => {
    ctx.fillStyle = "#fbfaf6"; ctx.fillRect(0, 0, w, h);
    ctx.fillStyle = "#1d6b4b"; ctx.beginPath(); ctx.roundRect(60, 60, 200, 34, 17); ctx.fill();
    ctx.fillStyle = "#cfe3d8"; for (let n = 0; n < 6; n++) { ctx.beginPath(); ctx.roundRect(60, 180 + n * 80, n % 2 ? 380 : 500, 26, 13); ctx.fill(); }
    ctx.fillStyle = "#1d6b4b"; ctx.beginPath(); ctx.roundRect(360, 690, 220, 60, 30); ctx.fill();
  });
  const g = new Group(), doc = texturedSlab(1.8, 2.3, 0.05, 0.12, tex, "#e4f1ea"); g.add(doc);
  const corner = slab(0.5, 0.5, 0.06, 0.1, gloss("#1f6b4d")); corner.position.set(0.72, -1.02, 0.08); g.add(corner);
  g.rotation.set(-0.15, -0.5, 0.06); return g;
}
function paid() {
  const g = new Group(), disc = new Mesh(new LatheGeometry([[0, -0.18], [0.92, -0.18], [1, -0.1], [1, 0.1], [0.92, 0.18], [0, 0.18]].map(([x, y]) => new Vector2(x, y)), 96), gloss("#1d6b4b", { clearcoat: 1 }));
  disc.rotation.x = Math.PI / 2; g.add(disc);
  const ring = new Mesh(new TorusGeometry(0.98, 0.05, 16, 96), gloss("#8fdcb6")); g.add(ring);
  const white = gloss("#f6f3ee"), bar = (w, x, y, r) => { const m = new Mesh(new BoxGeometry(w, 0.2, 0.14), white); m.position.set(x, y, 0.22); m.rotation.z = r; g.add(m); };
  bar(0.5, -0.22, -0.08, -0.8); bar(0.95, 0.2, 0.08, 0.9);
  g.rotation.set(0.15, -0.5, 0); return g;
}
function coin() {
  const g = new Group(), gold = gloss("#ffc93a", { metalness: 0.25, roughness: 0.25 }), deep = gloss("#fff0b8", { metalness: 0.1 });
  const rim = [[0, -0.1], [0.82, -0.1], [0.84, -0.15], [0.96, -0.15], [1, -0.11], [1, 0.11], [0.96, 0.15], [0.84, 0.15], [0.82, 0.1], [0, 0.1]].map(([x, y]) => new Vector2(x, y));
  const body = new Mesh(new LatheGeometry(rim, 72), gold); body.rotation.x = Math.PI / 2; g.add(body);
  const b = (w, h, x, y, r = 0) => { const m = new Mesh(new BoxGeometry(w, h, 0.1), deep); m.position.set(x, y, 0.12); m.rotation.z = r; g.add(m); };
  b(0.84, 0.13, 0, 0.5); b(0.84, 0.13, 0, 0.22); b(0.36, 0.13, -0.24, -0.06); b(0.82, 0.14, 0.02, -0.32, -0.82);
  const bowl = new Mesh(new TorusGeometry(0.28, 0.065, 12, 32, Math.PI), deep); bowl.rotation.z = -Math.PI / 2; bowl.position.set(-0.06, 0.22, 0.12); g.add(bowl);
  return g;
}
function chart() {
  const g = new Group(), base = slab(2.8, 1.3, 0.16, 0.1, gloss("#0f2c22")); base.rotation.x = -Math.PI / 2; base.position.y = -0.95; g.add(base);
  [0.5, 0.8, 0.65, 1.15, 1.6].forEach((h, n) => {
    const m = slab(0.32, h, 0.32, 0.06, gloss(n === 4 ? "#8fdcb6" : "#2a8a5f", { transmission: 0.2 })); m.position.set(-1 + n * 0.5, -0.85 + h / 2, 0); g.add(m);
  });
  const c = coin(); c.scale.setScalar(0.55); c.position.set(0.95, 0.75, 0.5); c.rotation.set(0.1, -0.5, 0.1); g.add(c);
  g.rotation.set(0.25, -0.55, 0); return g;
}
function tile(paint) { // an app tile for the integrations cluster
  const tex = faceTexture(400, 400, (ctx, w, h) => { ctx.fillStyle = "#ffffff"; ctx.fillRect(0, 0, w, h); paint(ctx, w, h); });
  return texturedSlab(1, 1, 0.22, 0.22, tex, "#e9ece9");
}
function apps() {
  const g = new Group(), img = (src) => new Promise((ok) => { const i = new Image(); i.onload = () => ok(i); i.src = src; });
  return Promise.all(["gmail", "excel", "teams", "whatsapp"].map((n) => img(`/static/img/brand-${n}.svg`))).then((icons) => {
    const spots = [[-0.75, -0.2, 0.3, 0.25], [0.15, 0.45, 0, -0.15], [0.95, -0.05, -0.2, 0.12], [0.2, -0.75, 0.25, 0.05]];
    icons.forEach((icon, n) => { const t = tile((ctx) => ctx.drawImage(icon, 80, 80, 240, 240)); const [x, y, z, r] = spots[n]; t.position.set(x, y, z); t.rotation.set(0.1, -0.35 + r, r * 0.5); t.scale.setScalar(0.9); g.add(t); });
    return g;
  });
}
const MAKERS = { brain, checklist, shield, envelope, invoice, paid, coin, chart, apps };

/* ---------- render ---------- */
const size = Number(new URLSearchParams(location.search).get("size") || 800);
const canvas = document.getElementById("c"); canvas.width = canvas.height = size;
const renderer = new WebGLRenderer({ canvas, antialias: true, alpha: true, preserveDrawingBuffer: true });
renderer.toneMapping = NeutralToneMapping; renderer.toneMappingExposure = 1.05; renderer.setSize(size, size, false);
const scene = new Scene(); scene.environment = new PMREMGenerator(renderer).fromScene(new RoomEnvironment(), 0.04).texture; scene.environmentIntensity = 0.8;
const key = new DirectionalLight(0xffffff, 2.2); key.position.set(-4, 6, 8); scene.add(key);
const rim = new DirectionalLight("#8fdcb6", 1.2); rim.position.set(5, 1, -4); scene.add(rim);
const camera = new PerspectiveCamera(26, 1, 0.1, 50); camera.position.set(0, 0.3, 8); camera.lookAt(0, 0, 0);
Promise.resolve(MAKERS[location.hash.slice(1)]()).then((obj) => { scene.add(obj); renderer.render(scene, camera); document.title = "ready"; });
