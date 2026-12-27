import { useState } from 'react'
import { ArrowUpRight, Check, CircleCheck, CircleMinus, CircleX, ClipboardCheck, FileBox, Plus, X } from 'lucide-react'
import { Badge, Empty, Tabs } from './Panels'
import { boxName, dateTime, tone, type OrderReport, type Box, type Task, type TaskItem } from './types'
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
    <h3>{version ? '待确认履约版本' : decision ? '待人工判定' : '待执行'}</h3>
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
    return <><h3>履约中止 · 未进入验收</h3><p className="explain">{order.error_reason || order.error_kind || '未记录错误详情'}</p></>
  }
  const { applicable, passed } = order.acceptance_summary ?? { applicable: 0, passed: 0 }
  const rate = applicable ? Math.round(100*passed/applicable) : null
  return <>
    {order.acceptance_summary && rules.length > 0 && <div className="result-summary">
      <div className="donut" style={{background: 'conic-gradient(var(--brand) ' + (rate || 0) + '%, #dfe9ed 0)'}}>
        <b>{rate == null ? '—' : rate + '%'}</b>
      </div>
      <div><span>判据通过率</span><strong>{passed} / {applicable} 项通过</strong></div>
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
    {!rules.length && <Empty text="本次履约没有判据明细"/>}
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
    {!ops.length && <Empty text="本次履约没有操作轨迹"/>}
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
    return <Empty text="本次履约无异常记录"/>
  return <>
    <h3>履约异常</h3>
    <p className="explain">{order.rejection_class || order.error_kind || order.status}</p>
    {order.error_reason && <p>{order.error_reason}</p>}
    {errors.map((op,i)=><div key={i}><strong>{op.op_id}</strong><p>{op.error}</p></div>)}
    {order.policy_decision != null && <pre>{JSON.stringify(order.policy_decision,null,2)}</pre>}
    {order.human_decision && <pre>{JSON.stringify(order.human_decision,null,2)}</pre>}
  </>
}

export default function Evaluation({task,item,box,order,loading,error,refresh,openAsset,submit}:{
  task?:Task; item?:TaskItem; box?:Box; order?:OrderReport; loading:boolean; error?:string; refresh:()=>void; openAsset:()=>void; submit?:()=>void
}) {
  const [tab,setTab] = useState(0)
  return <section className="panel evaluation" aria-label="任务履约评测">
    <div className="panel-head"><h2><ClipboardCheck/>任务履约评测</h2></div>
    <Tabs options={['评测结果','操作记录','异常记录']} current={tab} onChange={setTab}/>
    <div className="list-scroll report" key={order?.order_id + '-' + tab}>
      {box && (!task || item || order) && <div className="order-header"><div><strong>{boxName(box)}</strong>{order && <Badge {...order}/>}</div>
        <small title={order?.order_id}>{box.meta.display_name} {order && '· ' + dateTime(order.created_at)}</small>
      </div>}
      {!order && task && !item && !error && <div className="task-evaluation-summary">
        <div className="scope-title"><strong>{task.label || task.ref}</strong><span className={'badge ' + (task.state === 'done' ? 'good' : task.state === 'failed' ? 'bad' : 'info')}><i className="dot"/>{({done:'已完成',failed:'已失败',cancelled:'已取消',waiting:'等待处理',in_progress:'履约中'} as Record<string,string>)[task.state]}</span></div>
        <small>任务整体 · {task.boxes.length} 个 BeeBox · {task.items.length} 个子任务</small>
        <p>这里展示任务整体的履约概览。选择左侧的子任务后，可查看对应履约单的详细评测。</p>
      </div>}
      {!order && task && item && !error && <div className="task-evaluation-summary">
        <div className="scope-title"><strong>{item.item_name || item.item_key}</strong><span className={'badge ' + (item.item_status === 'completed' ? 'good' : item.item_status === 'failed' ? 'bad' : 'info')}><i className="dot"/>{item.item_status === 'completed' ? '已完成' : item.item_status === 'failed' ? '已失败' : item.item_status || '未开始'}</span></div>
        <small>子任务履约 · {box ? boxName(box) : item.beebox_id}</small>
        <p>{loading ? '正在读取履约评测' : '当前子任务暂无可用的履约评测。'}</p>
      </div>}
      {error && <Empty error text={error}/>}
      {order ? <>
        <Decision key={order.waiting_reason} order={order} refresh={refresh}/>
        {tab===0 ? <Results order={order}/> : tab===1 ? <Trace order={order}/> : <Exceptions order={order}/>}
        <details className="facts"><summary>履约详情</summary>
          <dl>{[['履约编号',order.order_id],['业务对象',order.subject_ref],['任务类型',order.intent],['发起来源',order.originator],
            ['执行状态',order.status],['验收结论',order.acceptance_status]].map(([key,val])=>
              <div key={key}><dt>{key}</dt><dd>{val || '—'}</dd></div>)}</dl></details>
      </> : !error && !task && <Empty text={loading ? '正在读取履约记录' : '暂无履约记录'}/>}
    </div>
    {box && <div className="report-actions">
      {order?.artifact && <button className="secondary" onClick={openAsset}><FileBox size={16}/>查看企业资产<ArrowUpRight size={15}/></button>}
      {submit && <button className={order?.artifact ? 'tool' : 'secondary'} disabled={!box.task_entries.length}
        title={'提交至' + boxName(box)} onClick={submit}><Plus/>{!order?.artifact && '提交至' + boxName(box)}</button>}
    </div>}
  </section>
}
