import { expect, it, vi } from 'vitest';
import { createCloud } from './localNebulaField.js';
import { paintCloud } from './localNebulaSky.js';
import { arrangeSky } from './localSkyLayout.js';
import { SKY } from './localGraphPresentation.js';

it('generates no planet or glow around an isolated record', () => {
  const common = { width: 48, height: 36, paths: [] };
  const blank = createCloud({ ...common, points: [] });
  const points = [
    [15, 14, 1],
    [29, 21, 2],
  ];
  expect(createCloud({ ...common, points })).toEqual(blank);
  const input = { ...common, points, paths: [[0, 1]] };
  const cloud = createCloud(input);
  expect(cloud).not.toEqual(blank);
  expect(createCloud(input)).toEqual(cloud);
});

it('keeps labels, source URLs, and record IDs out of the low-resolution renderer', () => {
  const postMessage = vi.fn();
  const worker = class {
    postMessage = postMessage;
    terminate = vi.fn();
  };
  vi.stubGlobal('Worker', worker);
  try {
    const nodes = [
      { id: 'left', label: '判断基準', category: 'criterion', x: -20, y: 30 },
      { id: 'right', label: '出典', url: 'https://example.org/', x: 20, y: -30 },
    ];
    const graph = {
      nodes,
      links: [
        { source: nodes[0], target: 'right' },
        { source: 'left', target: 'left' },
        { source: 'missing', target: 'right' },
      ],
    };
    const job = paintCloud(graph, { zoom: 2 }, 3840, 2160, vi.fn());
    expect(postMessage).toHaveBeenCalledWith({
      points: [
        [376, 228, 1],
        [392, 204, 0],
      ],
      paths: [[0, 1]],
      width: 768,
      height: 432,
    });
    job.onerror();
    expect(job.terminate).toHaveBeenCalledOnce();
    expect(paintCloud({ nodes, links: [] }, { zoom: 1 }, 800, 400, vi.fn())).toBeUndefined();
    expect(postMessage).toHaveBeenCalledOnce();
  } finally {
    vi.unstubAllGlobals();
  }
});

it('retains 500 points, including unconnected records, without mutating their positions', () => {
  const nodes = Array.from({ length: 500 }, (_, i) => ({
    [SKY]: true,
    label: '調査メモ',
    kind: i % 40 ? 'source' : 'idea',
    id: String(i),
  }));
  const layout = {
    zoom: 2,
    positions: nodes.map((_, i) => ({ x: (i % 25) * 16 - 192, y: Math.floor(i / 25) * 12 - 114 })),
  };
  const first = arrangeSky(nodes, layout, 1020, 650);
  expect(first.positions).toHaveLength(500);
  expect(first).toEqual(arrangeSky(nodes, layout, 1020, 650));
  for (const { x, y } of first.positions) {
    expect(Math.abs(x * first.zoom)).toBeLessThan(510);
    expect(Math.abs(y * first.zoom)).toBeLessThan(325);
  }
  expect(layout.positions[0]).toEqual({ x: -192, y: -114 });
});
