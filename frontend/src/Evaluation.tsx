import { useState } from 'react'
import { ArrowLeft, ChevronRight, Check, CircleCheck, CircleMinus, CircleX, ClipboardCheck, X } from 'lucide-react'
import { Badge, Empty, Tabs, itemStateText, taskStates } from './Panels'
import { boxName, dateTime, tone, type OrderReport, type Box, type Task, type TaskItem } from './types'
import { deliveries, deliveryVerdict, requirementVerdict, verdicts, type Verdict } from './acceptance'
import { api, post } from './api'

const terms:Record<string,string> = {
  no_hallucination:'原文一致性',
  contract_compliance:'契约合规性',source_coverage:'原文覆盖率',trace_integrity:'溯源完整性',
  requirement_coverage:'需求覆盖率', reference_integrity:'引用完整性', requirement_count:'需求数量',
  graph_fidelity:'关系图保真度',graph_integrity:'图完整性',content_fidelity:'内容保真度',
  document_integrity:'文档完整性', node_count:'节点数量',
}
const operators:Record<string,string> = {eq:'=',gte:'≥',gt:'>',lt:'<',lte:'≤',ne:'≠'}
function fmt(value:unknown) {
  if (value == null) return '—'
  if (typeof value === 'boolean') return value ? '是':'否'
  return typeof value === 'string' ? value : JSON.stringify(value)
}

function Decision({order, refresh}:{order:OrderReport; refresh:()=>void}) {
  const [note,setNote] = useState('')
  const [pending,setPending] = useState(false)
  const [error,setError] = useState('')
  const actions = order.allowed_actions ?? []
  const version = order.waiting_reason === 'version_check'
  const decision = order.waiting_reason === 'acceptance_decision'
  const execute = actions.includes('execute_order') && !order.waiting_reason
  const canRespond = version ? actions.includes('confirm_order_version') : decision && actions.includes('submit_decision')
  const label = version ? '确认说明' : '判定意见'
  async function submit(action: 'decision' | 'confirm-version' | 'execute', value?: 'approve' | 'reject') {
    setPending(true)
    setError('')
    try {
      await post(api.order(order.order_id, action), action === 'execute' ? {} : {decision: value, note})
      refresh()
    } catch(e) {
      setError(String(e))
      setPending(false)
    }
  }
  if (!order.waiting_reason && !execute) return null
  return <div className="decision">
    <h3>{version ? '待确认交付版本' : decision ? '待人工判定' : '待执行'}</h3>
    {order.pending_external && <pre>{JSON.stringify(order.pending_external,null,2)}</pre>}
    {canRespond && <>
      <textarea aria-label={label} value={note} placeholder={label} onChange={e=>setNote(e.target.value)}/>
      <div>
        {version
          ? <button disabled={pending} className="action" onClick={()=>submit('confirm-version')}>确认版本</button>
          : <>
            <button disabled={pending} className="action" onClick={()=>submit('decision','approve')}><Check size={16}/>放行</button>
            <button disabled={pending} className="secondary" onClick={()=>submit('decision','reject')}><X size={16}/>拒绝</button>
          </>}
      </div>
    </>}
    {execute && <button disabled={pending} className="action" onClick={()=>submit('execute')}>执行履约单</button>}
    {error && <p role="alert">{error}</p>}
  </div>
}

function Results({order}:{order:OrderReport}) {
  const rules = order.acceptance_detail || []
  if (!rules.length && !order.acceptance_status && ['failed','partially_completed'].includes(order.status)) {
    return <><h3>交付中止 · 未进入验收</h3><p className="explain">{order.error_reason || order.error_kind || '未记录错误详情'}</p></>
  }
  const { applicable, passed } = order.acceptance_summary ?? { applicable: 0, passed: 0 }
  const rate = applicable ? Math.round(100*passed/applicable) : null
  return <>
    {order.acceptance_summary && rules.length > 0 && <div className="result-summary">
      <div className="donut" style={{background: 'conic-gradient(var(--brand) ' + (rate || 0) + '%, #dfe9ed 0)'}}>
        <b>{rate == null ? '—' : rate + '%'}</b>
      </div>
      <div><span>本次判据通过率</span><strong>{passed} / {applicable} 项通过</strong></div>
      <div><span>执行耗时</span><strong>{order.duration_ms == null ? '—' : order.duration_ms < 1000 ? order.duration_ms + ' ms' : (order.duration_ms / 1000).toFixed(2)+' s'}</strong></div>
    </div>}
    {order.human_decision && <p className="explain">人工{order.human_decision.decision === 'approve' ? '放行':'拒绝'} · {order.human_decision.decided_by} {order.human_decision.note}</p>}
    {order.rejection_class && <p className="explain">{order.rejection_class}</p>}
    {order.status === 'failed' && <p className="explain">{order.error_reason || order.error_kind}</p>}
    <h3>验收判据 <small>{rules.length}</small></h3>
    {rules.map((rule,i)=>{
      const skipped = rule.not_applicable || rule.outcome === 'not_applicable'
      const Mark = skipped ? CircleMinus : rule.passed ? CircleCheck : CircleX
      return <div className="rule" key={i} title={rule.metric}>
        <Mark size={16} className={skipped ? 'muted':rule.passed?'good':'bad'}/>
        <div><strong>{terms[rule.metric] || rule.metric}</strong>
          <small>{skipped ? '不适用' : '目标 ' + (operators[rule.op] || rule.op) + ' ' + fmt(rule.expected)}</small></div>
        <span>{skipped ? '—' : fmt(rule.actual)}</span>
      </div>
    })}
    {!rules.length && <Empty text="本次交付没有判据明细"/>}
  </>
}

