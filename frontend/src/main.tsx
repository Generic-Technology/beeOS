import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { Box as BoxIcon, Boxes, ChevronDown, Database, Maximize, Minimize, X } from 'lucide-react'
import { normalizeOrderUrl, taskForOrder, project, useResource, useSelection } from './data'
import { boxName, type Dashboard, type OrderReport, type Task, type TaskItem } from './types'
import { Access, AssetPicker, Empty, Tasks } from './Panels'
import Evaluation from './Evaluation'
import Topology from './Topology'
import Composer from './Composer'
import Artifact from './Artifact'
import { api } from './api'
import AuthGate from './AuthGate'
import AppHeader from './AppHeader'
import './style.css'

type ComposeState = {
  initialBox?: string
}
type OrderSelection = Pick<OrderReport,'task_id'|'order_id'|'box_id'>

function Workspace({ data, refresh, refreshing, reload }: {data: Dashboard; refresh:number; refreshing?:boolean; reload:()=>void}) {
  const [route,navigate] = useSelection()
  const {task, tasks, box: defaultBox, boxes, item, orderId, candidates, unresolved} = project(data, route)
  const canSubmit = data.allowed_actions?.includes('submit_task')
  const [collapsed, setCollapsed] = useState(false)
  const [expanded, setExpanded] = useState(false)
  const [drawer, setDrawer] = useState<'boxes'|'assets'>()
  const [compose,setCompose] = useState<ComposeState>()
  const [artifact, setArtifact] = useState<string>()
  const [section,setSection] = useState(1)
  const [accessHeight, setAccessHeight] = useState<number>()
  const reportOrderId = (!task || route.item || route.order) ? orderId : undefined
  const selected = useResource<OrderReport>(reportOrderId && api.order(reportOrderId, 'report'), refresh, true)
  const box = route.order && !route.box ? boxes.find(b => b.box_id === selected.data?.box_id) : defaultBox
  const order = selected.data && selected.data.order_id === orderId &&
    selected.data.box_id === box?.box_id && (!task || selected.data.task_id === task.task_id) ? selected.data : undefined
  const items = data.recent.filter(r=>boxes.some(b=>b.box_id===r.box_id) && (!task || r.task_id === task.task_id))
  const records = [...new Map([...items, ...(order ? [order] : [])].map(r=>[r.order_id,r])).values()]
    .sort((a,b)=>b.created_at.localeCompare(a.created_at))
  const taskRoute = { task_id: task?.task_id, item: route.item }
  const openAsset = () => { if (orderId) setArtifact(orderId) }
  const viewAsset = artifact && artifact === orderId && order?.artifact
  const mappedBoxes = boxes.map(b => {
    if (!order || b.box_id !== order.box_id) return b
    return {...b, order: { order_id:order.order_id, at:order.created_at,
      status:order.status, acceptance_status:order.acceptance_status, order_count:b.order?.order_count ?? b.total }}
  })

  function selectBox(id:string) {
    setDrawer(undefined)
    navigate({...taskRoute,box:id})
  }
  function selectOrder(row:OrderSelection) {
    const t = taskForOrder(tasks, row)
    const itemId = t?.boxes.find(box => box.box_id === row.box_id && box.task_item_id)?.task_item_id
      ?? t?.items.find(item => item.beebox_id === row.box_id)?.task_item_id
    navigate({task_id:t?.task_id,item:itemId,box:row.box_id,order:row.order_id})
  }
  function choose(t?:Task) {
    navigate({task_id:t?.task_id})
    setSection(1)
  }
  function chooseItem(next?:TaskItem) {
    navigate(next ? {task_id:task?.task_id, item:next.task_item_id} : {task_id:task?.task_id})
    setDrawer(undefined)
    setSection(1)
  }
  function submitted(r:OrderSelection) {
    setCompose(undefined)
    setExpanded(false)
    navigate({task_id:r.task_id, box:r.box_id, order:r.order_id})
    setSection(2)
    reload()
  }

  useEffect(()=>{
    const escape = (e:KeyboardEvent) => {
      if(e.key !== 'Escape' || document.querySelector('dialog[open]')) return
      if (drawer) setDrawer(undefined)
      else setExpanded(false)
    }
    window.addEventListener('keydown',escape)
    return ()=>window.removeEventListener('keydown',escape)
  },[drawer])
  useEffect(()=>{
    if (artifact && artifact !== orderId) setArtifact(undefined)
  },[artifact,orderId])

  if (unresolved) {
    if (refreshing) return <Empty text="正在查找任务"/>
    return <main className="panel task-choice">
      <h2>{candidates.length ? '该业务编号对应多个任务，请选择任务' : '未找到对应任务'}</h2>
      {candidates.map(t=><button className="secondary" key={t.task_id} onClick={()=>choose(t)}>
        {t.label || t.ref}<small>{t.task_id}</small>
      </button>)}
      <button className="action" onClick={()=>choose()}>返回任务总览</button>
    </main>
  }

  return <>
    <nav className="mobile-nav" aria-label="控制台区域">
      {['任务管理','任务履约','履约评测'].map((label,i)=><button key={label} aria-pressed={section===i}
        onClick={()=>setSection(i)}>{label}</button>)}
    </nav>
    <main className={'workspace section-' + section}>
      <Tasks tasks={tasks} active={task} boxes={data.box_stats} activeItemId={route.item}
        choose={choose} chooseItem={chooseItem} compose={canSubmit ? ()=>setCompose({}) : undefined}/>
      <div className="middle" style={{gridTemplateRows:'minmax(0,1fr) ' + (collapsed?'46px':accessHeight?accessHeight+'px':'clamp(156px, 25%, 255px)')}}>
        <section className={'panel fulfillment' + (expanded?' maximized':'')} aria-label="任务履约">
          <div className="panel-head">
            <h2><Boxes/>任务履约</h2>
            <button className="tool" title={expanded?'退出全屏':'放大履约区'} onClick={()=>setExpanded(!expanded)}>
              {expanded ? <Minimize/>:<Maximize/>}
            </button>
          </div>
          <div className="canvas">
            <div className="choice-bar">
              {task && <label className="scope-picker">
                <span>履约对象</span>
                <select aria-label="履约对象" value={route.item || ''} onChange={e=>chooseItem(task.items.find(item=>item.task_item_id===e.target.value))}>
                  <option value="">任务整体</option>
                  {task.items.map(item=><option key={item.task_item_id} value={item.task_item_id}>{item.item_name || item.item_key}</option>)}
                </select>
              </label>}
              <button className="secondary" aria-expanded={drawer==='boxes'} onClick={()=>setDrawer(drawer==='boxes'?undefined:'boxes')}>
                <BoxIcon/>BeeBox <b>{boxes.length}</b><ChevronDown/>
              </button>
              <button className="secondary" aria-expanded={drawer==='assets'} onClick={()=>setDrawer(drawer==='assets'?undefined:'assets')}>
                <Database/>资产<ChevronDown/>
              </button>
            </div>
            <Topology boxes={mappedBoxes} selected={box?.box_id} onSelect={selectBox}/>
            {drawer && <>
              <div className="scrim" onClick={()=>setDrawer(undefined)}/>
              <div className={'drawer ' + drawer}>
                <div><strong>{drawer==='boxes'?'BeeBox':'最近履约资产'}</strong>
                  <button className="tool" title="关闭" onClick={()=>setDrawer(undefined)}><X/></button></div>
                {drawer === 'boxes' ? boxes.map(b=><button key={b.box_id} aria-pressed={b===box}
                  onClick={()=>selectBox(b.box_id)}>
                  <BoxIcon/><span>{boxName(b)}<small>{b.meta.role}</small></span>
                </button>) : <AssetPicker key={task?.task_id + '-' + (item?.task_item_id || 'task')} boxes={boxes} selected={box}
                  select={(boxId,id)=>{
                    setDrawer(undefined)
                    navigate({...taskRoute,box:boxId,order:id})
                    setArtifact(id)
                  }}/>}
              </div>
            </>}
          </div>
        </section>
        {!collapsed && <div className="splitter" role="separator" aria-label="调整接入区高度" tabIndex={0}
          onKeyDown={e=>{
            if (!['ArrowUp','ArrowDown'].includes(e.key)) return
            e.preventDefault()
            const el=e.currentTarget
            setAccessHeight(Math.max(118,Math.min(el.parentElement!.clientHeight-400,
              el.nextElementSibling!.clientHeight + (e.key==='ArrowUp'?15:-15))))
          }}
          onPointerDown={e=>e.currentTarget.setPointerCapture(e.pointerId)}
          onPointerMove={e=>{
            if (!e.currentTarget.hasPointerCapture(e.pointerId)) return
            const rect=e.currentTarget.parentElement!.getBoundingClientRect()
            setAccessHeight(Math.max(118,Math.min(rect.height-400,rect.bottom-e.clientY-6)))
          }}/>}
        <Access records={records} boxes={data.box_stats} orderId={orderId} collapsed={collapsed} toggle={()=>setCollapsed(!collapsed)}
          select={r=>{selectOrder(r);setSection(2)}}/>
      </div>
      <Evaluation task={task} item={item} box={box} order={!task || route.item || route.order ? order : undefined}
        error={selected.error || (route.order && selected.data && !order ? '履约记录与所选任务不匹配' : route.item && selected.data && !order ? '履约记录与所选履约对象不匹配' : undefined)}
        loading={!!reportOrderId && !selected.data} refresh={reload} openAsset={openAsset}
        submit={canSubmit ? ()=>setCompose({initialBox:box?.box_id}) : undefined}/>
    </main>
    {artifact && !viewAsset && <div role="status" className="toast">
      {selected.error || (selected.data ? '本次履约未记录资产' : '正在加载资产')}
      <button className="tool" title="关闭" onClick={()=>setArtifact(undefined)}><X/></button>
    </div>}
    {viewAsset && order && box && <Artifact order={order} box={box}
      onClose={()=>setArtifact(undefined)}/>}
    {canSubmit && compose && <Composer execute={data.allowed_actions.includes('execute_order')} boxes={boxes} {...compose}
      onClose={()=>setCompose(undefined)} onSubmitted={submitted}/>}
  </>
}

function App() {
  const [refresh,setRefresh] = useState(0)
  const {data,error,at,refreshing} = useResource<Dashboard>(api.dashboard,refresh,true)
  const reload = () => setRefresh(n=>n+1)
  return <>
    <AppHeader error={error} at={at} refresh={refresh} reload={reload}/>
    {data ? <Workspace data={data} refresh={refresh} refreshing={refreshing} reload={reload}/> : <Empty text={error || '正在载入履约控制台'} error={!!error}/>}
  </>
}

normalizeOrderUrl()
createRoot(document.getElementById('root')!).render(<AuthGate><App/></AuthGate>)
