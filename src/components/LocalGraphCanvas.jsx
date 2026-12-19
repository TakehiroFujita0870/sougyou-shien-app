import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { COLORS, SKY, graphLabelPlacements, nodeKindLabel, relationStatusLabel, shortLabel, starRadius } from './localGraphPresentation.js';
import { fitWideGraph } from './localGraphLayout.js';
import { graphHitTarget, isGraphClick } from './localGraphInteraction.js';
import { safePublicCitationUrl } from '../runtime/publicCitationUrl.js';

import { useSkyNavigation } from './useSkyNavigation.js';
import { paintCloud, paintStar } from './localNebulaSky.js';
import { arrangeSky } from './localSkyLayout.js';

const INITIAL_ZOOM = 0.9;
const EMPTY_GRAPH = { nodes: [], links: [] };

function endpointId(endpoint) {
  return typeof endpoint === 'object' ? endpoint?.id : endpoint;
}

function tooltip(text) {
  const label = document.createElement('span');
  label.textContent = text;
  return label;
}

function relationshipText(edge, labelsById) {
  const source = labelsById.get(endpointId(edge.source)) ?? '名称を確認できない記録';
  const target = labelsById.get(endpointId(edge.target)) ?? '名称を確認できない記録';
  return `${source} → ${edge.label} → ${target}`;
}

function evidencePolarityLabel(polarity) {
  if (polarity === 'supports') return '支持';
  if (polarity === 'contradicts') return '反証';
  if (polarity === 'neutral') return '補足';
  return '根拠';
}

function evidenceStatusLabel(status) {
  return status === 'active' ? '有効' : '状態未設定';
}

function drawStarlight(context, x, y, radius, color) {
  const haloRadius = radius * 1.8;
  const halo = context.createRadialGradient(x, y, 0, x, y, haloRadius);
  halo.addColorStop(0, `${color}b0`);
  halo.addColorStop(0.12, `${color}66`);
  halo.addColorStop(0.32, `${color}32`);
  halo.addColorStop(0.65, `${color}08`);
  halo.addColorStop(1, `${color}00`);
  context.fillStyle = halo;
  context.beginPath();
  context.arc(x, y, haloRadius, 0, Math.PI * 2);
  context.fill();
}