function Trace({order}:{order:OrderReport}) {
  const ops = order.op_trace ?? []
  return <>
    <h3>执行步骤 <small>{ops.length}</small></h3>
    {ops.map((op,i)=><div className="step" key={i}>
      <i className={'dot ' + tone(op.status)}/><div><strong>{op.op_id}</strong>
      <small>{op.started_at && dateTime(op.started_at,true)} {op.status}</small>
      {op.error && <p className="bad">{op.error}</p>}</div>
    </div>)}
    {!ops.length && <Empty text="本次交付没有操作轨迹"/>}
    <h3>插件记录</h3>
    {order.plugin_trace?.map((p,i)=><div className="step" key={i}>
      <div><strong>{p.plugin_id || p.extension_point}</strong><small>{p.op_id} {p.status} {p.calls != null && p.calls+' 次'}</small></div>
    </div>)}
    {!order.plugin_trace?.length && <p className="muted">{order.plugin_trace ? '无插件执行' : '未记录插件轨迹'}</p>}
  </>
}

function Exceptions({order}:{order:OrderReport}) {
  const errors = order.op_trace?.filter(op=>op.error) ?? []
  if (!errors.length && !order.rejection_class && !order.error_kind && tone(order.status,order.acceptance_status)==='good' && !order.human_decision)
    return <Empty text="本次交付无异常记录"/>
  return <>
    <h3>交付异常</h3>
    <p className="explain">{order.rejection_class || order.error_kind || order.status}</p>
    {order.error_reason && <p>{order.error_reason}</p>}
    {errors.map((op,i)=><div key={i}><strong>{op.op_id}</strong><p>{op.error}</p></div>)}
    {order.policy_decision != null && <pre>{JSON.stringify(order.policy_decision,null,2)}</pre>}
    {order.human_decision && <pre>{JSON.stringify(order.human_decision,null,2)}</pre>}
  </>
}

function VerdictBadge({value}:{value:Verdict}) {
  const [label,color] = verdicts[value]
  return <span className={'badge ' + color}><i className="dot"/>{label}</span>
}

function Overview({tasks,filtered}:{tasks:Task[]; filtered:boolean}) {
  const counts: Record<Verdict,number> = {accepted:0,rejected:0,pending:0,failed:0,cancelled:0}
  for (const task of tasks) counts[requirementVerdict(task)]++
  const rate = tasks.length ? Math.round(100*counts.accepted/tasks.length) : null
  return <div className="overview">
    <h3>需求验收汇总 <small>{filtered ? '筛选结果' : '全部需求'} · {tasks.length} 项</small></h3>
    {rate === null ? <Empty text={filtered ? '当前筛选范围内暂无需求' : '暂无需求可验收'}/> : <>
      <div className="result-summary">
        <div className="donut" style={{background:'conic-gradient(var(--brand) ' + rate + '%, #dfe9ed 0)'}}>
          <b>{rate}%</b>
        </div>
        <div><span>需求通过率</span><strong>{counts.accepted} / {tasks.length} 项需求已通过</strong></div>
      </div>
      {(Object.keys(counts) as Verdict[]).map(value=>
        <div key={value} className="verdict-count">
          <VerdictBadge value={value}/><strong>{counts[value]} 项</strong>
        </div>)}
      <p className="overview-note">每条需求只统计一次。选择需求可查看各子任务的最新验收结果。</p>
    </>}
  </div>
}

type OpenOrder = (row: Pick<OrderReport, 'task_id'|'task_item_id'|'box_id'|'order_id'>)=>void

