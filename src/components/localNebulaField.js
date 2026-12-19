// A sky is a temporary view of the currently visible graph. Only positions,
// node kinds and endpoint indices enter the renderer. No text or IDs leave it.
export function createCloud({ width, height, points, paths }) {
  const w = Math.round(width),
    h = Math.round(height);
  const image = new Uint8ClampedArray(w * h * 4);
  const rand = (() => {
    let s = 37;
    return () => {
      s ^= s << 13;
      s ^= s >>> 17;
      s ^= s << 5;
      return (s >>> 0) / 4294967296;
    };
  })();
  const table = new Float32Array(256 * 256);
  for (let i = 0; i < table.length; i++) table[i] = rand() * 2 - 1;
  function noise(x, y) {
    let X = Math.floor(x),
      Y = Math.floor(y),
      u = x - X,
      v = y - Y;
    u = u * u * (3 - 2 * u);
    v = v * v * (3 - 2 * v);
    const A = (Y & 255) << 8,
      B = ((Y + 1) & 255) << 8,
      C = X & 255,
      D = (X + 1) & 255;
    return (table[A + C] * (1 - u) + table[A + D] * u) * (1 - v) + (table[B + C] * (1 - u) + table[B + D] * u) * v;
  }
  const W = Math.ceil(w / 4),
    H = Math.ceil(h / 4);
  const density = new Float32Array(W * H),
    heat = new Float32Array(W * H);
  function stamp(target, x, y, radius, amount) {
    x /= 4;
    y /= 4;
    radius /= 4;
    const c = 1 / (radius * radius);
    const minX = Math.max(0, Math.floor(x - radius)),
      maxX = Math.min(W - 1, Math.ceil(x + radius));
    const minY = Math.max(0, Math.floor(y - radius)),
      maxY = Math.min(H - 1, Math.ceil(y + radius));
    for (let j = minY; j <= maxY; j++)
      for (let i = minX; i <= maxX; i++) {
        const d = 1 - ((j - y) * (j - y) + (i - x) * (i - x)) * c;
        if (d > 0) target[j * W + i] += d * d * d * amount;
      }
  }
  const l = Math.min(h, w * 0.64);
  const brightness = Math.min(1, Math.sqrt(150 / Math.max(1, paths.length)));
  const deg = new Uint32Array(points.length);
  for (const [a, b] of paths) {
    deg[a]++;
    deg[b]++;
    const [x, y] = points[a],
      [X, Y] = points[b];
    const n = Math.max(2, Math.ceil(Math.hypot(X - x, Y - y) / (l * 0.028)));
    for (let i = 0; i < n; i++) {
      const t = (i + 0.5) / n;
      stamp(density, x + t * (X - x), y + t * (Y - y), l * 0.133, (0.32 * brightness) / n);
    }
  }
  for (let i = 0; i < points.length; i++) {
    const [x, y, kind] = points[i];
    if (!deg[i]) continue;
    const strength = Math.min(2, Math.sqrt(deg[i])) * brightness;
    stamp(density, x, y, l * 0.258, 0.17 * strength);
    if (kind === 1) stamp(heat, x, y, l * 0.306, 0.8 * strength);
    if (kind === 2) stamp(heat, x, y, l * 0.19, -0.42 * strength);
  }
  function read(grid, x, y) {
    x = Math.min(W - 1.001, Math.max(0, x * 0.25));
    y = Math.min(H - 1.001, Math.max(0, y * 0.25));
    let X = x | 0,
      Y = y | 0,
      i = Y * W + X;
    x -= X;
    y -= Y;
    return (grid[i] * (1 - x) + grid[i + 1] * x) * (1 - y) + (grid[i + W] * (1 - x) + grid[i + W + 1] * x) * y;
  }
  function smooth(a, b, x) {
    const t = Math.min(1, Math.max(0, (x - a) / (b - a)));
    return t * t * (3 - 2 * t);
  }
  const unit = 1 / (l * 0.29);
  for (let j = 0; j < h; j++)
    for (let i = 0; i < w; i++) {
      const x = (i - w * 0.5) * unit + 22,
        y = (j - h * 0.5) * unit + 6;
      const u = noise(0.91 * x, 1.17 * y) + 0.33 * noise(2.4 * x, 2.4 * y);
      const v = noise(x + 5, 1.43 * y - 3) + 0.36 * noise(2.3 * x - 17, y * 2.72);
      const p = x + 0.37 * u + 0.12 * v,
        q = y + 0.42 * v - 0.11 * u;
      const a = noise(p * 1.57, q * 1.74 + 14);
      const b = noise(2.91 * q + 9, -2.88 * p + 13);
      const px = 4.3 * p + 0.93 * b - 0.35 * a,
        py = 4.3 * q + 0.85 * a + 0.48 * b;
      const n =
        noise(px, py) +
        0.47 * noise(2.11 * py, 2.01 * px) +
        0.24 * noise(4.1 * px, 4.55 * py) +
        0.11 * noise(9 * py, 8.3 * px);
      const dust = noise(1.31 * p - 0.34 * a, 2.5 * q + 0.23 * n + 4);
      const dx = i + l * (0.103 * u + 0.032 * a),
        dy = j + l * (0.095 * v + 0.034 * b);
      const base = 1 - Math.exp(-0.67 * read(density, dx, dy));
      const heatLevel = read(heat, dx, dy);
      const warm = smooth(0.12, 1.9, heatLevel + 0.28 * a + 0.35 * u + 0.18 * b);
      const rib = smooth(0.46, -0.03, Math.abs(a * 0.62 + b * 0.35 + n * 0.3));
      const filament = smooth(0.31, 0, Math.abs(0.66 * b + 0.55 * a + 0.36 * n - 0.12)) * smooth(0.94, -0.42, dust);
      const light = smooth(-0.54, 1.25, 0.65 * a + 0.41 * b + 0.42 * n - 0.26 * u);
      const dark = smooth(0.15, 0.85, dust + 0.28 * b + 0.13 * n);
      const edge = smooth(0, 0.15, Math.min(i / w, 1 - i / w, j / h, 1 - j / h));
      const k = (j * w + i) * 4;
      const span = edge * base * (0.205 + 0.64 * light + 0.2 * rib + 0.21 * n + 0.34 * filament) * (1 - 0.78 * dark);
      const steam = span * (0.45 + 0.55 * light);
      const ice = smooth(-0.48, 0.8, b - 0.18 * n + 0.25 * u);
      const grain = (rand() - 0.5) * (1.5 + base * 9) + Math.pow(rand(), 18) * span * 8;
      image[k] = 4 + span * 18 + steam * (15 + 52 * warm + 14 * ice) + grain;
      image[k + 1] = 8 + span * 28 + steam * (33 + 14 * warm + 5 * ice) + grain;
      image[k + 2] = 17 + span * 44 + steam * (54 - 31 * warm + 14 * ice) + grain;
      image[k + 3] = 255;
    }
  // Fine diffuse dust, deliberately below the size and contrast of stars.
  for (let i = 0; i < w * h * 0.021; i++) {
    const k = ((rand() * w * h) | 0) * 4;
    const value = rand() * (3 + Math.min(19, image[k + 2] * 0.47));
    image[k] += value * 0.88;
    image[k + 1] += value * 0.92;
    image[k + 2] += value;
  }
  return image;
}
