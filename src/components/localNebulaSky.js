// Run once per settled layout. The star map works with no background worker.
export function paintCloud(graph, layout, width, height, ready) {
  const factor = Math.min(0.5, 768 / width, 432 / height);
  const w = Math.round(width * factor),
    h = Math.round(height * factor);
  if (w < 10 || h < 10 || typeof Worker === 'undefined') return;
  const ids = new Map(graph.nodes.map((node, i) => [node.id, i]));
  const points = graph.nodes.map((node) => [
    (node.x * layout.zoom + width / 2) * factor,
    (node.y * layout.zoom + height / 2) * factor,
    node.category === 'criterion' ? 1 : node.kind === 'idea' ? 2 : 0,
  ]);
  const index = (endpoint) => ids.get(typeof endpoint === 'object' ? endpoint?.id : endpoint);
  const paths = graph.links
    .map((link) => [index(link.source), index(link.target)])
    .filter(([a, b]) => a !== undefined && b !== undefined && a !== b);
  if (!paths.length) return;
  let worker;
  try {
    worker = new Worker(new URL('./localNebula.worker.js', import.meta.url), { type: 'module' });
    worker.onmessage = ({ data }) => {
      try {
        const field = document.createElement('canvas');
        field.width = w;
        field.height = h;
        const context = field.getContext('2d');
        if (!context || data.length !== w * h * 4) return;
        context.putImageData(new ImageData(data, w, h), 0, 0);
        ready({ field, span: width / layout.zoom, tall: height / layout.zoom });
      } finally {
        worker.terminate();
      }
    };
    worker.onerror = () => worker.terminate();
    worker.postMessage({ points, paths, width: w, height: h });
    return worker;
  } catch {
    worker?.terminate();
  }
}

function hash(text) {
  let v = 0x811c9dc5;
  for (const c of text) v = Math.imul(v ^ c.charCodeAt(0), 16777619);
  return v >>> 0;
}

// Every resolvable light is a record. No world textures or moving particles.
export function paintStar(ctx, node, scale, intense) {
  const { x, y } = node;
  const key = node.category;
  const idea = node.kind === 'idea',
    criterion = key === 'criterion';
  const facet = node.kind === 'facet',
    source = node.kind === 'source' || node.kind === 'research_material';
  const rgb = criterion
    ? '255,193,113'
    : idea
      ? '160,206,255'
      : facet
        ? '204,191,255'
        : source
          ? '184,218,255'
          : key === 'barrier'
            ? '255,153,124'
            : '255,222,175';
  const variation = 0.9 + (hash(node.id) % 23) * 0.009;
  const pixels = criterion ? 6.5 : idea ? 4.75 : facet ? 3.9 : source ? 1.8 : 2.4;
  const raw = Math.max(1.32, pixels * variation * Math.pow(Math.max(0.22, scale) / 1.72, 0.67)) * (intense ? 1.16 : 1);
  const core = Math.min(15, raw) / scale;
  const spread = criterion ? 7.8 : idea ? 6.9 : facet ? 5.8 : 4.8;
  const glow = core * spread;
  const gradient = ctx.createRadialGradient(x, y, 0, x, y, glow);
  gradient.addColorStop(0, '#fffefa');
  gradient.addColorStop(0.46 / spread, criterion ? '#fff5d5' : idea ? '#f4faff' : '#fff8ed');
  gradient.addColorStop(0.82 / spread, 'rgba(' + rgb + ',.98)');
  gradient.addColorStop(1.1 / spread, 'rgba(' + rgb + ',.46)');
  gradient.addColorStop(1.6 / spread, 'rgba(' + rgb + ',' + (criterion ? 0.25 : 0.16) + ')');
  gradient.addColorStop(2.6 / spread, 'rgba(' + rgb + ',' + (criterion ? 0.12 : 0.057) + ')');
  gradient.addColorStop(0.78, 'rgba(' + rgb + ',.012)');
  gradient.addColorStop(1, 'rgba(' + rgb + ',0)');
  ctx.fillStyle = gradient;
  ctx.fillRect(x - glow, y - glow, 2 * glow, 2 * glow);
}
