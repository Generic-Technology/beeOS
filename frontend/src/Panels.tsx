import { useEffect, useState } from 'react'
import { ArrowUpRight, Bot, Boxes, ChevronDown, ChevronUp, CircleAlert, ClipboardList, Filter, Inbox, Plus, Search, X } from 'lucide-react'
import { boxName, dateTime, stateText, tone, type AgentAccess, type AssetView, type Box, type OrderReport, type Task, type TaskItem } from './types'
import { api } from './api'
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

export function Badge({ status, acceptance_status }: Pick<OrderReport, 'status' | 'acceptance_status'>) {
  return <span className={'badge ' + tone(status, acceptance_status)}>
    <i className="dot"/>{stateText(status, acceptance_status)}
  </span>
}

export function itemStateText(status?: string | null) {
  if (status === 'pending') return '待交付'
  if (status === 'in_progress') return '交付中'
  if (status === 'completed') return '已完成'
  if (status === 'failed') return '已失败'
  if (status === 'cancelled') return '已取消'
  return status || '未开始'
}

export function AssetPicker({boxes,selected,task,item,select}: {
  boxes: Box[]; selected?: Box; task?: Task; item?: TaskItem; select:(boxId:string,orderId:string)=>void
}) {
  const [assetType,setAssetType] = useState<'system'|'document'|'data'>('document')
  const [id,setId] = useState(selected?.box_id)
  const box = boxes.find(b=>b.box_id===id)
  const assets = useResource<{items: AssetView[]; next_cursor?: string | null}>(api.assets({
    type: assetType,
    // Document assets are scoped to the selected fulfillment source. System
    // and data assets form the user's enterprise directory and are loaded
    // across the permitted organization scope.
    task_id: assetType === 'document' ? task?.task_id : undefined,
    task_item_id: assetType === 'document' ? item?.task_item_id : undefined,
    box_id: assetType === 'document' ? box?.box_id : undefined,
    limit: 100,
  }), 0)
  // Keep older deployments and saved browser tests usable while the projection
  // endpoint rolls out. A successful empty projection remains authoritative.
  const legacy = useResource<{artifacts: OrderReport[]}>(
    assetType === 'document' && box && assets.error ? api.artifacts(box.box_id) : undefined, 0)
  const error = assets.error
  const legacyRows: AssetView[] | undefined = assets.error && legacy.data && box ? legacy.data.artifacts.map((r: OrderReport) => ({
    asset_type: 'document',
    asset_ref: null,
    name: boxName(box),
    status: r.status,
    acceptance_status: r.acceptance_status,
    relation: 'fulfillment_result',
    materialized: false,
    source: {
      order_id: r.order_id,
      task_id: r.task_id,
      task_item_id: r.task_item_id,
      box_id: r.box_id,
    },
    content: r.artifact,
    created_at: r.created_at,
    updated_at: r.created_at,
  })) : undefined
  const rows: AssetView[] | undefined = assets.data?.items ?? legacyRows
  const assetRows = rows?.map(r=>{
    const orderId = r.source.order_id
    const order: OrderReport = {
      order_id: orderId || r.source.result_record_id || r.asset_ref || r.name,
      box_id: r.source.box_id || box?.box_id || '',
      task_id: r.source.task_id || undefined,
      task_item_id: r.source.task_item_id || undefined,
      status: r.status || 'completed',
      acceptance_status: r.acceptance_status || 'accepted',
      created_at: r.created_at,
    }
    return {asset: r, order, orderId}
  })
  const assetLabel = assetType === 'system' ? '系统' : assetType === 'data' ? '数据' : '文档'
  const assetList = (assetRows && !assetRows.length) ? <Empty text={`暂无${assetLabel}资产`}/> : assetRows?.map(({asset:r,order,orderId})=> {
    const href = r.url || r.access_url || r.link
    const content = <>
      <span>{r.name}<small>{r.description || (href ? '打开系统' : r.asset_ref || dateTime(r.created_at))}{orderId ? ' · ' + orderId.slice(0,8) : ''}</small></span>
      {assetType === 'document' && <Badge {...order}/>}<ArrowUpRight size={15}/>
    </>
    if (href && (assetType === 'system' || assetType === 'data')) {
      return <a key={r.source.result_record_id || r.asset_ref || r.name + r.created_at} className="asset-row" title={href}
        href={href} target="_blank" rel="noreferrer">{content}</a>
    }
    return <button key={r.source.result_record_id || r.asset_ref || r.name + r.created_at} className="asset-row" title={r.asset_ref || r.name}
      disabled={!orderId || !r.source.box_id}
      onClick={()=>orderId && r.source.box_id && select(r.source.box_id,orderId)}>{content}</button>
  })
  return <>
    <div className="asset-types" role="tablist" aria-label="企业资产类型">
      <button role="tab" aria-selected={assetType==='system'} onClick={()=>setAssetType('system')}>系统资产</button>
      <button role="tab" aria-selected={assetType==='document'} onClick={()=>setAssetType('document')}>文档资产</button>
      <button role="tab" aria-selected={assetType==='data'} onClick={()=>setAssetType('data')}>数据资产</button>
    </div>
    {assetType !== 'document' ? <div className="asset-type-empty">
      <strong>{assetLabel}资产</strong>
      {error ? <Empty error text={error}/> : !rows ? <Empty text={`正在读取${assetLabel}资产`}/> : null}
      {rows && !rows.length && <Empty text={`暂无已登记${assetLabel}资产`}/>}
      {rows && rows.length ? assetList : null}
    </div> : <>
      <div className="asset-type-label">文档资产</div>
      <label className="asset-picker">
        <span>交付产物来源</span>
        <select aria-label="文档资产来源" value={id} onChange={e=>setId(e.target.value)}>
          {boxes.map(b=><option key={b.box_id} value={b.box_id}>{boxName(b)}</option>)}
        </select>
        <small>{box?.box_context.produces.result_schema}</small>
      </label>
      {error && !legacy.data ? <Empty error text={error}/> : !rows ? <Empty text="正在读取文档资产"/> : assetList}
    </>}
  </>
}

