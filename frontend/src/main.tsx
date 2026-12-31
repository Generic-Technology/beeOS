import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { Box as BoxIcon, Boxes, ChevronDown, Database, Maximize, Minimize, X } from 'lucide-react'
import { filterTasks, normalizeOrderUrl, taskForOrder, project, useResource, useSelection } from './data'
import { boxName, type Dashboard, type OrderReport, type Task, type TaskItem } from './types'
import { Access, AssetPicker, Empty, Tasks } from './Panels'
import Evaluation from './Evaluation'
import Topology from './Topology'
import Composer from './Composer'
import Artifact from './Artifact'
import { api } from './api'
import AuthGate from './AuthGate'
import AppHeader from './AppHeader'
import { workbenchLabel } from './Brand'
import './style.css'

type ComposeState = {
  initialBox?: string
}
type OrderSelection = Pick<OrderReport,'task_id'|'task_item_id'|'order_id'|'box_id'>

function Workspace({ data, refresh, refreshing, reload }: {data: Dashboard; refresh:number; refreshing?:boolean; reload:()=>void}) {
  const [route,navigate] = useSelection()
  const {task, tasks, box: defaultBox, boxes, item, orderId, candidates, unresolved} = project(data, route)
  const [search,setSearch] = useState('')
  const [filter,setFilter] = useState('')
  const visibleTasks = filterTasks(tasks,search,filter)
  const [tab,setTab] = useState(0)
  const canSubmit = data.allowed_actions?.includes('submit_task')
  const [collapsed, setCollapsed] = useState(false)
  const [expanded, setExpanded] = useState(false)
  const [drawer, setDrawer] = useState<'boxes'|'assets'>()
  const [compose,setCompose] = useState<ComposeState>()
  const [artifact, setArtifact] = useState<string>()
  const [section,setSection] = useState(1)
  const [accessHeight, setAccessHeight] = useState<number>()
  const selected = useResource<OrderReport>(orderId && api.order(orderId, 'report'), refresh, true)
  const box = route.order && !route.box ? boxes.find(b => b.box_id === selected.data?.box_id) : defaultBox
  const initialBox = route.box || item || route.order ? box?.box_id : undefined
  const order = selected.data && selected.data.order_id === orderId &&
    selected.data.box_id === box?.box_id && (!task || selected.data.task_id === task.task_id) &&
    (!route.item || (item && (selected.data.task_item_id
      ? selected.data.task_item_id === item.task_item_id
      : item.beebox_id === selected.data.box_id && task?.items.filter(i=>i.beebox_id === item.beebox_id).length === 1)))
    ? selected.data : undefined
  const visibleIds = new Set(visibleTasks.map(t=>t.task_id))
  const filtered = !!(search.trim() || filter)
  const items = data.recent.filter(r=>boxes.some(b=>b.box_id===r.box_id) &&
    (task ? r.task_id === task.task_id : !filtered || visibleIds.has(r.task_id || '')) &&
    (!item || r.task_item_id === item.task_item_id))
  const records = [...new Map([...items, ...(order ? [order] : [])].map(r=>[r.order_id,r])).values()]
    .sort((a,b)=>b.created_at.localeCompare(a.created_at))
  const taskRoute = { task_id: task?.task_id, item: route.item }
  const viewAsset = artifact && artifact === orderId && order?.artifact
  const mappedBoxes = boxes.map(b => {
    if (!order || b.box_id !== order.box_id) return b
    return {...b, order: { order_id:order.order_id, at:order.created_at,
      status:order.status, acceptance_status:order.acceptance_status, order_count:b.order?.order_count ?? b.total }}
  })

  function changeFilter(query:string, state:string) {
    setSearch(query)
    setFilter(state)
    if (!task && route.order) {
      navigate({})
      setTab(0)
    }
  }
  // A poll can also move the selected requirement outside an active filter.
  const selectionHidden = !!task && !visibleIds.has(task.task_id)
  useEffect(()=>{
    if (selectionHidden) {
      navigate({}, true)
      setTab(0)
    }
  },[selectionHidden,navigate])
  function selectBox(id:string) {
    setDrawer(undefined)
    setTab(0)
    navigate({...taskRoute,box:id})
  }
  function selectOrder(row:OrderSelection, nextTab = 0) {
    setTab(nextTab)
    const t = taskForOrder(tasks, row)
    const candidates = t?.items.filter(i => i.beebox_id === row.box_id) ?? []
    const itemId = row.task_item_id ? candidates.find(i=>i.task_item_id === row.task_item_id)?.task_item_id
      : candidates.length === 1 ? candidates[0].task_item_id : undefined
    navigate({task_id:t?.task_id,item:itemId,box:row.box_id,order:row.order_id})
  }
  function choose(t?:Task) {
    setTab(0)
    navigate({task_id:t?.task_id})
    setSection(1)
  }
  function chooseItem(next?:TaskItem) {
    setTab(0)
    navigate(next ? {task_id:task?.task_id, item:next.task_item_id} : {task_id:task?.task_id})
    setDrawer(undefined)
    setSection(1)
  }
  function submitted(r:OrderSelection) {
    setTab(0)
    setSearch('')
    setFilter('')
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
    if (refreshing) return <Empty text="正在查找需求"/>
    return <main className="panel task-choice">
      <h2>{candidates.length ? '该业务编号对应多个需求，请选择需求' : '未找到对应需求'}</h2>
      {candidates.map(t=><button className="secondary" key={t.task_id} onClick={()=>choose(t)}>
        {t.label || t.ref}<small>{t.task_id}</small>
      </button>)}
      <button className="action" onClick={()=>choose()}>返回需求总览</button>
    </main>
  }

  return <>
    <nav className="mobile-nav" aria-label="工作台区域">
      {['业务需求管理','业务需求交付','业务需求验收'].map((label,i)=><button key={label} aria-pressed={section===i}
        onClick={()=>setSection(i)}>{label}</button>)}
    </nav>
    <main className={'workspace section-' + section}>
      <Tasks tasks={visibleTasks} hasTasks={!!tasks.length} search={search} filter={filter} onFilter={changeFilter}
        active={task} boxes={data.box_stats} activeItemId={route.item}
        choose={choose} chooseItem={chooseItem} compose={canSubmit ? ()=>setCompose({initialBox}) : undefined}/>
      <div className="middle" style={{gridTemplateRows:'minmax(0,1fr) ' + (collapsed?'46px':accessHeight?accessHeight+'px':'clamp(156px, 25%, 255px)')}}>
        <section className={'panel fulfillment' + (expanded?' maximized':'')} aria-label="业务需求交付">
          <div className="panel-head">
            <h2><Boxes/><span>业务需求交付</span>{task && <span className="scope-context" aria-label="当前交付范围">
              <span>· 当前范围：</span>
              <strong>{item ? '子任务 · ' + (item.item_name || item.item_key) : '需求整体'}</strong>
            </span>}</h2>
            <button className="tool" title={expanded?'退出全屏':'放大交付区'} onClick={()=>setExpanded(!expanded)}>
              {expanded ? <Minimize/>:<Maximize/>}
            </button>
          </div>
          <div className="canvas">
            <div className="choice-bar">
              <button className="secondary" disabled={!boxes.length} aria-expanded={drawer==='boxes'} onClick={()=>setDrawer(drawer==='boxes'?undefined:'boxes')}>
                <BoxIcon/>需求交付流程 <b>{boxes.length}</b><ChevronDown/>
              </button>
              <button className="secondary" aria-expanded={drawer==='assets'} onClick={()=>setDrawer(drawer==='assets'?undefined:'assets')}>
                <Database/>企业资产<ChevronDown/>
              </button>
            </div>
            <Topology boxes={mappedBoxes} task={item || route.order ? undefined : task} selected={box?.box_id} onSelect={selectBox}/>
            {drawer && <>
              <div className="scrim" onClick={()=>setDrawer(undefined)}/>
              <div className={'drawer ' + drawer}>
                <div><strong>{drawer==='boxes'?'需求交付流程':'企业资产'}</strong>
                  <button className="tool" title="关闭" onClick={()=>setDrawer(undefined)}><X/></button></div>
                {drawer === 'boxes' ? boxes.map(b=><button key={b.box_id} aria-pressed={b===box}
                  onClick={()=>selectBox(b.box_id)}>
                  <BoxIcon/><span>{boxName(b)}<small>{b.meta.role}</small></span>
                </button>) : <AssetPicker key={task?.task_id + '-' + (item?.task_item_id || 'task')} boxes={boxes} selected={box} task={task} item={item}
                  select={(boxId,id)=>{
                    setDrawer(undefined)
                    navigate({...taskRoute,box:boxId,order:id})
                    setTab(0)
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
        <Access agent={data.agent_accesses || data.agent_access} task={task} current={order} records={records} boxes={data.box_stats} orderId={orderId} collapsed={collapsed} toggle={()=>setCollapsed(!collapsed)}
          select={r=>{selectOrder(r);setSection(2)}}/>
      </div>
      <Evaluation tasks={visibleTasks} filtered={filtered} task={task} item={item} box={box} order={order}
        tab={tab} onTab={setTab} openOrder={row=>selectOrder(row,tab)}
        back={()=>{setTab(0);navigate({task_id:task?.task_id})}}
        error={selected.error || (route.item && !item ? '未找到对应子任务' : selected.data && !order
          ? route.item ? '交付记录与所选子任务不匹配' : '交付记录与所选需求不匹配' : undefined)}
        loading={!!orderId && !selected.data} refresh={reload}/>
    </main>
    {artifact && !viewAsset && <div role="status" className="toast">
      {selected.error || (selected.data ? '本次交付未记录企业资产' : '正在加载企业资产')}
      <button className="tool" title="关闭" onClick={()=>setArtifact(undefined)}><X/></button>
    </div>}
    {viewAsset && order && box && <Artifact order={order} box={box}
      onClose={()=>setArtifact(undefined)}/>}
    {canSubmit && compose && <Composer execute={data.allowed_actions.includes('execute_order')} boxes={data.box_stats} {...compose}
      onClose={()=>setCompose(undefined)} onSubmitted={submitted}/>}
  </>
}

function App() {
  const [refresh,setRefresh] = useState(0)
  const {data,error,at,refreshing} = useResource<Dashboard>(api.dashboard,refresh,true)
  const reload = () => setRefresh(n=>n+1)
  return <>
    <AppHeader error={error} at={at} refresh={refresh} reload={reload}/>
    {data ? <Workspace data={data} refresh={refresh} refreshing={refreshing} reload={reload}/> : <Empty text={error || '正在载入 ' + workbenchLabel} error={!!error}/>}
  </>
}

normalizeOrderUrl()
createRoot(document.getElementById('root')!).render(<AuthGate><App/></AuthGate>)
