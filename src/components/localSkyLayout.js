import { shortLabel, starRadius, labelRadius } from './localGraphPresentation.js';

// In screen units, relax the settled layout once. Keep a narrow berth for
// titles below the larger bodies so users can still target the small stars.
export const atlasBody = (node) => node.kind === 'idea' || node.category === 'criterion' || node.kind === 'facet';
export function arrangeSky(nodes, layout, width, height, zoomCap = 2) {
  if (nodes.length < 5 || width < 250 || height < 190) return layout;
  const z = Math.min(zoomCap, layout.zoom);
  const crowd = Math.max(0, Math.min(1, (nodes.length - 130) / 320));
  const reserved = new Set(
    nodes
      .filter(atlasBody)
      .sort((a, b) => Number(b.kind === 'idea') - Number(a.kind === 'idea'))
      .slice(0, Math.max(5, Math.floor((width * height) / 28000))),
  );
  const units = nodes.map((node, i) => {
    const pos = layout.positions[i],
      locked = reserved.has(node);
    const r = starRadius(node) * z;
    const d = locked ? r + 3 : r + 1.5;
    const x = pos.x * layout.zoom * 1.116,
      y = pos.y * layout.zoom * 1.045;
    const t = Math.min(1, Math.hypot(x / (width * 0.48), y / (height * 0.48)));
    const expand = 1 + (0.25 + crowd * 0.24) * (1 - t);
    const weight = locked ? 0.32 : 1;
    return {
      x: x * expand,
      y: y * expand,
      weight,
      d,
      r,
      caption: labelRadius(node) * z,
      locked,
      w: locked ? Math.max(d + 4, Math.min(104, shortLabel(node.label).length * 6.2 + 7)) : d,
    };
  });
  // Separate the headline groups first and give the surrounding record
  // points the least expensive route around the reserved text.
  const largest = units.filter((u) => u.locked);
  for (let rep = 0; rep < 32; rep++) {
    for (let i = 0; i < largest.length; i++) {
      const a = largest[i];
      for (let j = 0; j < i; j++) {
        const b = largest[j],
          dx = a.x - b.x,
          dy = a.y - b.y;
        const tx = a.w + b.w + 6 - Math.abs(dx);
        const ty = a.d + b.d + 33 - Math.abs(dy);
        if (tx <= 0 || ty <= 0) continue;
        if (tx < ty * 1.35) {
          const move = (dx >= 0 ? 1 : -1) * 0.51 * tx;
          a.x += move;
          b.x -= move;
        } else {
          const move = (dy >= 0 ? 1 : -1) * 0.51 * ty;
          a.y += move;
          b.y -= move;
        }
      }
      bound(a);
    }
  }
  function bound(a) {
    const xlimit = width / 2 - a.w - 19;
    a.x = Math.max(-xlimit, Math.min(xlimit, a.x));
    const ylimit = height / 2 - a.d - 17;
    a.y = Math.max(-ylimit, Math.min(ylimit - (a.locked ? 24 : 0), a.y));
  }
  function shiftOut(star, major) {
    const x = star.x - major.x,
      y = star.y - (major.y + major.caption + 13);
    const u = major.w + star.d + 5 - Math.abs(x),
      v = 14 + star.d - Math.abs(y);
    if (u <= 0 || v <= 0) return;
    if (u < v * 1.28) star.x += u * (x >= 0 ? 1 : -1);
    else star.y += v * (y >= 0 ? 1 : -1);
  }
  for (let k = 0; k < 55; k++) {
    let worst = 0;
    for (let i = 0; i < units.length; i++) {
      const a = units[i];
      for (let j = 0; j < i; j++) {
        const b = units[j];
        if (a.locked && b.locked) continue;
        const limit = a.d + b.d + (a.locked || b.locked ? 8 : 2);
        const dx = a.x - b.x;
        if (Math.abs(dx) >= limit) continue;
        const dy = a.y - b.y;
        if (Math.abs(dy) >= limit) continue;
        const dist = Math.hypot(dx, dy);
        if (dist >= limit) continue;
        const delta = limit - dist;
        worst = Math.max(worst, delta);
        const m = delta / (a.weight + b.weight),
          mx = (dist > 0 ? dx / dist : 0.6) * m,
          my = (dist > 0 ? dy / dist : 0.8) * m;
        if (!a.locked) {
          a.x += mx * a.weight;
          a.y += my * a.weight;
        }
        if (!b.locked) {
          b.x -= mx * b.weight;
          b.y -= my * b.weight;
        }
      }
      if (!a.locked) for (const body of largest) shiftOut(a, body);
      bound(a);
    }
    if (worst < 0.02 && k > 8) break;
  }
  // Dense patches can trap a faint star between two labels. Move only
  // the trapped star to the nearest gap, keeping the settled camera still.
  const clearTitle = (x, y, star) =>
    !largest.some(
      (body) => Math.abs(x - body.x) < body.w + star.d + 1 && Math.abs(y - body.y - body.caption - 13) < star.d + 10,
    );
  for (const star of units) {
    if (star.locked || clearTitle(star.x, star.y, star)) continue;
    for (let n = 1; n <= 800; n++) {
      const distance = 5 * Math.sqrt(n);
      const x = star.x + Math.cos(n * 2.39996323) * distance;
      const y = star.y + Math.sin(n * 2.39996323) * distance;
      if (Math.abs(x) + star.d + 18 >= width / 2 || Math.abs(y) + star.d + 18 >= height / 2 || !clearTitle(x, y, star))
        continue;
      if (units.some((other) => other !== star && Math.hypot(x - other.x, y - other.y) < star.d + other.d + 1))
        continue;
      star.x = x;
      star.y = y;
      break;
    }
  }
  return { zoom: z, positions: units.map(({ x, y }) => ({ x: x / z, y: y / z })) };
}
