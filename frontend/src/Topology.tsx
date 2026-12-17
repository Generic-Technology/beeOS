import { useId, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { Minus, Plus, Scan } from 'lucide-react'
import {
  DirectionalLight, Group, HemisphereLight, Mesh, MeshPhongMaterial,
  OrthographicCamera, Scene, WebGLRenderer,
} from 'three'
import { RoundedBoxGeometry } from 'three/examples/jsm/geometries/RoundedBoxGeometry.js'
import { boxName, stateText, type Box, type ScopeLayout } from './types'
import './topology.css'

type Props = {
  boxes: Box[]
  layout?: ScopeLayout
  view: 'topology' | 'grid'
  selected?: string
  onSelect: (boxId: string) => void
}

type Point = { x: number; y: number }
type Node = Point & { id: string; hub: boolean; size: number; width: number }
const connections = {
  handoff: { color: '#73909b', label: '交接' },
  feed: { color: '#42b6ab', label: '累积' },
  feedback: { color: '#d29042', label: '反馈' },
}
type Edge = { a: Node; b: Node; kind: keyof typeof connections }

function arrange(ids: string[], width: number, height: number, layout?: ScopeLayout) {
  const center = layout?.center
  const ring = layout?.ring.filter(id => ids.includes(id)) ?? []
  const radial = layout?.layout === 'radial' && ring.length > 0
    && ids.every(id => id === center || ring.includes(id))
  const columns = Math.min(ids.length, Math.max(1, Math.floor(width / 140)))
  const rows = Math.ceil(ids.length / columns)
  const stageHeight = radial ? height : Math.max(rows * 142 + 10, height)
  const size = Math.round(Math.min(100, radial ? width / 6.4 : 81, stageHeight / 5.1))
  const caption = width < 480 ? 35 : 40
  const nodes: Node[] = []
  const edges: Edge[] = []
  const extras = new Map<string, string[]>()
  const put = (id: string, x: number, y: number) => {
    const hub = id === center
    const nodeSize = Math.round(size * (hub ? 1.14 : 1))
    nodes.push({
      id, hub, x, y: y - caption / 2, size: nodeSize,
      width: Math.min(radial ? width / 3 - 4 : width / columns - 8, 142),
    })
  }

  if (ids.length === 1) {
    put(ids[0], width / 2, stageHeight / 2)
  } else if (!radial) {
    ids.forEach((id, index) => {
      const row = Math.floor(index / columns)
      const count = Math.min(columns, ids.length - row * columns)
      put(id, width / 2 + (index % columns - (count - 1) / 2) * width / columns,
        stageHeight / 2 + (row - (rows - 1) / 2) * Math.min(stageHeight / rows, 208))
    })
  } else {
    const hubVisible = center && ids.includes(center)
    const count = ring.length
    const cx = width / 2
    const cy = height / 2
    if (layout.shape === 'star') {
      ring.forEach((id, i) => put(id, width * ((i + 0.5) / count), height * (hubVisible ? 0.24 : 0.5)))
      if (hubVisible) put(center, cx, height * 0.76)
    } else {
      // A half-step offset gives even rings two nodes on the top and bottom rows.
      const halfStep = count % 2 === 0 ? Math.PI / count : 0
      const radius = Math.max(0, cy - (size + caption) / 2 - 14)
      const rx = Math.min(cx - Math.min(width / 6, 90), width * 0.375)
      ring.forEach((id, i) => {
        const angle = 2 * Math.PI * i / count - halfStep
        const x = count === 1 ? -rx * 0.7 : rx * Math.sin(angle)
        const y = count <= 2 ? 0 : -radius * Math.cos(angle) / Math.cos(halfStep)
        put(id, cx + x, cy + y)
      })
      if (hubVisible) put(center, count === 1 ? cx + rx * 0.7 : cx, cy)
    }
    const byId = new Map(nodes.map(node => [node.id, node]))
    const link = (from: string, to: string, kind: Edge['kind']) => {
      const a = byId.get(from)
      const b = byId.get(to)
      if (a && b) edges.push({ a, b, kind })
    }
    for (const [from, to] of layout.handoffs) {
      if (!byId.has(from) || !byId.has(to)) continue
      // Cross-ring routes would cut through the hub. Include them in the node's detail.
      if (ring.indexOf(to) === ring.indexOf(from) + 1) link(from, to, 'handoff')
      else extras.set(from, [...extras.get(from) ?? [], to])
    }
    if (hubVisible) layout.feeds_center.forEach(from => link(from, center, 'feed'))
    layout.feedback.forEach(([from, to]) => link(from, to, 'feedback'))
  }
  return { nodes, edges, extras, radial, stageHeight }
}

// The orthographic camera and the HTML hit targets share the same pixel coordinates.
function buildModel(hub: boolean, alternate: boolean) {
  const model = new Group()
  const paint = hub ? 0xf1a12d : alternate ? 0x12b69f : 0x0caea9
  const light = hub ? 0xffdf81 : alternate ? 0x80ead2 : 0x80e4e2
  const layer = (w: number, h: number, y: number, color: number, opacity = 1) => {
    const geometry = new RoundedBoxGeometry(w, h, w, 3, Math.min(h / 2, 0.065))
    const material = new MeshPhongMaterial({
      color, specular: 0xffffff, shininess: 50, transparent: opacity < 1, opacity,
    })
    const mesh = new Mesh(geometry, material)
    mesh.position.y = y
    model.add(mesh)
  }
  layer(1.23, 0.09, -0.6, hub ? 0xf3c578 : 0x94cfc9)
  layer(1.24, 0.06, -0.54, 0xf4ffff)
  layer(1.10, 0.035, -0.49, light)
  layer(0.84, 0.78, -0.04, paint)
  layer(1, 0.92, 0, paint, 0.55)
  layer(0.97, 0.045, 0.44, light, 0.86)
  return model
}

function Models({ nodes, width, height, focus }: {
  nodes: Node[]; width: number; height: number; focus?: string
}) {
  const canvas = useRef<HTMLCanvasElement>(null)
  const [fallback, setFallback] = useState(false)
  const sceneRef = useRef<ReturnType<typeof createScene> | null>(null)

  useLayoutEffect(() => {
    const element = canvas.current!
    const gl = element.getContext('webgl2', { alpha: true, antialias: true })
    if (!gl) {
      setFallback(true)
      return
    }
    const scene = createScene(element, gl)
    sceneRef.current = scene
    const lost = () => setFallback(true)
    const restored = () => {
      scene.draw()
      setFallback(false)
    }
    element.addEventListener('webglcontextlost', lost)
    element.addEventListener('webglcontextrestored', restored)
    return () => {
      element.removeEventListener('webglcontextlost', lost)
      element.removeEventListener('webglcontextrestored', restored)
      scene.dispose()
      sceneRef.current = null
    }
  }, [])
  useLayoutEffect(() => {
    sceneRef.current?.arrange(nodes, width, height)
  }, [nodes, width, height])
  useLayoutEffect(() => {
    sceneRef.current?.highlight(focus)
  }, [focus, nodes])
  return <>
    <canvas ref={canvas} hidden={fallback} aria-hidden="true" />
    {fallback && nodes.map(node =>
      <i key={node.id} aria-hidden="true" className={`topo-fallback ${node.hub ? 'hub' : ''}`}
        style={{ left: node.x, top: node.y, width: node.size * 0.75 }} />)}
  </>
}

function createScene(canvas: HTMLCanvasElement, gl: WebGL2RenderingContext) {
  const renderer = new WebGLRenderer({ canvas, context: gl, alpha: true, antialias: true })
  renderer.setPixelRatio(Math.min(2, window.devicePixelRatio))
  const camera = new OrthographicCamera(0, 1, 1, 0, 1, 1000)
  camera.position.z = 500
  const scene = new Scene()
  const key = new DirectionalLight(0xffffff, 2.8)
  key.position.set(-4, 6, 3)
  const models = [buildModel(false, false), buildModel(false, true), buildModel(true, false)]
  const instances = new Group()
  scene.add(instances, key, new HemisphereLight(0xffffff, 0xc3d7e3, 1.9))
  const draw = () => renderer.render(scene, camera)
  return {
    draw,
    arrange(nodes: Node[], width: number, height: number) {
      renderer.setSize(width, height, false)
      camera.right = width
      camera.top = height
      camera.updateProjectionMatrix()
      instances.clear()
      nodes.forEach(({ x, y, id, size, hub }, i) => {
        const model = models[hub ? 2 : i % 2].clone()
        model.name = id
        model.position.set(x, height - y + size * 0.05, 0)
        model.scale.setScalar(size / 1.75)
        model.rotation.set(0.48, -Math.PI / 4, 0)
        instances.add(model)
      })
      draw()
    },
    highlight(focus?: string) {
      instances.children.forEach(model => {
        model.rotation.y = -Math.PI / 4 + (focus === model.name ? 0.18 : 0)
      })
      draw()
    },
    dispose() {
      models.forEach(model => model.traverse(mesh => {
        if (mesh instanceof Mesh) {
          mesh.geometry.dispose()
          mesh.material.dispose()
        }
      }))
      renderer.dispose()
    },
  }
}

function endpoint(a: Node, b: Node): Point {
  const dx = b.x - a.x
  const dy = b.y - a.y
  const length = Math.hypot(dx, dy)
  const label = dy > 0 && Math.abs(dx / dy) < 1.4
  const exit = label
    ? Math.min((a.size / 2 + 44) / dy, (a.width / 2 + 2) / Math.abs(dx))
    : (a.size / 2 + 7) / length
  return { x: a.x + dx * exit, y: a.y + dy * exit }
}

const fitted = { x: 0, y: 0, zoom: 1 }

export default function Topology({ boxes, layout, view, selected, onSelect }: Props) {
  const frame = useRef<HTMLDivElement>(null)
  const marker = useId()
  const [size, setSize] = useState({ width: 0, height: 0 })
  const [hover, setHover] = useState<string>()
  const [camera, setCamera] = useState(fitted)
  const drag = useRef<Point | null>(null)
  const ids = JSON.stringify(boxes.map(box => box.box_id))
  const shape = view === 'topology' ? JSON.stringify(layout) : undefined
  // Polling refreshes statuses frequently; rebuild geometry only for a changed layout.
  const { width, height } = size
  const graph = useMemo(() => arrange(JSON.parse(ids), width, height,
    shape ? JSON.parse(shape) : undefined), [ids, shape, width, height])
  const byId = new Map(boxes.map(box => [box.box_id, box]))
  useLayoutEffect(() => {
    const observer = new ResizeObserver(([entry]) => {
      const { width, height } = entry.contentRect
      setSize({ width: Math.round(width), height: Math.round(height) })
    })
    observer.observe(frame.current!)
    return () => observer.disconnect()
  }, [])
  useLayoutEffect(() => {
    setCamera(fitted)
    setHover(undefined)
    frame.current!.scrollTop = 0
  }, [ids, shape])
  const zoom = (step: number) => {
    setCamera(current => ({ ...current, zoom: Math.min(2.5, Math.max(0.5, current.zoom + step)) }))
  }
  return <div className="topo">
    <div ref={frame} className={graph.radial ? 'topo-viewport radial' : 'topo-viewport flat'}
      onPointerDown={event => {
        if (!graph.radial || event.button !== 0 || (event.target as HTMLElement).closest('button')) return
        event.currentTarget.setPointerCapture(event.pointerId)
        drag.current = { x: event.clientX - camera.x, y: event.clientY - camera.y }
      }}
      onLostPointerCapture={() => { drag.current = null }}
      onPointerMove={event => {
        if (!drag.current) return
        setCamera({
          x: event.clientX - drag.current.x, y: event.clientY - drag.current.y, zoom: camera.zoom,
        })
      }}>
      {boxes.length === 0 ? <div className="topo-empty">暂无 BeeBox</div> :
        width > 0 && height > 0 &&
        <div className="topo-stage" style={{ height: graph.stageHeight,
          transform: `translate(${camera.x}px,${camera.y}px) scale(${camera.zoom})` }}>
          <svg width={width} height={graph.stageHeight} aria-hidden="true">
            <defs>{Object.entries(connections).map(([kind, { color }]) =>
              <marker id={marker + kind} key={kind} markerUnits="userSpaceOnUse"
                markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto">
                <path d="M0 0 L8 4 L0 8 L2 4 Z" fill={color} />
              </marker>)}</defs>
            {graph.edges.map(({ a, b, kind }) => {
              const p = endpoint(a, b)
              const q = endpoint(b, a)
              return <line key={a.id + b.id + kind} className={`topo-edge ${kind}`}
                data-from={a.id} data-to={b.id} x1={p.x} y1={p.y} x2={q.x} y2={q.y}
                stroke={connections[kind].color} markerEnd={`url(#${marker + kind})`} />
            })}
          </svg>
          <Models nodes={graph.nodes} width={width} height={graph.stageHeight} focus={hover ?? selected} />
          {graph.nodes.map(node => {
            const box = byId.get(node.id)!
            const label = boxName(box)
            const status = box.task_run?.status ?? box.last_run_state
            const acceptance = box.task_run ? box.task_run.acceptance_status : box.last_run_status
            const extras = graph.extras.get(node.id)?.map(id => boxName(byId.get(id)!))
            const color = status === 'waiting_external' ? '#df8d1c'
              : acceptance === 'rejected' || status === 'failed' ? '#dc5854'
              : acceptance === 'accepted' ? '#17a87d' : '#9facb8'
            return <button type="button" key={node.id} className="topo-box"
              data-box={node.id} aria-pressed={node.id === selected}
              title={extras ? `${label} · 也交给 ${extras.join('、')}` : box.meta.display_name}
              style={{ left: node.x, top: node.y - node.size / 2, paddingTop: node.size,
                width: node.width }}
              onMouseEnter={() => setHover(node.id)} onMouseLeave={() => setHover(undefined)}
              onFocus={() => setHover(node.id)} onBlur={() => setHover(undefined)}
              onClick={() => onSelect(node.id)}>
              <strong>{label}</strong>
              <small><i style={{ backgroundColor: color }} />{stateText(status, acceptance)}</small>
            </button>
          })}
        </div>}
    </div>
    {graph.radial && <div className="topo-tools">
      <div className="topo-legend">
        {Object.entries(connections).map(([kind, { color, label }]) =>
          graph.edges.some(edge => edge.kind === kind) &&
          <span key={kind}><i className={kind} style={{ borderColor: color }} />{label}</span>)}
      </div>
      <div className="topo-zoom">
        <button type="button" title="缩小" aria-label="缩小" disabled={camera.zoom <= .5} onClick={() => zoom(-.25)}><Minus size={15} /></button>
        <span>{Math.round(camera.zoom * 100)}%</span>
        <button type="button" title="放大" aria-label="放大" disabled={camera.zoom >= 2.5} onClick={() => zoom(.25)}><Plus size={15} /></button>
        <button type="button" title="适应画布" aria-label="适应画布" onClick={() => setCamera(fitted)}><Scan size={15} /></button>
      </div>
    </div>}
  </div>
}
