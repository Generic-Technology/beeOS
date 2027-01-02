import { useState } from 'react'
import { ArrowLeft, ChevronRight, Check, CircleCheck, CircleMinus, CircleX, ClipboardCheck, Copy, Download, TriangleAlert, X } from 'lucide-react'
import { Badge, Empty, itemStateText, taskStates } from './Panels'
import { boxName, dateTime, tone, type OrderReport, type Box, type Task, type TaskItem } from './types'
import { deliveries, deliveryVerdict, requirementVerdict, verdicts, type Verdict } from './acceptance'
import { api, post } from './api'
import { systemProfiles, systemTemplates } from './delivery'
import './delivery.css'

const terms:Record<string,string> = {
  ok:'本阶段交付成功',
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

function DeliveryOutcome({order}:{order:OrderReport}) {
  const [copy, setCopy] = useState('')
  const data = order.artifact
  if (order.artifact_view !== 'system_delivery' || !data || order.artifact_truncated) return null
  const { summary, project_id, stage, ok, scope, changed_files, attempts, archive_sha256 } = data
  const projectId = typeof project_id === 'string' ? project_id : ''
  const downloadable = order.can_download_package === true && stage === 'inspection' && ok === true &&
    typeof archive_sha256 === 'string' && archive_sha256.trim()
  const template = systemTemplates.find(([id]) => id === data.template)?.[1]
  const project = systemProfiles.find(p => p.id === data.profile)
  const profile = project && project.name + '（' + project.edition + '）'
  const files = Array.isArray(changed_files) ? changed_files.filter(f => typeof f === 'string') : []
  const checks = scope === 'basic_e2e' ? '端到端验证' : scope === 'template_build' ? '模板构建与契约测试' : ''
  async function copyId() {
    try {
      await navigator.clipboard.writeText(projectId)
      setCopy('已复制')
    } catch {
      setCopy('请手动复制工程编号')
    }
  }

  return <section className="delivery-outcome" aria-label="系统交付结果">
    <strong>系统交付结果</strong>
    {typeof summary === 'string' && <span>{summary}</span>}
    {(template || checks || typeof attempts === 'number') &&
      <small>{[template, profile, checks, typeof attempts === 'number' && '定制尝试 ' + attempts + ' 次'].filter(Boolean).join(' · ')}</small>}
    {files.length > 0 && <details>
      <summary>变更文件 · {files.length}</summary>
      {files.map((file,i) => <code key={i}>{file}</code>)}
    </details>}
    {projectId && <div>
      <div className="delivery-id">
        <small>工程编号</small>
        <small role="status">{copy}</small>
        <button type="button" aria-label="复制工程编号" onClick={copyId}>
          {copy === '已复制' ? <Check size={14}/> : <Copy size={14}/>}复制
        </button>
      </div>
      <code>{projectId}</code>
    </div>}
    {downloadable && <a className="secondary" href={api.order(order.order_id,'package') + '?download=1'}>
      <Download/>下载源码包
    </a>}
  </section>
}

function Results({order}:{order:OrderReport}) {
  const rules = order.acceptance_detail || []
  if (!rules.length && !order.acceptance_status && ['failed','partially_completed'].includes(order.status)) {
    return <h3>交付中止 · 未进入验收</h3>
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
  return <details>
    <summary><ChevronRight size={16}/>操作记录{ops.length > 0 && <small>{ops.length} 步</small>}</summary>
    <h3>执行步骤</h3>
    {ops.map((op,i)=><div className="step" key={i}>
      <i className={'dot ' + tone(op.status)}/><div><strong>{op.op_id}</strong>
      <small>{op.started_at && dateTime(op.started_at,true)} {op.status}</small>
      {(op.error || op.error_kind) && <p className="bad">{op.error || op.error_kind}</p>}</div>
    </div>)}
    {!ops.length && <Empty text="本次交付没有操作轨迹"/>}
    <h3>插件记录</h3>
    {order.plugin_trace?.map((p,i)=><div className="step" key={i}>
      <div><strong>{p.plugin_id || p.extension_point}</strong><small>{p.op_id} {p.status} {p.calls != null && p.calls+' 次'}</small></div>
    </div>)}
    {!order.plugin_trace?.length && <p className="muted">{order.plugin_trace ? '无插件执行' : '未记录插件轨迹'}</p>}
  </details>
}

function Exceptions({order}:{order:OrderReport}) {
  const verdict = deliveryVerdict(order)
  const failed = verdict === 'failed' || verdict === 'rejected'
  const errors = order.op_trace?.filter(op=>op.status === 'failed' || op.error || op.error_kind) ?? []
  // The report counts all failed attempts. The trace only keeps the latest attempt of each step.
  const count = order.exception_count || errors.length
  if (!failed && !count && !order.rejection_class && !order.error_kind && !order.error_reason) return null
  return <details className={'exceptions ' + (failed ? 'bad' : 'warn')} open={failed}>
    <summary><ChevronRight size={16}/><TriangleAlert size={15}/>异常记录{count > 0 && <small>{count} 次</small>}</summary>
    <div className="exception-info">
      {order.rejection_class && <strong>{order.rejection_class}</strong>}
      {order.error_kind && <strong>{order.error_kind}</strong>}
      {order.error_reason && <p>{order.error_reason}</p>}
      {errors.map((op,i)=>{
        const reason = op.error || op.error_kind || '执行失败'
        return <div key={i}><strong>{op.op_id}</strong>
          {reason !== order.error_reason && reason !== order.error_kind && <p>{reason}</p>}
        </div>
      })}
      {!order.rejection_class && !order.error_kind && !order.error_reason && !errors.length &&
        <p>{failed ? verdicts[verdict][0] + '，未记录具体原因' : '交付过程中曾出现异常，未记录具体原因'}</p>}
    </div>
  </details>
}

function VerdictBadge({value}:{value:Verdict}) {
  const [label,color] = verdicts[value]
  return <span className={'badge ' + color}><i className="dot"/>{label}</span>
}

function Overview({tasks,filtered,onVerdict}:{tasks:Task[]; filtered:boolean; onVerdict:(value:Verdict)=>void}) {
  const counts: Record<Verdict,number> = {accepted:0,pending:0,rejected:0,failed:0,cancelled:0}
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
        <button key={value} className="verdict-count" disabled={!counts[value]} onClick={()=>onVerdict(value)}>
          <VerdictBadge value={value}/><strong>{counts[value]} 项</strong><ChevronRight size={15}/>
        </button>)}
      <p className="overview-note">每条需求只统计一次。点击状态查看对应需求。</p>
    </>}
  </div>
}

