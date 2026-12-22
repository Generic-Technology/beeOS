import { useState } from 'react'
import { ArrowUpRight, Bot, Boxes, ChevronDown, ChevronUp, CircleAlert, ClipboardList, Filter, Inbox, Plus, Search, X } from 'lucide-react'
import { boxName, dateTime, stateText, tone, type Box, type Run, type Task } from './types'
import { useResource } from './data'

export function Tabs({ options, current, onChange }: {
  options: string[]; current: number; onChange: (index:number) => void
}) {
  return <div className="tabs" role="tablist">
    {options.map((text, i) => <button key={text} role="tab" aria-selected={i === current}
      onClick={() => onChange(i)}>{text}</button>)}
  </div>
}

export function Empty({ text, error }: { text: string; error?: boolean }) {
  return <div className="empty" role={error ? 'alert' : 'status'}>
    {error ? <CircleAlert size={28}/> : <Inbox size={28}/>} {text}
  </div>
}

export function Badge({ status, acceptance_status }: Pick<Run, 'status' | 'acceptance_status'>) {
  return <span className={'badge ' + tone(status, acceptance_status)}>
    <i className="dot"/>{stateText(status, acceptance_status)}
  </span>
}

function itemStateText(status?: string | null) {
  if (status === 'pending') return '待履约'
  if (status === 'in_progress') return '履约中'
  if (status === 'completed') return '已完成'
  if (status === 'failed') return '已失败'
  if (status === 'cancelled') return '已取消'
  return status || '未开始'
}

type Summary = Pick<Run,'box_id'|'status'|'acceptance_status'|'task_run_id'|'created_at'> & Pick<Run,'task_id'|'task_item_id'|'item_key'|'subject_ref'|'subject_kind'>

export function AssetPicker({boxes,selected,select}: {
  boxes: Box[]; selected?: Box; select:(boxId:string,runId:string)=>void
}) {
  const [id,setId] = useState(selected?.box_id)
  const box = boxes.find(b=>b.box_id===id)
  // The history endpoint has no subject identity. Only a known run belongs to a selected task.
  const taskRun = box?.task_run
  const history = useResource<{artifacts: Run[]}>(box && !taskRun
    ? '/api/boxes/' + encodeURIComponent(box.box_id) + '/artifacts' : undefined, 0)
  const latest = useResource<Run>(taskRun ? '/api/runs/' + encodeURIComponent(taskRun.task_run_id) : undefined, 0)
  const error = latest.error || history.error
  const rows = taskRun ? latest.data ? latest.data.artifact ? [latest.data] : [] : undefined : history.data?.artifacts
  const unique = new Map(rows?.map(r=>[r.task_run_id,r]))
  return <>
    <label className="asset-picker">
      <select aria-label="资产来源" value={id} onChange={e=>setId(e.target.value)}>
        {boxes.map(b=><option key={b.box_id} value={b.box_id}>{boxName(b)}</option>)}
      </select>
      <small>{box?.box_context.produces.result_schema}</small>
    </label>
    {error ? <Empty error text={error}/> : !rows ? <Empty text="正在读取资产"/> :
      !unique.size ? <Empty text="暂无履约资产"/> :
        [...unique.values()].map(r=><button key={r.task_run_id} className="asset-row" title={r.task_run_id}
          onClick={()=>select(box!.box_id,r.task_run_id)}>
          <span>{dateTime(r.created_at)}<small>{r.task_run_id.slice(0,8)}</small></span>
          <Badge {...r}/><ArrowUpRight size={15}/>
        </button>)}
  </>
}