export const taskStates = {
  done: ['已完成', 'good'], failed: ['已失败', 'bad'], cancelled: ['已取消', 'muted'],
  waiting: ['等待处理', 'warn'], in_progress: ['交付中', 'info'],
}

export function Tasks({ tasks, active, boxes, activeItemId, choose, chooseItem, compose }: {
  tasks: Task[]; active?: Task; boxes: Box[]; activeItemId?: string
  choose:(t?:Task)=>void; chooseItem:(item:Task['items'][number])=>void; compose?:()=>void
}) {
  const [search,setSearch] = useState('')
  const [filter,setFilter] = useState('')
  const filtered = tasks.filter(t => (!filter || t.state === filter) &&
    [t.label,t.ref,t.task_id,...t.boxes.map(b=>b.display_name)].join(' ').toLowerCase().includes(search.trim().toLowerCase()))
  return <section className="panel tasks" aria-label="业务需求管理">
    <div className="panel-head">
      <h2><ClipboardList/>业务需求管理</h2>
      {compose && <button className="action" onClick={compose}><Plus size={16}/>提交需求</button>}
    </div>
    <div className="search-row">
      <label><Search size={16}/><input aria-label="搜索需求" placeholder="搜索需求名称或编号" value={search}
        onChange={e=>setSearch(e.target.value)}/>{search && <button className="tool" title="清空" onClick={()=>setSearch('')}><X/></button>}</label>
      <label className={'select-icon' + (filter ? ' active' : '')} title="筛选需求">
        <Filter size={16}/><select aria-label="筛选需求" value={filter} onChange={e=>setFilter(e.target.value)}>
          <option value="">全部需求</option>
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
          <span className="task-meta"><Boxes size={13}/>{t.boxes.length} 个企业业务流程 · {t.items?.length || 0} 个子任务 · {taskStates[t.state][0]} <time>{dateTime(t.at)}</time></span>
        </button>

        const taskItems = active?.items || []
        return <article key={t.task_id} className="task-card" aria-label={`需求详情 ${t.label || t.ref}`}>
          <div className="task-card-summary">
            <button className="task-row" aria-pressed={true}
              title={[t.label,t.ref,t.task_id].filter(Boolean).join(' · ')} onClick={()=>choose()}>
              <i className={'dot ' + taskStates[t.state][1]} aria-hidden="true"/>
              <span className="task-text">{t.label || t.ref}</span>
              <span className="task-meta"><Boxes size={13}/>{t.boxes.length} 个企业业务流程 · {taskItems.length} 个子任务 · {taskStates[t.state][0]} <time>{dateTime(t.at)}</time></span>
            </button>
            <button className="tool task-card-close" title="取消需求选择" aria-label="取消需求选择" onClick={()=>choose()}><X/></button>
          </div>
          <div className="task-detail task-card-detail">
            <section className="task-section" data-kind="items" aria-label="需求下的子任务">
              <div className="list-caption relation-caption"><strong>子任务</strong><span>{taskItems.length} 个，点击后查看交付详情</span></div>
              <div className="task-chain">
              {taskItems.map(item => {
                const box = boxes.find(b => b.box_id === item.beebox_id)
                const meta = [
                  item.item_key,
                  item.item_type && item.item_type !== item.item_key ? item.item_type : '',
                  box ? boxName(box) : item.beebox_id,
                ].filter(Boolean).join(' · ')
                return <div key={item.task_item_id} className="task-chain-group task-item-group">
                  <button className="item-row relation-row relation-subtask task-item-nav" aria-pressed={activeItemId === item.task_item_id}
                    title={item.task_item_id} onClick={()=>chooseItem(item)}>
                    <div className="relation-line"><span className="relation-kind">子任务</span><strong>{item.item_name || item.item_key}</strong>
                    <span className={'badge ' + tone(item.item_status)}><i className="dot"/>{itemStateText(item.item_status)}</span></div>
                    <div className="item-meta"><span>{meta}</span><time>{dateTime(item.finished_at || item.updated_at || item.created_at)}</time></div>
                  </button>
                </div>
              })}
              {!taskItems.length && <Empty text="当前需求暂无子任务"/>}
              </div>
            </section>
          </div>
        </article>
      })}
      {!filtered.length && <Empty text={tasks.length ? '没有匹配的需求' : '暂无需求'}/>}
    </div>
  </section>
}

