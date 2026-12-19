import { useEffect, useRef, useState } from 'react';

const DIRECTIONS = { arrowleft: [-1, 0], arrowright: [1, 0], arrowup: [0, -1], arrowdown: [0, 1] };

export function useSkyNavigation({ graphRef, container, dimensions, nodes, selected, hoveredId, selectNode, clearSelection }) {
  const initial = useRef(null);
  const motion = useRef(0);
  const [keyFocus, setKeyFocus] = useState('');
  const [atmosphere, setAtmosphere] = useState(true);
  const endMotion = () => {
    if (motion.current) cancelAnimationFrame(motion.current);
    motion.current = 0;
  };
  useEffect(() => endMotion, []);

  const focusFrame = () => container.current?.parentElement?.focus({ preventScroll: true });
  const dismiss = () => {
    endMotion();
    clearSelection();
    setKeyFocus('');
    focusFrame();
  };

  const focusOn = (node) => {
    const graph = graphRef.current;
    if (!node || !graph || !initial.current) return;
    endMotion();
    focusFrame();
    const start = graph.centerAt(), scale = graph.zoom(), started = performance.now();
    const instant = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    const target = Math.max(scale, Math.min(6, Math.max(3.4, initial.current.zoom * 2.65)));
    const tick = (time) => {
      const p = instant ? 1 : Math.max(0, Math.min(1, (time - started) / 430));
      const t = p * p * (3 - 2 * p);
      graph.zoom(scale + (target - scale) * t, 0);
      graph.centerAt(start.x + (node.x - start.x) * t, start.y + (node.y - start.y) * t, 0);
      motion.current = p < 1 ? requestAnimationFrame(tick) : 0;
    };
    motion.current = requestAnimationFrame(tick);
  };

  const keys = (event) => {
    if (!initial.current || event.ctrlKey || event.metaKey || event.altKey || event.isComposing) return;
    const key = event.key.toLowerCase();
    if (event.target !== event.currentTarget && !['escape', '0', 'f', 'n'].includes(key)) return;
    const graph = graphRef.current;
    if (key === 'escape') return dismiss();
    if (key === '0') {
      dismiss();
      graph.centerAt(0, 0, 0);
      graph.zoom(initial.current.zoom, 0);
      return;
    }
    if (key === 'n') {
      if (!event.repeat) setAtmosphere(value => !value);
      return;
    }
    if (['+', '=', '-'].includes(key)) {
      event.preventDefault();
      endMotion();
      graph.zoom(graph.zoom() * (key === '-' ? 0.78 : 1.28), 0);
      return;
    }
    const current = nodes.find(node => node.id === keyFocus);
    if (key === 'f') return focusOn(current ?? nodes.find(node => node.id === (selected?.id ?? hoveredId)));
    if (current && (key === 'enter' || key === ' ')) {
      event.preventDefault();
      if (!event.repeat) selectNode(current);
      return;
    }
    const direction = DIRECTIONS[key];
    if (!direction) return;
    event.preventDefault();
    endMotion();
    const center = current ?? graph.centerAt();
    let best = null, value = Infinity;
    // Prefer a nearby star aligned with the requested direction.
    for (const node of nodes) {
      if (current === node) continue;
      const dx = node.x - center.x, dy = node.y - center.y;
      if (current && dx * direction[0] + dy * direction[1] <= 0) continue;
      const score = Math.hypot(dx, dy) + (current ? Math.abs(dx * direction[1] - dy * direction[0]) * 1.8 : 0);
      if (score < value) { value = score; best = node; }
    }
    if (best) {
      setKeyFocus(best.id);
      const pos = graph.graph2ScreenCoords(best.x, best.y);
      if (pos.x < 28 || pos.x > dimensions.width - 28 || pos.y < 28 || pos.y > dimensions.height - 28) {
        graph.centerAt(best.x, best.y, 0);
      }
    }
  };
  return { keys, keyFocus, setKeyFocus, atmosphere, initial, focusOn, endMotion, focusFrame, dismiss };
}
