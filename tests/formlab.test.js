// Unit tests for app/static/formlab.js on a synthetic side-view clip (run: node tests/formlab.test.js)
const assert = require("assert");
const F = require("../app/static/formlab.js");

const lerp = (keys, p) => { // piecewise-linear through [[p, value], ...]
  for (let i = 1; i < keys.length; i++) {
    const [p0, v0] = keys[i - 1], [p1, v1] = keys[i];
    if (p <= p1) return v0 + (v1 - v0) * (p - p0) / (p1 - p0);
  }
  return keys[keys.length - 1][1];
};
const rad = d => d * Math.PI / 180;

// One shot cycle of 2 s: dip, set point at 90°, release at 175° on the way up, land, reset.
function pose(p) {
  const knee = lerp([[0, 178], [0.25, 178], [0.5, 120], [0.8, 178], [2, 178]], p);
  const jump = lerp([[0, 0], [0.6, 0], [0.95, 40], [1.3, 0], [2, 0]], p);
  const upper = lerp([[0, -70], [0.3, -20], [0.55, 55], [0.75, 75], [1.4, 75], [1.8, -70], [2, -70]], p); // above horizontal
  const elbowAng = lerp([[0, 170], [0.3, 60], [0.55, 90], [0.75, 90], [0.9, 175], [1.4, 175], [1.8, 170], [2, 170]], p);
  const ank = { x: 300, y: 600 - jump };
  const legH = 2 * 100 * Math.sin(rad(knee / 2));
  const hip = { x: 300, y: ank.y - legH };
  const kn = { x: 300 + 100 * Math.cos(rad(knee / 2)), y: ank.y - legH / 2 };
  const sh = { x: 300, y: hip.y - 150 };
  const nose = { x: 310, y: sh.y - 60 };
  const el = { x: sh.x + 70 * Math.cos(rad(upper)), y: sh.y - 70 * Math.sin(rad(upper)) };
  const back = Math.atan2(sh.y - el.y, sh.x - el.x); // direction elbow -> shoulder
  const fa = back + rad(elbowAng) * (Math.sin(rad(upper)) >= -0.5 ? 1 : -1);
  const wr = { x: el.x + 60 * Math.cos(fa), y: el.y + 60 * Math.sin(fa) };
  const lm = Array.from({ length: 33 }, () => ({ x: 300, y: 400, visibility: 1 }));
  const off = { x: 300, y: 450, visibility: 1 }; // non-shooting arm stays low
  Object.assign(lm, { 0: nose, 11: { ...sh }, 12: sh, 13: { ...off }, 14: el, 15: { ...off }, 16: wr,
    23: { ...hip }, 24: hip, 25: { ...kn }, 26: kn, 27: { ...ank }, 28: ank });
  lm.forEach(q => (q.visibility = 1));
  return lm;
}

const frames = [];
for (let i = 0; i < 4 * 30; i++) { const t = i / 30; frames.push({ t, lm: pose(t % 2) }); }
frames[10].lm = null; // a dropped frame must not break anything

// geometry sanity: the generator's elbow angle is recovered
assert(Math.abs(F.angle(frames[27].lm[12], frames[27].lm[14], frames[27].lm[16]) - 175) < 2);

const a = F.analyze(frames);
assert.strictEqual(a.side, "right");
assert.strictEqual(a.shots.length, 2, `expected 2 shots, got ${a.shots.length}`);
for (const s of a.shots) {
  assert(Math.abs(s.kneeBend - 60) < 6, `knee bend ${s.kneeBend}`);
  assert(Math.abs(s.setElbow - 90) < 10, `set elbow ${s.setElbow}`);
  assert(s.releaseElbow > 160, `release elbow ${s.releaseElbow}`);
  assert(s.releaseHeight > 1, `release height ${s.releaseHeight}`);
  assert(s.dipToRelease > 0.2 && s.dipToRelease < 0.6, `dip to release ${s.dipToRelease}`);
  assert(s.releaseVsPeak <= 0.05, `release vs peak ${s.releaseVsPeak}`);
}
assert(a.summary.kneeBend.sd < 2, "identical shots should be consistent");
const diff = F.compareBaseline(a.summary, { kneeBend: { mean: 50 } });
assert(Math.abs(diff.kneeBend - (a.summary.kneeBend.mean - 50)) < 1e-9 && diff.setElbow === null);
assert.strictEqual(F.analyze([]).shots.length, 0);
console.log("formlab tests passed:", a.shots.map(s => Object.fromEntries(Object.entries(s).map(([k, v]) => [k, typeof v === "number" ? +v.toFixed(2) : v]))));