export function LocalGraphCanvas({ client, nodes, edges, sky = false }) {
  const container = useRef(null);
  const graphRef = useRef(null);
  const [graphReady, setGraphReady] = useState(false);
  const attachGraph = useCallback((graph) => {
    graphRef.current = graph;
    if (!graph) return;
    // Configure before the library's deferred warmup, not after visible motion.
    graph.d3Force('charge')?.strength(-18).distanceMax(160);
    graph.d3Force('link')?.distance(30);
    // A fixed initial scale also disables the library's node-count auto-zoom.
    graph.zoom(INITIAL_ZOOM, 0);
    setGraphReady(true);
  }, []);
  const [selected, setSelected] = useState(null);
  const [hoveredId, setHoveredId] = useState('');
  const [Graph2D, setGraph2D] = useState(null);
  const [dimensions, setDimensions] = useState({ width: 0, height: 0 });
  const [cloud, setCloud] = useState(null);
  const skyWorker = useRef(null);
  useEffect(() => () => skyWorker.current?.terminate(), []);
  const preparedGraph = useRef(null);
  const [layoutReady, setLayoutReady] = useState(false);
  const labelPlacements = useRef(new Map());
  const pointerPress = useRef(null);
  const [provenanceRequest, setProvenanceRequest] = useState({ assertionId: '', attempt: 0 });
  const [provenance, setProvenance] = useState(null);
  const [renderError, setRenderError] = useState(false);
  const graphData = useMemo(() => ({
    nodes: nodes.map((node) => ({ ...node, [SKY]: sky })),
    links: edges.map((edge) => ({ ...edge })),
  }), [nodes, edges, sky]);
  const labelsById = new Map(nodes.map((node) => [node.id, node.label]));
  const semanticEdges = edges.filter((edge) => edge.assertionId);
  const selectedAssertionId = selected?.type === 'semantic-edge' ? selected.assertionId : '';
  const selectedNodeIds = new Set();
  if (selected?.type === 'node') selectedNodeIds.add(selected.id);
  if (selected?.type === 'semantic-edge') {
    selectedNodeIds.add(endpointId(selected.source));
    selectedNodeIds.add(endpointId(selected.target));
  }
  if (selected?.type === 'node') {
    for (const edge of edges) {
      if (endpointId(edge.source) === selected.id) selectedNodeIds.add(endpointId(edge.target));
      if (endpointId(edge.target) === selected.id) selectedNodeIds.add(endpointId(edge.source));
    }
  }
  const selectedNodeRelations = selected?.type === 'node'
    ? semanticEdges.filter((edge) => endpointId(edge.source) === selected.id || endpointId(edge.target) === selected.id)
    : [];
  useEffect(() => {
    let active = true;
    import('react-force-graph-2d').then(({ default: ForceGraph2D }) => {
      if (active) setGraph2D(() => ForceGraph2D);
    }).catch((error) => {
      if (!active) return;
      console.error('Local graph rendering failed', error);
      setRenderError(true);
    });
    return () => { active = false; };
  }, []);

  useEffect(() => {
    const element = container.current;
    if (!element) return undefined;
    const updateSize = () => {
      const bounds = element.getBoundingClientRect();
      const width = element.clientWidth || bounds.width || 0;
      const height = element.clientHeight || bounds.height || 0;
      setDimensions((previous) => previous.width === width && previous.height === height
        ? previous : { width, height });
    };
    updateSize();
    if (typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(updateSize);
    observer.observe(element);
    return () => observer.disconnect();
  }, []);

  const selectSemanticEdge = (edge) => {
    setSelected({ ...edge, source: endpointId(edge.source), target: endpointId(edge.target), type: 'semantic-edge' });
    setProvenance(null);
    setProvenanceRequest((previous) => ({ assertionId: sky ? edge.assertionId : '', attempt: previous.attempt + 1 }));
    if (sky) focusFrame();
  };

  const selectNode = (node) => {
    const url = node.kind === 'source' ? safePublicCitationUrl(node.url) : null;
    if (url) {
      window.open(url, '_blank', 'noopener,noreferrer');
      return;
    }
    setProvenance(null);
    setProvenanceRequest((previous) => ({ assertionId: '', attempt: previous.attempt + 1 }));
    setSelected({ type: 'node', id: node.id, kind: node.kind, label: node.label });
  };

  const clearSelection = () => {
    setSelected(null);
    setProvenance(null);
    setProvenanceRequest((previous) => ({ assertionId: '', attempt: previous.attempt + 1 }));
  };

  const { keys, keyFocus, setKeyFocus, atmosphere, initial, focusOn, endMotion, focusFrame, dismiss } =
    useSkyNavigation({ graphRef, container, dimensions, nodes: graphData.nodes, selected, hoveredId, selectNode, clearSelection });

  const refreshCloud = () => {
    if (!sky || !initial.current) return;
    skyWorker.current?.terminate();
    const worker = paintCloud(graphData, initial.current, dimensions.width, dimensions.height, (next) => {
      if (skyWorker.current === worker) setCloud(next);
    });
    skyWorker.current = worker;
  };

  const prepareLayout = () => {
    if (!graphReady || preparedGraph.current === graphData) return;
    const raw = fitWideGraph(graphData.nodes, dimensions.width || 800, dimensions.height || 500);
    if (!raw) return;
    const layout = sky ? arrangeSky(graphData.nodes, raw, dimensions.width, dimensions.height) : raw;
    preparedGraph.current = graphData;
    graphData.nodes.forEach((node, index) => {
      Object.assign(node, layout.positions[index], { vx: 0, vy: 0 });
    });
    graphRef.current.centerAt(0, 0, 0);
    graphRef.current.zoom(layout.zoom, 0);
    initial.current = layout;
    setLayoutReady(true);
    setCloud(null);
    refreshCloud();
  };

  const pointerPoint = (event) => {
    const bounds = container.current.getBoundingClientRect();
    return graphRef.current?.screen2GraphCoords?.(event.clientX - bounds.left, event.clientY - bounds.top);
  };
  const pointerDown = (event) => {
    if (event.button !== 0 || !layoutReady) return;
    if (sky) { endMotion(); focusFrame(); }
    setKeyFocus('');
    // Snapshot the actual press, not the library's previous animation-frame hover.
    if (pointerPress.current) { pointerPress.current = null; return; }
    const target = graphHitTarget(pointerPoint(event), graphData.nodes, graphData.links, labelPlacements.current, graphRef.current.zoom());
    pointerPress.current = { id: event.pointerId, x: event.clientX, y: event.clientY, maxDistance: 0, target,
      center: graphRef.current.centerAt(),
      position: target?.type === 'node' ? { x: target.node.x, y: target.node.y, fx: target.node.fx, fy: target.node.fy } : null };
  };
  const approachStar = (event) => {
    if (!sky || !layoutReady) return;
    const hit = graphHitTarget(pointerPoint(event), graphData.nodes, graphData.links, labelPlacements.current, graphRef.current.zoom());
    if (hit?.type === 'node' && hit.node.kind !== 'source') focusOn(hit.node);
  };
  const pointerMove = (event) => {
    const press = pointerPress.current;
    if (press?.id === event.pointerId) press.maxDistance = Math.max(press.maxDistance,
      Math.hypot(event.clientX - press.x, event.clientY - press.y));
  };
  const pointerUp = (event) => {
    pointerMove(event);
    const press = pointerPress.current;
    pointerPress.current = null;
    if (press?.id !== event.pointerId || !isGraphClick(press)) return;
    // d3 may already have nudged a node/camera below its drag threshold.
    // Undo only that micro-movement; real drags keep their final position.
    if (press.position) Object.assign(press.target.node, press.position);
    const center = graphRef.current.centerAt();
    if (press.center && center && (center.x !== press.center.x || center.y !== press.center.y)) {
      graphRef.current.centerAt(press.center.x, press.center.y, 0);
    }
    if (press.target?.type === 'node') selectNode(press.target.node);
    else if (press.target?.link.assertionId) selectSemanticEdge(press.target.link);
    else clearSelection();
  };

  useEffect(() => {
    if (!selectedAssertionId || provenanceRequest.assertionId !== selectedAssertionId) return undefined;
    const controller = new AbortController();
    let active = true;
    setProvenance({ status: 'loading', assertion_id: selectedAssertionId });
    Promise.resolve().then(() => {
      if (typeof client?.getSemanticEdgeProvenance !== 'function') throw new Error('Provenance is unavailable');
      return client.getSemanticEdgeProvenance(selectedAssertionId, { signal: controller.signal });
    }).then((result) => {
      if (!active) return;
      if (result?.status === 'ready' && result.assertion_id === selectedAssertionId) {
        setProvenance(result);
      } else if (result?.status === 'stopped') {
        setProvenance({ status: 'stopped', assertion_id: selectedAssertionId });
      } else {
        setProvenance({ status: 'failed', assertion_id: selectedAssertionId });
      }
    }).catch((error) => {
      if (active && error?.name !== 'AbortError') {
        setProvenance({ status: error?.kind === 'missing' ? 'missing' : 'failed', assertion_id: selectedAssertionId });
      }
    });
    return () => {
      active = false;
      controller.abort();
    };
  }, [client, selectedAssertionId, provenanceRequest.assertionId, provenanceRequest.attempt]);

  const prepareFrame = (context, globalScale) => {
    const scale = Math.max(globalScale, 0.1);
    context.save();
    if (sky && cloud && atmosphere) {
      context.globalAlpha = selected ? 0.52 : 1;
      context.drawImage(cloud.field, -cloud.span / 2, -cloud.tall / 2, cloud.span, cloud.tall);
      context.globalAlpha = 1;
    }
    context.font = `500 ${12 / scale}px system-ui, sans-serif`;
    const corner = graphRef.current?.screen2GraphCoords?.(12, 12);
    const opposite = graphRef.current?.screen2GraphCoords?.((dimensions.width || 800) - 12, (dimensions.height || 500) - 12);
    const viewport = corner && opposite ? { left: corner.x, top: corner.y, right: opposite.x, bottom: opposite.y } : undefined;
    labelPlacements.current = graphLabelPlacements(
      graphData.nodes, scale, selectedNodeIds, keyFocus || hoveredId,
      (label) => context.measureText(label).width, viewport, labelPlacements.current, sky,
    );
    context.restore();
  };

  const renderNode = (node, context, globalScale) => {
    if (!Number.isFinite(node.x) || !Number.isFinite(node.y)) return;
    const radius = starRadius(node);
    const selectedOrRelated = selectedNodeIds.has(node.id);
    const isSelected = selected?.type === 'node' && selected.id === node.id;
    const scale = Math.max(globalScale, 0.1);
    context.save();
    const pointed = keyFocus === node.id || hoveredId === node.id;
    if (sky) {
      context.globalAlpha = selected && !selectedOrRelated && !pointed ? .33 : 1;
      paintStar(context, node, scale, isSelected || pointed);
    } else {
      context.globalAlpha = selected && !selectedOrRelated ? 0.2 : 0.85;
      drawStarlight(context, node.x, node.y, radius, COLORS[node.kind] ?? '#c4d4ed');
      context.globalAlpha = selected && !selectedOrRelated ? 0.35 : 0.98;
      context.fillStyle = COLORS[node.kind] ?? '#eef2fa';
      context.beginPath();
      context.arc(node.x, node.y, Math.max(1.2, radius * 0.22), 0, Math.PI * 2);
      context.fill();
    }
    if (isSelected || keyFocus === node.id) {
      context.strokeStyle = '#f7fbff';
      context.lineWidth = 1.5 / scale;
      context.beginPath();
      context.arc(node.x, node.y, sky ? Math.min(radius * 0.83 + 2 / scale, 22 / scale) : radius + 2.5 / scale, 0, Math.PI * 2);
      context.stroke();
    }
    const placement = labelPlacements.current.get(node.id);
    if (placement) {
      context.globalAlpha = sky && selected && !selectedOrRelated && !pointed ? .42 : 1;
      context.font = `500 ${12 / scale}px system-ui, sans-serif`;
      context.textBaseline = 'middle';
      context.fillStyle = '#f4f7ff';
      context.shadowColor = '#02050a';
      context.shadowBlur = 4;
      const label = shortLabel(node.label);
      if (sky) {
        context.lineJoin = 'round';
        context.lineWidth = 2.6 / scale;
        context.strokeStyle = 'rgba(4,9,19,.76)';
        context.strokeText(label, placement.x, placement.y);
        if (node.kind === 'idea') context.fillStyle = '#fff6df';
        if (node.category === 'criterion') context.fillStyle = '#ffe2ae';
      }
      context.fillText(label, placement.x, placement.y);
    }
    context.restore();
  };

  const isHighlightedLink = (link) => {
    if (!selected) return false;
    if (selected.type === 'semantic-edge') return link.assertionId === selected.assertionId;
    return endpointId(link.source) === selected.id || endpointId(link.target) === selected.id;
  };
  const paintPointerArea = (node, color, context) => {
    if (!Number.isFinite(node.x) || !Number.isFinite(node.y)) return;
    context.fillStyle = color;
    context.beginPath();
    context.arc(node.x, node.y, starRadius(node) + 4, 0, Math.PI * 2);
    context.fill();
    const box = labelPlacements.current.get(node.id);
    if (box) context.fillRect(box.left, box.top, box.right - box.left, box.bottom - box.top);
  };
  const closeButton = sky && <button className="sky-close" type="button" aria-label="選択を解除" onClick={dismiss}>
    <svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" aria-hidden="true">
      <path d="M3 3l10 10M13 3L3 13" />
    </svg>
  </button>;
  const skyStatus = !atmosphere ? 'off' : cloud ? 'ready' : 'plain';
  return <div className="local-graph__frame" data-atmosphere={sky ? skyStatus : undefined}
    onKeyDown={sky ? keys : undefined} role={sky ? 'group' : undefined} tabIndex={sky ? 0 : undefined}
    aria-label={sky ? '星空。矢印で移動、Enterで選択、Escで解除、プラスとマイナスで拡大縮小、0で全体、Fで接近、Nで星雲を切り替え' : undefined}>
    {sky && layoutReady && <span role="status" className="sr-only">{labelsById.get(keyFocus)}</span>}
    {!layoutReady && !renderError && <p className="local-graph__notice" role="status">グラフを読み込んでいます。</p>}
    {renderError && <p className="local-graph__notice" role="alert">グラフを表示できませんでした。画面を再読み込みしてください。</p>}
    <div ref={container} className="local-graph__canvas" role="img" aria-busy={!layoutReady && !renderError} aria-hidden={!layoutReady} aria-label={`平面の知識グラフ。${nodes.length}個の点と${edges.length}本のつながり。ドラッグで移動し、スクロールで拡大縮小できます。`}
      onDoubleClickCapture={approachStar} onWheelCapture={sky ? endMotion : undefined} onPointerDownCapture={pointerDown} onPointerMoveCapture={pointerMove} onPointerUpCapture={pointerUp}
      onPointerCancelCapture={() => { pointerPress.current = null; }} onPointerLeave={() => { pointerPress.current = null; }}>
      {Graph2D && <div style={{ visibility: layoutReady ? 'visible' : 'hidden' }}><Graph2D
        ref={attachGraph}
        graphData={graphReady ? graphData : EMPTY_GRAPH}
        width={dimensions.width || 800}
        height={dimensions.height || 500}
        backgroundColor="rgba(0,0,0,0)"
        nodeId="id"
        nodeLabel={(node) => {
          if (sky && labelPlacements.current.has(node.id)) return '';
          return tooltip(node.label);
        }}
        nodeColor={(node) => COLORS[node.kind] ?? '#c4d4ed'}
        nodeVal={(node) => starRadius(node) ** 2}
        nodeRelSize={1}
        nodeCanvasObjectMode={() => 'replace'}
        nodeCanvasObject={renderNode}
        nodePointerAreaPaint={paintPointerArea}
        onRenderFramePre={prepareFrame}
        linkLabel={(link) => tooltip(link.label)}
        linkColor={(link) => {
          if (isHighlightedLink(link)) return sky ? '#ffe7ba' : 'rgba(222, 236, 255, 0.94)';
          if (sky) return selected ? 'rgba(170,205,237,.07)' : 'rgba(176,212,247,.43)';
          return selected ? 'rgba(155, 179, 220, 0.025)' : 'rgba(155, 179, 220, 0.22)';
        }}
        linkWidth={(link) => isHighlightedLink(link) ? 2.2 : selected ? 0.45 : sky ? 0.85 : 0.7}
        onNodeDragEnd={sky ? refreshCloud : undefined}
        enableNodeDrag
        enableZoomInteraction
        enablePanInteraction
        enablePointerInteraction
        autoPauseRedraw
        d3VelocityDecay={0.42}
        warmupTicks={120}
        cooldownTicks={0}
        onEngineStop={prepareLayout}
        onNodeClick={() => {}}
        onNodeHover={(node) => setHoveredId(node?.id ?? '')}
        onLinkClick={() => {}}
        onBackgroundClick={() => {}}
      /></div>}
    </div>
    {selected?.type === 'node' && <aside className="local-graph__selected" aria-label="選択した記録">
      {closeButton}
      <span>{sky && nodes.find(n => n.id === selected.id)?.category === 'criterion' ? '判断基準' : nodeKindLabel(selected.kind)}</span>
      <strong>{selected.label}</strong>
      {sky && <button className="sky-flight" type="button" onClick={() => focusOn(graphData.nodes.find(n => n.id === selected.id))}>
        近づく <kbd>F</kbd>
      </button>}
      {selectedNodeRelations.length > 0 && <section className="local-graph__selected-relations" aria-label="関連する意味関係">
        <strong>{sky ? 'つながり' : '関連する意味関係'}</strong>
        {selectedNodeRelations.map((edge) => <button key={edge.assertionId} type="button"
          onClick={() => selectSemanticEdge(edge)}>{sky && endpointId(edge.source) === selected.id
            ? edge.label + '　' + labelsById.get(endpointId(edge.target))
            : relationshipText(edge, labelsById)}</button>)}
      </section>}
    </aside>}
    {selected?.type === 'semantic-edge' && <aside className="local-graph__selected" aria-label="意味関係と根拠">
      {closeButton}
      <span>{relationStatusLabel(selected.status)}{typeof selected.confidence === 'number' ? ` · 確信度 ${Math.round(selected.confidence * 100)}%` : ''}</span>
      <strong>{relationshipText(selected, labelsById)}</strong>
      {selected.evidenceIds.length > 0 && <small>根拠 {selected.evidenceIds.length}件</small>}
      {!sky && typeof selected.basedOnBriefId === 'string' && Number.isInteger(selected.basedOnBriefSectionIndex)
        && selected.basedOnBriefSectionIndex >= 0 && selected.basedOnBriefSectionIndex <= 7
        && <small>概要の第{selected.basedOnBriefSectionIndex + 1}観点</small>}
      {(!sky || (provenance && !['ready', 'loading'].includes(provenance.status))) && <button type="button" disabled={provenance?.assertion_id === selected.assertionId && provenance.status === 'loading'}
        onClick={() => setProvenanceRequest((previous) => ({ assertionId: selected.assertionId, attempt: previous.attempt + 1 }))}>
        {provenance?.assertion_id === selected.assertionId && provenance.status === 'loading' ? '根拠を確認中…' : '根拠を確認'}
      </button>}
      {provenance?.assertion_id === selected.assertionId && provenance.status === 'loading'
        && <small role="status">根拠を確認中です。</small>}
      {provenance?.assertion_id === selected.assertionId && provenance.status === 'stopped'
        && <small role="status">Nebulaは停止中のため根拠を確認できません。</small>}
      {provenance?.assertion_id === selected.assertionId && provenance.status === 'missing'
        && <small role="status">現在表示できる根拠はありません。</small>}
      {provenance?.assertion_id === selected.assertionId && provenance.status === 'failed'
        && <small role="alert">根拠を読み込めませんでした。もう一度お試しください。</small>}
      {provenance?.assertion_id === selected.assertionId && provenance.status === 'ready' && <section aria-label="確認済みの根拠">
        {provenance.section ? <>
          <small>{sky ? `${provenance.section.title} · 第${provenance.section.revision}版`
            : `概要 第${provenance.section.revision}版 · 第${provenance.section.section_index + 1}観点: ${provenance.section.title}`}</small>
          <p>{provenance.section.content}</p>
        </> : <small>この関係は概要の章に結び付いていません。</small>}
        {provenance.evidence.length > 0 ? provenance.evidence.map((evidence) => <small key={evidence.id}>
          {evidencePolarityLabel(evidence.polarity)} · 確信度 {Math.round(evidence.confidence * 100)}% · {evidenceStatusLabel(evidence.status)}
        </small>) : sky && provenance.section ? null : <small>共有可能な根拠の詳細はありません。</small>}
      </section>}
    </aside>}
  </div>;
}
