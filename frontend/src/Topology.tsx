import { useLayoutEffect, useMemo, useRef, useState } from 'react'
import {
  DirectionalLight, Group, HemisphereLight, Mesh, MeshPhongMaterial,
  OrthographicCamera, Scene, WebGLRenderer,
} from 'three'
import { Boxes } from 'lucide-react'
import { RoundedBoxGeometry } from 'three/examples/jsm/geometries/RoundedBoxGeometry.js'
import { boxName, stateText, type Box, type Task } from './types'
import { flowVerdict, verdicts } from './acceptance'
import './topology.css'

type Props = {
  boxes: Box[]
  task?: Task
  selected?: string
  onSelect: (boxId: string) => void
}

type Point = { x: number; y: number }
type Node = Point & { id: string; size: number; width: number }

function arrange(ids: string[], width: number, height: number) {
  const columns = Math.max(1, Math.min(ids.length, Math.floor(width / 140)))
  const rows = Math.ceil(ids.length / columns)
  const stageHeight = Math.max(rows * 142 + 10, height)
  const size = Math.round(Math.min(100, 81, stageHeight / 5.1))
  const caption = width < 480 ? 35 : 40
  const nodes: Node[] = []
  const put = (id: string, x: number, y: number) => {
    nodes.push({
      id, x, y: y - caption / 2, size,
      width: Math.min(width / columns - 8, 142),
    })
  }

  if (ids.length === 1) {
    put(ids[0], width / 2, stageHeight / 2)
  } else {
    ids.forEach((id, index) => {
      const row = Math.floor(index / columns)
      const count = Math.min(columns, ids.length - row * columns)
      put(id, width / 2 + (index % columns - (count - 1) / 2) * width / columns,
        stageHeight / 2 + (row - (rows - 1) / 2) * Math.min(stageHeight / rows, 208))
    })
  }
  return { nodes, stageHeight }
}

// The orthographic camera and the HTML hit targets share the same pixel coordinates.
function buildModel(alternate: boolean) {
  const model = new Group()
  const paint = alternate ? 0x12b69f : 0x0caea9
  const light = alternate ? 0x80ead2 : 0x80e4e2
  const layer = (w: number, h: number, y: number, color: number, opacity = 1) => {
    const geometry = new RoundedBoxGeometry(w, h, w, 3, Math.min(h / 2, 0.065))
    const material = new MeshPhongMaterial({
      color, specular: 0xffffff, shininess: 50, transparent: opacity < 1, opacity,
    })
    const mesh = new Mesh(geometry, material)
    mesh.position.y = y
    model.add(mesh)
  }
  layer(1.23, 0.09, -0.6, 0x94cfc9)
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
      <i key={node.id} aria-hidden="true" className="topo-fallback"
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
  const models = [buildModel(false), buildModel(true)]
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
      nodes.forEach(({ x, y, id, size }, i) => {
        const model = models[i % 2].clone()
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

export default function Topology({ boxes, task, selected, onSelect }: Props) {
  const frame = useRef<HTMLDivElement>(null)
  const [size, setSize] = useState({ width: 0, height: 0 })
  const [hover, setHover] = useState<string>()
  const ids = JSON.stringify(boxes.map(box => box.box_id))
  // Polling refreshes statuses frequently; rebuild geometry only when the box set changes.
  const { width, height } = size
  const graph = useMemo(() => arrange(JSON.parse(ids), width, height), [ids, width, height])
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
    setHover(undefined)
    frame.current!.scrollTop = 0
  }, [ids])
  return <div className="topo">
    <div ref={frame} className="topo-viewport">
      {boxes.length === 0 ? <div className="topo-empty">
        <Boxes size={34} strokeWidth={1.5}/>
        <strong>暂无需求交付流程</strong>
        <small>接入业务盒子后，交付流程将在这里显示。</small>
      </div> :
        width > 0 && height > 0 &&
        <div className="topo-stage" style={{ height: graph.stageHeight }}>
          <Models nodes={graph.nodes} width={width} height={graph.stageHeight} focus={hover ?? selected} />
          {graph.nodes.map(node => {
            const box = byId.get(node.id)!
            const label = boxName(box)
            const status = box.order?.status ?? box.last_order_status
            const acceptance = box.order ? box.order.acceptance_status : box.last_order_acceptance_status
            const verdict = task && flowVerdict(task, box.box_id)
            const color = verdict ? {accepted:'#17a87d',rejected:'#dc5854',failed:'#dc5854',pending:'#df8d1c',cancelled:'#9facb8'}[verdict]
              : status === 'waiting_external' ? '#df8d1c'
              : acceptance === 'rejected' || status === 'failed' ? '#dc5854'
              : acceptance === 'accepted' ? '#17a87d' : '#9facb8'
            return <button type="button" key={node.id} className="topo-box"
              data-box={node.id} aria-pressed={node.id === selected}
              title={box.meta.display_name}
              style={{ left: node.x, top: node.y - node.size / 2, paddingTop: node.size,
                width: node.width }}
              onMouseEnter={() => setHover(node.id)} onMouseLeave={() => setHover(undefined)}
              onFocus={() => setHover(node.id)} onBlur={() => setHover(undefined)}
              onClick={() => onSelect(node.id)}>
              <strong>{label}</strong>
              <small><i style={{ backgroundColor: color }} />{verdict ? verdicts[verdict][0] : stateText(status, acceptance)}</small>
            </button>
          })}
        </div>}
    </div>
  </div>
}