export function Tasks({ tasks, active, boxes, recent, runId, choose, selectRun, compose }: {
  tasks: Task[]; active?: Task; boxes: Box[]; recent: Run[]; runId?: string
  choose:(t?:Task)=>void; selectRun:(r:Summary)=>void; compose:()=>void
}) {
  const [tab,setTab] = useState(0)
  const [search,setSearch] = useState('')
  const [filter,setFilter] = useState('')
  const filtered = tasks.filter(t => (!filter || t.state === filter) &&
    [t.label,t.ref,...t.boxes.map(b=>b.display_name)].join(' ').toLowerCase().includes(search.trim().toLowerCase()))
  const orders = new Map<string, Summary>()
  for (const run of recent) orders.set(run.task_run_id,run)
  for (const t of active ? [active] : tasks) {
    for (const b of t.boxes) {
      if (!b.task_run_id) continue
      const existing = orders.get(b.task_run_id)
      const taskItem = t.items?.find(i => i.task_item_id === b.task_item_id)
        ?? t.items?.find(i => i.beebox_id === b.box_id && i.item_key === b.item_key)
        ?? t.items?.find(i => i.beebox_id === b.box_id)
      orders.set(b.task_run_id, {
        ...existing,
        ...b,
        created_at: b.at,
        task_id: existing?.task_id ?? t.task_id,
        subject_ref: existing?.subject_ref ?? t.ref,
        subject_kind: existing?.subject_kind ?? t.kind,
        task_item_id: existing?.task_item_id ?? b.task_item_id ?? taskItem?.task_item_id,
        item_key: existing?.item_key ?? b.item_key ?? taskItem?.item_key,
      })
    }
  }
  return <section className="panel tasks" aria-label="任务管理">
    <div className="panel-head">
      <h2><ClipboardList/>任务管理</h2>
      <button className="action" onClick={compose}><Plus size={16}/>提交任务</button>
    </div>
    <Tabs options={['任务列表','任务子项','履约单']} current={tab} onChange={setTab}/>
    {tab === 0 && <>
      <div className="search-row">
        <label><Search size={16}/><input aria-label="搜索任务" placeholder="搜索任务名称或编号" value={search}
          onChange={e=>setSearch(e.target.value)}/>{search && <button className="tool" title="清空" onClick={()=>setSearch('')}><X/></button>}</label>
        <label className={'select-icon' + (filter ? ' active' : '')} title="筛选任务">
          <Filter size={16}/><select aria-label="筛选任务" value={filter} onChange={e=>setFilter(e.target.value)}>
            <option value="">全部任务</option><option value="done">已完成</option><option value="failed">未完成</option>
          </select>
        </label>
      </div>
      <div className="list-scroll" key={search + filter}>
        {filtered.map(t => <button key={t.kind + '/' + t.ref} className="task-row" aria-pressed={t === active}
          title={(t.label || t.ref) + ' · ' + t.ref} onClick={()=>choose(t === active ? undefined : t)}>
          <i className={'dot ' + (t.boxes.some(b=>b.status==='waiting_external') ? 'warn' : t.state === 'done' ? 'good':'bad')}/>
          <span className="task-text">{t.label || t.ref}</span>
          <span className="task-meta"><Boxes size={13}/>{t.boxes.length} 个 BeeBox <time>{dateTime(t.at)}</time></span>
        </button>)}
        {!filtered.length && <Empty text={tasks.length ? '没有匹配的任务' : '暂无任务'}/>}
      </div>
    </>}
    {tab !== 0 && active && <div className="filter-tag"><span>{active.label || active.ref}</span>
      <button className="tool" title="取消任务选择" onClick={()=>choose()}><X/></button></div>}
    {tab === 1 && <div className="list-scroll">
      {active ? <>
        <div className="list-caption">任务子项 · {active.items?.length || 0}</div>
        {(active.items || []).map(item => {
          const box = boxes.find(b => b.box_id === item.beebox_id)
          const meta = [
            item.item_key,
            item.item_type && item.item_type !== item.item_key ? item.item_type : '',
            box ? boxName(box) : item.beebox_id,
          ].filter(Boolean).join(' · ')
          return <div key={item.task_item_id} className="item-row" title={item.task_item_id}>
            <strong>{item.item_name || item.item_key}</strong>
            <span className={'badge ' + tone(item.item_status)}><i className="dot"/>{itemStateText(item.item_status)}</span>
            <small className="item-meta">{meta}</small>
            <time>{dateTime(item.finished_at || item.updated_at || item.created_at)}</time>
          </div>
        })}
        {!(active.items?.length) && <Empty text="当前任务暂无任务子项记录"/>}
      </> : <Empty text="尚未选择任务"/>}
    </div>}
    {tab === 2 && <div className="list-scroll">
      <div className="list-caption">最近履约</div>
      {[...orders.values()].sort((a,b)=>b.created_at.localeCompare(a.created_at)).map(r=>{
        const box = boxes.find(b=>b.box_id===r.box_id)
        const task = tasks.find(t =>
          (!!r.task_id && t.task_id === r.task_id)
          || (!!r.subject_ref && r.subject_ref === t.ref && r.subject_kind === t.kind)
          || t.boxes.some(b => b.task_run_id === r.task_run_id))
        const item = task?.items?.find(i => i.task_item_id === r.task_item_id)
          ?? task?.items?.find(i => i.item_key === r.item_key && i.beebox_id === r.box_id)
          ?? task?.items?.find(i => i.beebox_id === r.box_id)
        const taskLabel = task?.label || r.subject_ref || '未识别任务'
        const taskMeta = [task?.ref || r.subject_ref, task?.kind || r.subject_kind].filter(Boolean).join(' · ')
        const itemLabel = item?.item_name || item?.item_key || r.item_key || '—'
        return box && <button key={r.task_run_id} className="order-row" aria-pressed={runId===r.task_run_id}
          onClick={()=>selectRun(r)} title={r.task_run_id}>
          <div className="order-head">
            <strong>{taskLabel}</strong><Badge {...r}/>
          </div>
          <div className="order-facts">
            <small><b>任务</b><span>{taskMeta || '—'}</span></small>
            <small><b>子项</b><span>{itemLabel}{item?.item_key && item.item_key !== itemLabel ? ' · ' + item.item_key : ''}</span></small>
            <small><b>履约单</b><span>{boxName(box)} · {r.task_run_id.slice(0,8)} · {dateTime(r.created_at)}</span></small>
          </div>
        </button>
      })}
      {!orders.size && <Empty text="暂无履约单"/>}
    </div>}
  </section>
}

