import { useState } from 'react'
import { ArrowUpRight, Bot, Boxes, ChevronDown, ChevronUp, CircleAlert, ClipboardList, Filter, Inbox, Plus, Search, X } from 'lucide-react'
import { boxName, dateTime, stateText, tone, type Box, type OrderReport, type Task } from './types'
import { api } from './api'
import { taskForOrder, useResource } from './data'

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

export function Badge({ status, acceptance_status }: Pick<OrderReport, 'status' | 'acceptance_status'>) {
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

type Summary = Pick<OrderReport,'box_id'|'status'|'acceptance_status'|'order_id'|'created_at'> & Pick<OrderReport,'task_id'|'task_item_id'|'item_key'|'subject_ref'|'subject_kind'>

export function AssetPicker({boxes,selected,select}: {
  boxes: Box[]; selected?: Box; select:(boxId:string,orderId:string)=>void
}) {
  const [id,setId] = useState(selected?.box_id)
  const box = boxes.find(b=>b.box_id===id)
  // The history endpoint has no subject identity. Only a known order belongs to a selected task.
  const taskOrder = box?.order
  const history = useResource<{artifacts: OrderReport[]}>(box && !taskOrder
    ? api.artifacts(box.box_id) : undefined, 0)
  const latest = useResource<OrderReport>(taskOrder ? api.order(taskOrder.order_id, 'report') : undefined, 0)
  const error = latest.error || history.error
  const rows = taskOrder ? latest.data ? latest.data.artifact ? [latest.data] : [] : undefined : history.data?.artifacts
  const unique = new Map(rows?.map(r=>[r.order_id,r]))
  return <>
    <label className="asset-picker">
      <select aria-label="资产来源" value={id} onChange={e=>setId(e.target.value)}>
        {boxes.map(b=><option key={b.box_id} value={b.box_id}>{boxName(b)}</option>)}
      </select>
      <small>{box?.box_context.produces.result_schema}</small>
    </label>
    {error ? <Empty error text={error}/> : !rows ? <Empty text="正在读取资产"/> :
      !unique.size ? <Empty text="暂无履约资产"/> :
        [...unique.values()].map(r=><button key={r.order_id} className="asset-row" title={r.order_id}
          onClick={()=>select(box!.box_id,r.order_id)}>
          <span>{dateTime(r.created_at)}<small>{r.order_id.slice(0,8)}</small></span>
          <Badge {...r}/><ArrowUpRight size={15}/>
        </button>)}
  </>
}

const taskStates = {
  done: ['已完成', 'good'], failed: ['已失败', 'bad'], cancelled: ['已取消', 'muted'],
  waiting: ['等待处理', 'warn'], in_progress: ['履约中', 'info'],
}

export function Tasks({ tasks, active, boxes, recent, orderId, choose, selectOrder, compose }: {
  tasks: Task[]; active?: Task; boxes: Box[]; recent: OrderReport[]; orderId?: string
  choose:(t?:Task)=>void; selectOrder:(r:Summary)=>void; compose?:()=>void
}) {
  const [search,setSearch] = useState('')
  const [filter,setFilter] = useState('')
  const filtered = tasks.filter(t => (!filter || t.state === filter) &&
    [t.label,t.ref,t.task_id,...t.boxes.map(b=>b.display_name)].join(' ').toLowerCase().includes(search.trim().toLowerCase()))
  const orders = new Map<string, Summary>()
  for (const order of recent) orders.set(order.order_id,order)
  for (const t of active ? [active] : tasks) {
    for (const b of t.boxes) {
      if (!b.order_id) continue
      const existing = orders.get(b.order_id)
      const taskItem = t.items?.find(i => i.task_item_id === b.task_item_id)
        ?? t.items?.find(i => i.beebox_id === b.box_id && i.item_key === b.item_key)
        ?? t.items?.find(i => i.beebox_id === b.box_id)
      orders.set(b.order_id, {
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
      {compose && <button className="action" onClick={compose}><Plus size={16}/>提交任务</button>}
    </div>
    <div className="search-row">
      <label><Search size={16}/><input aria-label="搜索任务" placeholder="搜索任务名称或编号" value={search}
        onChange={e=>setSearch(e.target.value)}/>{search && <button className="tool" title="清空" onClick={()=>setSearch('')}><X/></button>}</label>
      <label className={'select-icon' + (filter ? ' active' : '')} title="筛选任务">
        <Filter size={16}/><select aria-label="筛选任务" value={filter} onChange={e=>setFilter(e.target.value)}>
          <option value="">全部任务</option>
          {Object.entries(taskStates).map(([state,[label]])=><option key={state} value={state}>{label}</option>)}
        </select>
      </label>
    </div>
    <div className="list-scroll" key={search + filter}>
      {filtered.map(t => {
        if (t !== active) return <button key={t.task_id} className="task-row" aria-pressed={false}
          title={[t.label,t.ref,t.task_id].filter(Boolean).join(' · ')} onClick={()=>choose(t)}>
          <i className={'dot ' + taskStates[t.state][1]} aria-hidden="true"/>
          <span className="task-text">{t.label || t.ref}</span>
          <span className="task-meta"><Boxes size={13}/>{t.boxes.length} 个 BeeBox · {t.items?.length || 0} 个子任务 · {t.order_count || 0} 个履约单 · {taskStates[t.state][0]} <time>{dateTime(t.at)}</time></span>
        </button>

        const taskOrders = [...orders.values()]
          .filter(order => order.task_id === t.task_id || taskForOrder(tasks, order)?.task_id === t.task_id)
          .sort((a,b)=>b.created_at.localeCompare(a.created_at))
        const taskItems = active?.items || []
        const ordersByItem = new Map<string, Summary[]>()
        const ungroupedOrders: Summary[] = []
        const itemForOrder = (order: Summary) => {
          const exact = order.task_item_id && taskItems.find(item => item.task_item_id === order.task_item_id)
          if (exact) return exact
          const keyed = order.item_key && taskItems.find(item => item.item_key === order.item_key && item.beebox_id === order.box_id)
          if (keyed) return keyed
          const sameBox = taskItems.filter(item => item.beebox_id === order.box_id)
          return !order.task_item_id && !order.item_key && sameBox.length === 1 ? sameBox[0] : undefined
        }
        for (const order of taskOrders) {
          const item = itemForOrder(order)
          if (!item) {
            ungroupedOrders.push(order)
            continue
          }
          ordersByItem.set(item.task_item_id, [...(ordersByItem.get(item.task_item_id) || []), order])
        }
        const renderOrder = (r: Summary) => {
          const box = boxes.find(b => b.box_id === r.box_id)
          const name = box ? boxName(box) : r.box_id
          return <button key={r.order_id} className="order-row relation-row relation-order" aria-pressed={orderId===r.order_id}
            onClick={()=>selectOrder(r)} title={r.order_id}>
            <div className="relation-line">
              <span className="relation-kind">履约单</span>
              <strong>{name}</strong>
              <Badge {...r}/>
            </div>
            <div className="item-meta"><span>{r.order_id.slice(0,8)}</span><time>{dateTime(r.created_at)}</time></div>
          </button>
        }
        return <article key={t.task_id} className="task-card" aria-label={`任务详情 ${t.label || t.ref}`}>
          <div className="task-card-summary">
            <button className="task-row" aria-pressed={true}
              title={[t.label,t.ref,t.task_id].filter(Boolean).join(' · ')} onClick={()=>choose()}>
              <i className={'dot ' + taskStates[t.state][1]} aria-hidden="true"/>
              <span className="task-text">{t.label || t.ref}</span>
              <span className="task-meta"><Boxes size={13}/>{t.boxes.length} 个 BeeBox · {taskItems.length} 个子任务 · {taskOrders.length} 个履约单 · {taskStates[t.state][0]} <time>{dateTime(t.at)}</time></span>
            </button>
            <button className="tool task-card-close" title="取消任务选择" aria-label="取消任务选择" onClick={()=>choose()}><X/></button>
          </div>
          <div className="task-detail task-card-detail">
            <section className="task-section" data-kind="items" aria-label="履约链路">
              <div className="list-caption relation-caption"><strong>履约链路</strong><span>{taskItems.length} 个子任务 · {taskOrders.length} 个履约单</span></div>
              <div className="task-chain">
              {taskItems.map(item => {
                const box = boxes.find(b => b.box_id === item.beebox_id)
                const meta = [
                  item.item_key,
                  item.item_type && item.item_type !== item.item_key ? item.item_type : '',
                  box ? boxName(box) : item.beebox_id,
                ].filter(Boolean).join(' · ')
                return <div key={item.task_item_id} className="task-chain-group">
                  <div className="item-row relation-row relation-subtask" title={item.task_item_id}>
                    <div className="relation-line"><span className="relation-kind">子任务</span><strong>{item.item_name || item.item_key}</strong>
                    <span className={'badge ' + tone(item.item_status)}><i className="dot"/>{itemStateText(item.item_status)}</span></div>
                    <div className="item-meta"><span>{meta}</span><time>{dateTime(item.finished_at || item.updated_at || item.created_at)}</time></div>
                  </div>
                  <div className="task-chain-orders">
                    {(ordersByItem.get(item.task_item_id) || []).map(renderOrder)}
                    {!(ordersByItem.get(item.task_item_id)?.length) && <div className="relation-empty">暂无履约单</div>}
                  </div>
                </div>
              })}
              {ungroupedOrders.length > 0 && <div className="task-chain-group task-chain-unlinked">
                <div className="relation-unlinked-label">未关联子任务</div>
                <div className="task-chain-orders">{ungroupedOrders.map(renderOrder)}</div>
              </div>}
              {!taskItems.length && !taskOrders.length && <Empty text="当前任务暂无履约链路"/>}
              </div>
            </section>
          </div>
        </article>
      })}
      {!filtered.length && <Empty text={tasks.length ? '没有匹配的任务' : '暂无任务'}/>}
    </div>
  </section>
}

export function Access({ records, boxes, orderId, select, collapsed, toggle }: {
  records: OrderReport[]; boxes: Box[]; orderId?: string; select:(order:OrderReport)=>void; collapsed:boolean; toggle:()=>void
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
        return <button key={r.order_id} className="access-line" onClick={()=>select(r)} aria-pressed={r.order_id === orderId}
          title={[r.originator, r.intent, r.order_id].filter(Boolean).join(' · ')}>
          <span className="source">{r.originator || '未记录'}</span><span>{box?.meta.display_name || r.box_id}</span>
          <time>{dateTime(r.created_at)}</time><Badge {...r}/><ArrowUpRight size={14}/>
        </button>
      })}
      {!records.length && <Empty text="暂无可用的调用记录"/>}
    </div>}
  </section>
}
