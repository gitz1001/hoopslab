/* Hoops Lab form lab: jump shot mechanics from pose landmarks (side view).
 *
 * Pure functions only, so they run in the browser and under Node tests. Input is one entry per
 * video frame: { t: seconds, lm: [33 landmarks {x, y, visibility}] | null } in pixel units
 * (x right, y down), as produced by MediaPipe Pose Landmarker after scaling by the frame size.
 */
(function (root) {
  "use strict";
  // MediaPipe Pose landmark indexes
  const L = { nose: 0, lShoulder: 11, rShoulder: 12, lElbow: 13, rElbow: 14, lWrist: 15, rWrist: 16,
    lHip: 23, rHip: 24, lKnee: 25, rKnee: 26, lAnkle: 27, rAnkle: 28 };
  const MIN_VIS = 0.4;

  const deg = r => r * 180 / Math.PI;
  /** Angle ABC in degrees (at vertex B). */
  function angle(a, b, c) {
    const v1x = a.x - b.x, v1y = a.y - b.y, v2x = c.x - b.x, v2y = c.y - b.y;
    const n = Math.hypot(v1x, v1y) * Math.hypot(v2x, v2y);
    if (!n) return null;
    return deg(Math.acos(Math.max(-1, Math.min(1, (v1x * v2x + v1y * v2y) / n))));
  }
  const mean = a => a.reduce((s, v) => s + v, 0) / a.length;
  const sd = a => a.length < 2 ? 0 : Math.sqrt(a.reduce((s, v) => s + (v - mean(a)) ** 2, 0) / (a.length - 1));
  const ok = (...pts) => pts.every(p => p && (p.visibility === undefined || p.visibility >= MIN_VIS));

  /** Moving average of landmark positions over `k` frames each side (reduces pose jitter). */
  function smooth(frames, k = 1) {
    return frames.map((f, i) => {
      if (!f.lm) return f;
      const lm = f.lm.map((p, j) => {
        let sx = 0, sy = 0, n = 0;
        for (let d = -k; d <= k; d++) {
          const g = frames[i + d];
          if (g && g.lm && g.lm[j]) { sx += g.lm[j].x; sy += g.lm[j].y; n++; }
        }
        return { x: sx / n, y: sy / n, visibility: p.visibility };
      });
      return { t: f.t, lm };
    });
  }

  /** Shooting side: the wrist that gets highest (smallest y) in the clip. */
  function shootingSide(frames) {
    let l = Infinity, r = Infinity;
    for (const f of frames) {
      if (!f.lm) continue;
      if (ok(f.lm[L.lWrist])) l = Math.min(l, f.lm[L.lWrist].y);
      if (ok(f.lm[L.rWrist])) r = Math.min(r, f.lm[L.rWrist].y);
    }
    return r <= l ? "right" : "left";
  }

  /** Per-frame joint series for one side. */
  function series(frames, side) {
    const s = side === "left" ? "l" : "r";
    const J = { sh: L[s + "Shoulder"], el: L[s + "Elbow"], wr: L[s + "Wrist"], hip: L[s + "Hip"], knee: L[s + "Knee"], ank: L[s + "Ankle"] };
    return frames.map(f => {
      if (!f.lm) return { t: f.t };
      const p = k => f.lm[J[k]];
      const out = { t: f.t };
      if (ok(p("sh"), p("el"), p("wr"))) {
        out.elbow = angle(p("sh"), p("el"), p("wr"));
        // forearm angle above horizontal, independent of which way the shooter faces
        out.forearm = deg(Math.atan2(p("el").y - p("wr").y, Math.abs(p("wr").x - p("el").x)));
        out.wristY = p("wr").y;
        out.shoulderY = p("sh").y;
      }
      if (ok(p("hip"), p("knee"), p("ank"))) {
        out.knee = angle(p("hip"), p("knee"), p("ank"));
        out.hipY = p("hip").y;
        out.ankleY = p("ank").y;
      }
      if (ok(f.lm[L.nose])) out.noseY = f.lm[L.nose].y;
      return out;
    });
  }

  /** Standing height in pixels (ankle to nose, median of upright frames) for normalizing. */
  function standingHeight(rows) {
    const h = rows.filter(r => r.ankleY !== undefined && r.noseY !== undefined && r.knee > 160)
      .map(r => r.ankleY - r.noseY).sort((a, b) => a - b);
    return h.length ? h[Math.floor(h.length / 2)] : null;
  }

  /** Find shots: wrist clearly above the head, peaks at least `gap` seconds apart. */
  function findReleases(rows, gap = 1.0) {
    const cand = [];
    for (let i = 1; i < rows.length - 1; i++) {
      const r = rows[i];
      if (r.wristY === undefined || r.noseY === undefined || r.wristY > r.noseY) continue;
      const prev = rows[i - 1].wristY ?? Infinity, next = rows[i + 1].wristY ?? Infinity;
      if (r.wristY <= prev && r.wristY <= next) cand.push(i);
    }
    // keep the highest wrist peak within each `gap` window
    const peaks = [];
    for (const i of cand.sort((a, b) => rows[a].wristY - rows[b].wristY)) {
      if (peaks.every(j => Math.abs(rows[j].t - rows[i].t) >= gap)) peaks.push(i);
    }
    peaks.sort((a, b) => a - b);
    // release = first frame that reaches full arm extension (within 3° of the most extended
    // frame) in the 0.4 s up to the wrist peak; later frames are the follow-through hold
    return peaks.map(p => {
      let lo = p;
      while (lo > 0 && rows[p].t - rows[lo - 1].t <= 0.4) lo--;
      const win = rows.slice(lo, p + 1).map((r, k) => [r.elbow, lo + k]).filter(([e]) => e !== undefined);
      if (!win.length) return p;
      const max = Math.max(...win.map(([e]) => e));
      return win.find(([e]) => e >= max - 3)[1];
    });
  }

  const within = (rows, i, before, after = 0) =>
    rows.map((r, j) => [r, j]).filter(([r]) => r.t >= rows[i].t - before && r.t <= rows[i].t + after);

  /** Measure one shot around release frame index `ri`. */
  function measureShot(rows, ri, height) {
    const rel = rows[ri];
    const pre = within(rows, ri, 1.2);
    // load: deepest knee bend before release
    const loads = pre.filter(([r]) => r.knee !== undefined);
    const [load, li] = loads.length ? loads.reduce((a, b) => b[0].knee < a[0].knee ? b : a) : [null, null];
    // set point: where fast arm extension starts. Walk back from release while the elbow is
    // opening faster than 150°/s; the first slower frame is the loaded set position.
    let set = null;
    for (let i = ri; i > 0 && rel.t - rows[i - 1].t <= 0.6; i--) {
      const a = rows[i - 1], b = rows[i];
      if (a.elbow === undefined || b.elbow === undefined) break;
      if ((b.elbow - a.elbow) / (b.t - a.t) < 150) { set = a; break; }
    }
    if (!set) { // fallback: most bent elbow with the wrist above the shoulder
      const sets = within(rows, ri, 0.6).filter(([r]) => r.elbow !== undefined && r.wristY < r.shoulderY);
      if (sets.length) set = sets.reduce((x, y) => y[0].elbow < x[0].elbow ? y : x)[0];
    }
    // jump peak: highest hip (smallest y) within 0.6 s either side of release
    const hips = within(rows, ri, 0.6, 0.6).filter(([r]) => r.hipY !== undefined);
    const [hipPeak] = hips.length ? hips.reduce((a, b) => b[0].hipY < a[0].hipY ? b : a) : [null];
    const base = rows.find(r => r.ankleY !== undefined);
    return {
      t: rel.t,
      releaseIndex: ri,
      kneeBend: load ? 180 - load.knee : null,
      setElbow: set ? set.elbow : null,
      releaseElbow: rel.elbow ?? null,
      releaseAngle: rel.forearm ?? null,
      releaseHeight: height && base && rel.wristY !== undefined ? (base.ankleY - rel.wristY) / height : null,
      dipToRelease: load ? rel.t - load.t : null,
      releaseVsPeak: hipPeak ? rel.t - hipPeak.t : null,
      loadIndex: li,
    };
  }

  const METRICS = {
    kneeBend: { label: "Knee bend at load", unit: "°", tip: "How deep you dip before the jump (180 minus the smallest knee angle)." },
    setElbow: { label: "Elbow at set point", unit: "°", tip: "Elbow angle when the ball is loaded above your shoulder. Around 90° is the classic L." },
    releaseElbow: { label: "Elbow at release", unit: "°", tip: "Arm extension at release. Closer to 180° means a full, straight follow-through." },
    releaseAngle: { label: "Forearm angle at release", unit: "°", tip: "Forearm angle above horizontal at release, a rough proxy for arc." },
    releaseHeight: { label: "Release height", unit: "× height", tip: "Wrist height at release divided by your standing height (ankle to nose)." },
    dipToRelease: { label: "Dip to release", unit: "s", tip: "Time from the bottom of your dip to release. Shorter is a quicker shot." },
    releaseVsPeak: { label: "Release vs jump peak", unit: "s", tip: "Negative: released on the way up (one-motion). Positive: released after the top of the jump." },
  };

  /** Full analysis of a clip. Returns shooting side, per-frame series, shots and summary. */
  function analyze(frames, opts = {}) {
    const sm = smooth(frames, opts.smooth ?? 1);
    const side = opts.side && opts.side !== "auto" ? opts.side : shootingSide(sm);
    const rows = series(sm, side);
    const height = standingHeight(rows);
    const shots = findReleases(rows, opts.gap ?? 1.0).map(ri => measureShot(rows, ri, height));
    const summary = {};
    for (const k of Object.keys(METRICS)) {
      const v = shots.map(s => s[k]).filter(x => x !== null && x !== undefined);
      summary[k] = v.length ? { mean: mean(v), sd: sd(v), n: v.length } : null;
    }
    return { side, rows, shots, summary, height };
  }

  /** Compare a session summary with a saved baseline: differences in each metric's mean. */
  function compareBaseline(summary, baseline) {
    const out = {};
    for (const k of Object.keys(METRICS)) {
      const a = summary[k], b = baseline && baseline[k];
      out[k] = a && b ? a.mean - b.mean : null;
    }
    return out;
  }

  const api = { L, angle, smooth, shootingSide, series, standingHeight, findReleases, measureShot, analyze, compareBaseline, METRICS, mean, sd };
  if (typeof module !== "undefined" && module.exports) module.exports = api;
  else root.FormLab = api;
})(typeof window !== "undefined" ? window : globalThis);