function RequirementList({tasks,verdict,openTask}:{tasks:Task[]; verdict:Verdict; openTask:(task:Task)=>void}) {
  const matches = tasks.filter(task=>requirementVerdict(task)===verdict)
  return <>
    <h3>{verdicts[verdict][0]}的需求 <small>{matches.length} 项</small></h3>
    {matches.map(task=><button key={task.task_id} className="delivery-row" onClick={()=>openTask(task)}>
      <span><strong>{task.label || task.ref}</strong>
        <small>{[task.label && task.label !== task.ref && task.ref, dateTime(task.at)].filter(Boolean).join(' · ')}</small>
      </span>
      <ChevronRight size={15}/>
    </button>)}
    {!matches.length && <Empty text="当前筛选范围内暂无匹配需求"/>}
  </>
}

type OpenOrder = (row: Pick<OrderReport, 'task_id'|'task_item_id'|'box_id'|'order_id'>)=>void

function DeliveryList({task,openOrder}:{task:Task; openOrder:OpenOrder}) {
  const rows = deliveries(task)
  return <>
    <div className="task-evaluation-summary">
      <div className="scope-title"><strong>{task.label || task.ref}</strong><VerdictBadge value={requirementVerdict(task)}/></div>
      <small>{taskStates[task.state][0]} · {task.boxes.length} 个需求交付流程 · {task.items.length} 个子任务</small>
    </div>
    <h3>验收明细 <small>{rows.length}</small></h3>
    {rows.map(({id,name,order})=>{
      const verdict = deliveryVerdict(order)
      const content = <>
        <span><strong>{name}</strong><small>{order
          ? [order.display_name === name ? '' : order.display_name, dateTime(order.at)].filter(Boolean).join(' · ')
          : '暂无交付记录'}</small>
          {order?.has_exception && verdict==='accepted' && <small className="warn">曾有异常</small>}
        </span>
        <VerdictBadge value={verdict}/>
      </>
      return order ? <button className="delivery-row" key={order.order_id} onClick={()=>openOrder({
        task_id:task.task_id, task_item_id:order.task_item_id ?? undefined, box_id:order.box_id, order_id:order.order_id,
      })}>{content}<ChevronRight size={15}/></button> : <div className="delivery-row" key={id}>{content}</div>
    })}
    {!rows.length && <Empty text="暂无交付记录"/>}
  </>
}

export default function Evaluation({tasks,filtered,task,item,box,order,loading,error,refresh,verdict,onVerdict,openTask,openOrder}:{
  tasks:Task[]; filtered:boolean; task?:Task; item?:TaskItem; box?:Box; order?:OrderReport; loading:boolean; error?:string; refresh:()=>void
  verdict?:Verdict; onVerdict:(value?:Verdict)=>void; openTask:(task?:Task)=>void; openOrder:OpenOrder
}) {
  const detail = !!(order || item || loading || error)
  const backLabel = detail && task ? '返回需求验收' : (detail || task) && verdict ? '返回需求列表' : '返回验收汇总'
  function back() {
    if (detail) openTask(task)
    else if (task) openTask()
    else onVerdict()
  }
  return <section className="panel evaluation" aria-label="业务需求验收">
    <div className="panel-head"><h2><ClipboardCheck/>业务需求验收</h2></div>
    <div className="list-scroll report" key={[task?.task_id,item?.task_item_id,order?.order_id,verdict].join('-')}>
      {(detail || task || verdict) && <button className="report-back" onClick={back}><ArrowLeft size={14}/>{backLabel}</button>}
      {!detail && (task ? <DeliveryList task={task} openOrder={openOrder}/>
        : verdict ? <RequirementList tasks={tasks} verdict={verdict} openTask={openTask}/>
        : <Overview tasks={tasks} filtered={filtered} onVerdict={onVerdict}/>)}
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
        <DeliveryOutcome order={order}/>
        <Results order={order}/>
        <div className="order-records">
          <details className="facts"><summary><ChevronRight size={16}/>交付详情</summary>
            <dl>{[['交付编号',order.order_id],['业务对象',order.subject_ref],['需求类型',order.intent],['发起来源',order.originator],
              ['执行状态',order.status],['验收结论',order.acceptance_status]].map(([key,val])=>
                <div key={key}><dt>{key}</dt><dd>{val || '—'}</dd></div>)}</dl>
            {order.policy_decision != null && <><h3>策略判定</h3><pre>{JSON.stringify(order.policy_decision,null,2)}</pre></>}
            {order.human_decision && <><h3>人工判定</h3><pre>{JSON.stringify(order.human_decision,null,2)}</pre></>}
          </details>
          <Trace order={order}/>
          <Exceptions order={order}/>
        </div>
      </>}
    </div>
  </section>
}