function accessSourceLabel(source?: string | null) {
  if (source === 'agent') return 'Agent'
  if (source === 'system') return '系统'
  if (source === 'human' || source === 'user') return '用户'
  return source || '未标识'
}

function accessStatusLabel(status?: string | null) {
  if (status === 'offline' || status === 'revoked') return ['不可用', 'muted']
  if (status === 'executing' || status === 'in_progress') return ['执行中', 'info']
  if (status === 'connected' || status === 'online') return ['已接入', 'good']
  return ['待接入', 'muted']
}

export function Access({ records, boxes, orderId, select, collapsed, toggle, agent, task, current }: {
  records: OrderReport[]; boxes: Box[]; orderId?: string; select:(order:OrderReport)=>void; collapsed:boolean; toggle:()=>void
  agent?: AgentAccess | AgentAccess[] | null
  task?: Task
  current?: OrderReport
}) {
  const selected = current || records.find(r => r.order_id === orderId)
  const accessList = agent ? (Array.isArray(agent) ? agent : [agent]) : []
  const selectedCreatorType = selected?.creator_type || task?.creator_type
  const selectedCreatorId = selected?.creator_id || task?.creator_id
  const preferred = accessList.find(row => row.subject === selectedCreatorId) || accessList[0] || {}
  const creatorType = selectedCreatorType || preferred.source
  const creatorId = selectedCreatorId || preferred.subject
  const source = creatorType || preferred.source
  const isAgent = creatorType === 'agent' || source === 'agent'
  const identity = preferred.name || preferred.display_name || creatorId || (isAgent ? '交付 Agent' : selected?.agent_name || selected?.agent_id || '未记录执行身份')
  const accessType = creatorType === 'agent' ? 'Agent API' : creatorType === 'system' ? '系统调用' : creatorType === 'human' || creatorType === 'user' ? '用户会话' : preferred.access_type || selected?.access_type || '未记录接入方式'
  const accessStatus = preferred.status || selected?.access_status ||
    (task?.state === 'in_progress' ? 'executing' : creatorId || isAgent ? 'connected' : undefined)
  const allowed = preferred.permissions || selected?.access_permissions || []
  const scopeIds = preferred.boxes?.length ? preferred.boxes : task?.boxes?.map(b => b.box_id) || (selected?.box_id ? [selected.box_id] : [])
  const baseAgent: AgentAccess = {
    ...preferred,
    subject: creatorId || preferred.subject,
    name: identity,
    source,
    access_type: accessType,
    status: accessStatus,
    permissions: allowed,
    boxes: scopeIds,
  }
  const hasSelectedAgent = !!creatorId && accessList.some(row =>
    (row.subject || row.name || row.display_name) === creatorId)
  const agents = accessList.length
    ? (creatorId && !hasSelectedAgent ? [baseAgent, ...accessList] : accessList)
    : [baseAgent]
  const uniqueAgents = agents.reduce<AgentAccess[]>((result, row) => {
    const key = row.subject || row.name || row.display_name || '交付 Agent'
    if (!result.some(item => (item.subject || item.name || item.display_name || '交付 Agent') === key)) result.push(row)
    return result
  }, [])
  if (!uniqueAgents.length) uniqueAgents.push(baseAgent)
  const currentKey = creatorId || preferred.subject || preferred.name || preferred.display_name
  const [activeKey, setActiveKey] = useState<string | undefined>(currentKey || undefined)
  useEffect(()=>setActiveKey(currentKey || undefined), [currentKey])
  const activeAgentKey = activeKey && uniqueAgents.some(row => (row.subject || row.name || row.display_name) === activeKey)
    ? activeKey : currentKey || (uniqueAgents[0].subject || uniqueAgents[0].name || uniqueAgents[0].display_name)
  return <section className="panel access" aria-label="交付 Agent">
    <div className="panel-head">
      <h2><Bot/>交付 Agent <small className="agent-count">· {uniqueAgents.length} 个</small></h2><span className="access-label">当前接入</span>
      <button className="tool" aria-expanded={!collapsed} aria-label={collapsed ? '展开交付 Agent':'折叠交付 Agent'}
        title={collapsed ? '展开交付 Agent':'折叠交付 Agent'} onClick={toggle}>{collapsed ? <ChevronUp/>:<ChevronDown/>}</button>
    </div>
    {!collapsed && <div className="access-body">
      <div className="agent-access-list" aria-label="交付 Agent 列表">
        {uniqueAgents.map((row, index) => {
          const rowKey = row.subject || row.name || row.display_name || '交付 Agent-' + index
          const rowSource = row.source || source
          const rowType = row.access_type || (rowSource === 'agent' ? 'Agent API' : '未记录接入方式')
          const rowStatus = row.status || (rowKey === currentKey ? accessStatus : undefined)
          const [rowStatusText, rowStatusTone] = accessStatusLabel(rowStatus)
          const rowScopeIds = row.boxes?.length ? row.boxes : rowKey === currentKey ? scopeIds : []
          const rowScope = rowScopeIds.length ? rowScopeIds.map(id => boxes.find(b=>b.box_id === id)?.meta.display_name || id).join('、') : '未指定范围'
          const rowName = row.name || row.display_name || row.subject || (rowSource === 'agent' ? '交付 Agent' : '未记录执行身份')
          const active = rowKey === activeAgentKey
          return <button key={rowKey} className={'agent-access-tile' + (active ? ' active' : '')} aria-pressed={active}
            onClick={()=>setActiveKey(rowKey)} title={[rowName, rowType, rowScope].join(' · ')}>
            <div className="agent-tile-head"><span className="agent-access-icon"><Bot size={17}/></span><strong>{rowName}</strong>
              <span className={'access-state ' + rowStatusTone}><i className="dot"/>{rowStatusText}</span></div>
            <small>{accessSourceLabel(rowSource)} · {rowType}</small>
            <span className="agent-tile-scope">执行范围 <b>{rowScope}</b></span>
          </button>
        })}
      </div>
      <details className="access-history">
        <summary>调用记录 <small>{records.length}</small></summary>
        <div className="access-log">
          <div className="access-line log-head"><span>发起来源</span><span>交付目标</span><span>时间</span><span>交付状态</span></div>
          {records.map(r=>{
            const box = boxes.find(b=>b.box_id === r.box_id)
            return <button key={r.order_id} className="access-line" onClick={()=>select(r)} aria-pressed={r.order_id === orderId}
              title={[r.originator, r.intent, r.order_id].filter(Boolean).join(' · ')}>
              <span className="source">{r.originator || '未记录'}</span><span>{box?.meta.display_name || r.box_id}</span>
              <time>{dateTime(r.created_at)}</time><Badge {...r}/><ArrowUpRight size={14}/>
            </button>
          })}
          {!records.length && <Empty text="当前需求暂无调用记录"/>}
        </div>
      </details>
    </div>}
  </section>
}
