import { useEffect, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { Box as BoxIcon, Boxes, ChevronDown, Database, LayoutGrid, Maximize, Minimize, Network, RefreshCw, Wrench, X } from 'lucide-react'
import { inTask, project, scopeFor, useResource, useSelection } from './data'
import { boxName, dateTime, type Dashboard, type Run, type Task } from './types'
import { Access, AssetPicker, Empty, Tasks } from './Panels'
import Evaluation from './Evaluation'
import Topology from './Topology'
import Composer from './Composer'
import Artifact from './Artifact'
import './style.css'

type ComposeState = {
  initialBox?: string
  relay?: { task_type:string; handoff:Record<string,string> }
}
type SelectionRun = Pick<Run,'task_run_id'|'box_id'>

function Workspace({ data, refresh, reload }: {data: Dashboard; refresh:number; reload:()=>void}) {
  const [route,navigate] = useSelection()
  const {scope, task, tasks, box, boxes, runId} = project(data, route)
  const [collapsed, setCollapsed] = useState(false)
  const [expanded, setExpanded] = useState(false)
  const [drawer, setDrawer] = useState<'boxes'|'assets'>()
  const [compose,setCompose] = useState<ComposeState>()
  const [artifact, setArtifact] = useState<string>()
  const [section,setSection] = useState(1)
  const [accessHeight, setAccessHeight] = useState<number>()
  const selected = useResource<Run>(runId && '/api/runs/' + encodeURIComponent(runId), refresh, true)
  const run = selected.data?.box_id === box?.box_id && selected.data && (!task || inTask(selected.data,task)) ? selected.data : undefined
  const layout = data.scope_layouts[scope]
  const grid = route.view === 'grid' || layout?.layout !== 'radial'
  const items = data.recent.filter(r=>boxes.some(b=>b.box_id===r.box_id) && (!task || inTask(r,task)))
  const records = [...new Map([...items, ...(run ? [run] : [])].map(r=>[r.task_run_id,r])).values()]
    .sort((a,b)=>b.created_at.localeCompare(a.created_at))
  const scopeRoute = {scope,view:route.view}
  const taskRoute = {...scopeRoute,task:task?.ref,kind:task?.kind}
  const openAsset = () => { if (runId) setArtifact(runId) }
  const viewAsset = artifact && artifact === runId && run?.artifact
  const mappedBoxes = boxes.map(b => {
    if (!run || b.box_id !== run.box_id) return b
    return {...b, task_run: { task_run_id:run.task_run_id, at:run.created_at,
      status:run.status, acceptance_status:run.acceptance_status, runs:b.task_run?.runs ?? b.total }}
  })

  function selectBox(id:string) {
    setDrawer(undefined)
    navigate({...taskRoute,box:id})
  }
  function selectRun(row:SelectionRun) {
    const t = tasks.find(t => t.boxes.some(b=>b.task_run_id===row.task_run_id))
      || tasks.find(t => records.some(r=>r.task_run_id===row.task_run_id && inTask(r,t)))
    navigate({...scopeRoute,task:t?.ref,kind:t?.kind,box:row.box_id,run:row.task_run_id})
  }
  function choose(t?:Task) {
    navigate({...scopeRoute, task:t?.ref, kind:t?.kind})
    setSection(1)
  }
  function submitted(r:Run) {
    setCompose(undefined)
    setExpanded(false)
    navigate({scope:scopeFor(data,r.box_id), view:route.view, box:r.box_id,run:r.task_run_id,
      task:r.chain_ref || r.subject_ref || undefined, kind:r.chain_kind || r.subject_kind || undefined})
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
    if (artifact && artifact !== runId) setArtifact(undefined)
  },[artifact,runId])

  return <>
    <nav className="mobile-nav" aria-label="控制台区域">
      {['任务管理','任务履约','履约评测'].map((label,i)=><button key={label} aria-pressed={section===i}
        onClick={()=>setSection(i)}>{label}</button>)}
    </nav>
    <main className={'workspace section-' + section}>
      <Tasks tasks={tasks} active={task} boxes={data.box_stats} recent={records} runId={runId}
        choose={choose} selectRun={r=>{selectRun(r);setSection(2)}} compose={()=>setCompose({})}/>
      <div className="middle" style={{gridTemplateRows:'minmax(0,1fr) ' + (collapsed?'46px':accessHeight?accessHeight+'px':'clamp(156px, 25%, 255px)')}}>
        <section className={'panel fulfillment' + (expanded?' maximized':'')} aria-label="任务履约">
          <div className="panel-head">
            <h2><Boxes/>任务履约</h2>
            <label className="scope-picker" title="协作范围">
              <span>{scope==='__all__'?'全部范围':data.fulfillment_scope_names[scope] || '未归范围'}</span><ChevronDown size={14}/>
              <select value={scope} aria-label="协作范围" onChange={e=>{setDrawer(undefined);navigate({scope:e.target.value,view:'topology'})}}>
                <option value="__all__">全部范围</option>
                {Object.keys(data.fulfillment_scopes).map(key=>
                  <option key={key} value={key}>{data.fulfillment_scope_names[key] || '未归范围'}</option>)}
              </select>
            </label>
            <div className="mode">
              <button aria-pressed={!grid} title="拓扑视图" aria-label="拓扑视图" disabled={layout?.layout!=='radial'}
                onClick={()=>navigate({...route,view:'topology'})}><Network/><span>拓扑</span></button>
              <button aria-pressed={grid} title="平铺视图" aria-label="平铺视图"
                onClick={()=>navigate({...route,view:'grid'})}><LayoutGrid/><span>平铺</span></button>
            </div>
            <button className="tool" title={expanded?'退出全屏':'放大履约区'} onClick={()=>setExpanded(!expanded)}>
              {expanded ? <Minimize/>:<Maximize/>}
            </button>
          </div>
          {task && <div className="filter-tag"><span>{task.label || task.ref}</span>
            <button className="tool" title="返回范围总览" onClick={()=>choose()}><X/></button></div>}
          <div className="canvas">
            <div className="choice-bar">
              <button className="secondary" aria-expanded={drawer==='boxes'} onClick={()=>setDrawer(drawer==='boxes'?undefined:'boxes')}>
                <BoxIcon/>BeeBox <b>{boxes.length}</b><ChevronDown/>
              </button>
              <button className="secondary" aria-expanded={drawer==='assets'} onClick={()=>setDrawer(drawer==='assets'?undefined:'assets')}>
                <Database/>资产<ChevronDown/>
              </button>
            </div>
            <Topology boxes={mappedBoxes} layout={layout} view={grid?'grid':'topology'} selected={box?.box_id} onSelect={selectBox}/>
            {drawer && <>
              <div className="scrim" onClick={()=>setDrawer(undefined)}/>
              <div className={'drawer ' + drawer}>
                <div><strong>{drawer==='boxes'?'BeeBox':'最近履约资产'}</strong>
                  <button className="tool" title="关闭" onClick={()=>setDrawer(undefined)}><X/></button></div>
                {drawer === 'boxes' ? boxes.map(b=><button key={b.box_id} aria-pressed={b===box}
                  onClick={()=>selectBox(b.box_id)}>
                  <BoxIcon/><span>{boxName(b)}<small>{b.meta.role}</small></span>
                </button>) : <AssetPicker key={scope+task?.ref} boxes={boxes} selected={box}
                  select={(boxId,id)=>{
                    setDrawer(undefined)
                    navigate({...taskRoute,box:boxId,run:id})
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
        <Access records={records} boxes={data.box_stats} runId={runId} collapsed={collapsed} toggle={()=>setCollapsed(!collapsed)}
          select={r=>{selectRun(r);setSection(2)}}/>
      </div>
      <Evaluation box={box} run={run} error={selected.error || (selected.data && !run ? '履约记录与所选任务不匹配' : undefined)}
        loading={!!runId && !selected.data} refresh={reload} openAsset={openAsset}
        submit={()=>setCompose({initialBox:box?.box_id})}/>
    </main>
    {artifact && !viewAsset && <div role="status" className="toast">
      {selected.error || (selected.data ? '本次履约未记录资产' : '正在加载资产')}
      <button className="tool" title="关闭" onClick={()=>setArtifact(undefined)}><X/></button>
    </div>}
    {viewAsset && run && box && <Artifact run={run} box={box} boxes={data.box_stats}
      onClose={()=>setArtifact(undefined)}
      onRelay={(initialBox,task_type,handoff)=>{setArtifact(undefined);setCompose({initialBox,relay:{task_type,handoff}})}}/>}
    {compose && <Composer boxes={data.box_stats} {...compose} onClose={()=>setCompose(undefined)} onSubmitted={submitted}/>}
  </>
}

function App() {
  const [refresh,setRefresh] = useState(0)
  const {data,error,at} = useResource<Dashboard>('/api/data',refresh,true)
  const reload = () => setRefresh(n=>n+1)
  return <>
    <header className="app-head">
      <div className="brand">
        <svg width="33" height="36" viewBox="0 0 36 38" aria-hidden="true">
          <path d="M18 1 33 9.5 18 18 3 9.5Z" fill="#f1b130"/>
          <path d="M2 12 16.5 20.3V37L2 28.7Z" fill="#11af9d"/>
          <path d="M34 12 19.5 20.3V37L34 28.7Z" fill="#087366"/>
        </svg>
        BeeOS
      </div>
      <h1>履约控制台</h1>
      <span className="sync"><i className={'dot ' + (error?'bad':at?'good':'muted')}/>{error ? '刷新失败' : at?'已同步 '+ dateTime(at,true):'同步中'}</span>
      <button key={refresh} className="tool refresh" title="刷新数据" aria-label="刷新数据" onClick={reload}><RefreshCw/></button>
      <a className="workshop" href="/workshop" title="Workshop"><Wrench size={16}/><span>体检台</span></a>
    </header>
    {data ? <Workspace data={data} refresh={refresh} reload={reload}/> : <Empty text={error || '正在载入履约控制台'} error={!!error}/>}
  </>
}

createRoot(document.getElementById('root')!).render(<App/>)