function DeliveryList({tasks,tab,openOrder}:{tasks:Task[]; tab:number; openOrder:OpenOrder}) {
  const rows = tasks.flatMap(task=>deliveries(task).map(row=>({...row,task}))).filter(({order})=>{
    if (!tab) return true
    if (!order) return false
    return tab === 1 || order.has_exception || ['failed','rejected'].includes(deliveryVerdict(order))
  })
  return <>
    <h3>{['验收明细','最近交付','异常交付'][tab]} <small>{rows.length}</small></h3>
    {rows.map(({task,id,name,order})=>{
      const caption = [tab ? task.label || task.ref : '', name].filter(Boolean).join(' · ')
      const content = <>
        <span><strong>{caption}</strong><small>{order
          ? [order.display_name === name ? '' : order.display_name, dateTime(order.at)].filter(Boolean).join(' · ')
          : '暂无交付记录'}</small></span>
        <VerdictBadge value={deliveryVerdict(order)}/>
      </>
      return order ? <button className="delivery-row" key={order.order_id} onClick={()=>openOrder({
        task_id:task.task_id, task_item_id:order.task_item_id ?? undefined, box_id:order.box_id, order_id:order.order_id,
      })}>{content}<ChevronRight size={15}/></button> : <div className="delivery-row" key={id}>{content}</div>
    })}
    {!rows.length && <Empty text={tab===2 ? '暂无异常记录' : '暂无交付记录'}/>}
  </>
}

export default function Evaluation({tasks,filtered,task,item,box,order,loading,error,refresh,tab,onTab,openOrder,back}:{
  tasks:Task[]; filtered:boolean; task?:Task; item?:TaskItem; box?:Box; order?:OrderReport; loading:boolean; error?:string; refresh:()=>void
  tab:number; onTab:(tab:number)=>void; openOrder:OpenOrder; back:()=>void
}) {
  const detail = !!(order || item || loading || error)
  return <section className="panel evaluation" aria-label="业务需求验收">
    <div className="panel-head"><h2><ClipboardCheck/>业务需求验收</h2></div>
    <Tabs options={['验收结果','操作记录','异常记录']} current={tab} onChange={onTab}/>
    <div className="list-scroll report" key={[task?.task_id,item?.task_item_id,order?.order_id,tab].join('-')}>
      {detail && <button className="report-back" onClick={back}><ArrowLeft size={14}/>{task ? '返回需求验收' : '返回验收汇总'}</button>}
      {!detail && task && <div className="task-evaluation-summary">
        <div className="scope-title"><strong>{task.label || task.ref}</strong><VerdictBadge value={requirementVerdict(task)}/></div>
        <small>{taskStates[task.state][0]} · {task.boxes.length} 个需求交付流程 · {task.items.length} 个子任务</small>
      </div>}
      {!detail && (!task && !tab ? <Overview tasks={tasks} filtered={filtered}/>
        : <DeliveryList tasks={task ? [task] : tasks} tab={tab} openOrder={openOrder}/>)}
      {order && box && <div className="order-header"><div><strong>{boxName(box)}</strong><Badge {...order}/></div>
        <small title={order.order_id}>{item?.item_name || item?.item_key || '本次交付'} · {dateTime(order.created_at)}</small>
      </div>}
      {!order && item && !error && <div className="task-evaluation-summary">
        <div className="scope-title"><strong>{item.item_name || item.item_key}</strong><span className={'badge ' + (item.item_status === 'completed' ? 'good' : item.item_status === 'failed' ? 'bad' : 'info')}><i className="dot"/>{itemStateText(item.item_status)}</span></div>
        <small>子任务交付 · {box ? boxName(box) : item.beebox_id}</small>
        <p>{loading ? '正在读取验收结果' : '当前子任务暂无验收结果。'}</p>
      </div>}
      {loading && !item && !error && <Empty text="正在读取交付记录"/>}
      {error && <Empty error text={error}/>}
      {order && <>
        <Decision key={order.waiting_reason} order={order} refresh={refresh}/>
        {tab===0 ? <Results order={order}/> : tab===1 ? <Trace order={order}/> : <Exceptions order={order}/>}
        <details className="facts"><summary>交付详情</summary>
          <dl>{[['交付编号',order.order_id],['业务对象',order.subject_ref],['需求类型',order.intent],['发起来源',order.originator],
            ['执行状态',order.status],['验收结论',order.acceptance_status]].map(([key,val])=>
              <div key={key}><dt>{key}</dt><dd>{val || '—'}</dd></div>)}</dl></details>
      </>}
    </div>
  </section>
}