export function Access({ records, boxes, runId, select, collapsed, toggle }: {
  records: Run[]; boxes: Box[]; runId?: string; select:(run:Run)=>void; collapsed:boolean; toggle:()=>void
}) {
  return <section className="panel access" aria-label="Agent Access">
    <div className="panel-head">
      <h2><Bot/>Agent Access</h2><span className="access-label">最近调用</span>
      <button className="tool" aria-expanded={!collapsed} aria-label={collapsed ? '展开接入区':'折叠接入区'}
        title={collapsed ? '展开接入区':'折叠接入区'} onClick={toggle}>{collapsed ? <ChevronUp/>:<ChevronDown/>}</button>
    </div>
    {!collapsed && <div className="access-log">
      <div className="access-line log-head"><span>发起来源</span><span>调用目标</span><span>时间</span><span>履约状态</span></div>
      {records.map(r=>{
        const box = boxes.find(b=>b.box_id === r.box_id)
        return <button key={r.task_run_id} className="access-line" onClick={()=>select(r)} aria-pressed={r.task_run_id === runId}
          title={[r.originator, r.intent, r.task_run_id].filter(Boolean).join(' · ')}>
          <span className="source">{r.originator || '未记录'}</span><span>{box?.meta.display_name || r.box_id}</span>
          <time>{dateTime(r.created_at)}</time><Badge {...r}/><ArrowUpRight size={14}/>
        </button>
      })}
      {!records.length && <Empty text="暂无可用的调用记录"/>}
    </div>}
  </section>
}
