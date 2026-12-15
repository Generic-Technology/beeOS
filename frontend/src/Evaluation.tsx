import { useState } from 'react'
import { ArrowUpRight, Check, CircleCheck, CircleMinus, CircleX, ClipboardCheck, FileBox, Plus, X } from 'lucide-react'
import { Badge, Empty, Tabs } from './Panels'
import { boxName, dateTime, tone, type Run, type Box } from './types'
import { json } from './data'

const terms:Record<string,string> = {
  no_hallucination:'原文一致性',
  contract_compliance:'契约合规性',source_coverage:'原文覆盖率',trace_integrity:'溯源完整性',
  requirement_coverage:'需求覆盖率', reference_integrity:'引用完整性', requirement_count:'需求数量',
  graph_fidelity:'关系图保真度',graph_integrity:'图完整性',content_fidelity:'内容保真度',
  document_integrity:'文档完整性', node_count:'节点数量', wms_binding:'仓储概念绑定',
}
const operators:Record<string,string> = {eq:'=',gte:'≥',gt:'>',lt:'<',lte:'≤',ne:'≠'}
function fmt(value:unknown) {
  if (value == null) return '—'
  if (typeof value === 'boolean') return value ? '是':'否'
  return typeof value === 'string' ? value : JSON.stringify(value)
}

function Decision({run, refresh}:{run:Run; refresh:()=>void}) {
  const [note,setNote] = useState('')
  const [pending,setPending] = useState(false)
  const [error,setError] = useState('')
  async function submit(decision:string) {
    setPending(true)
    try {
      await json('/api/runs/' + encodeURIComponent(run.task_run_id) + '/decision', {
        method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({decision,note}),
      })
      refresh()
    } catch(e) {
      setError(String(e))
      setPending(false)
    }
  }
  return <div className="decision">
    <h3>待人工判定</h3>
    <pre>{JSON.stringify(run.pending_external,null,2)}</pre>
    <textarea aria-label="判定意见" value={note} placeholder="判定意见" onChange={e=>setNote(e.target.value)}/>
    <div>
      <button disabled={pending} className="action" onClick={()=>submit('approve')}><Check size={16}/>放行</button>
      <button disabled={pending} className="secondary" onClick={()=>submit('reject')}><X size={16}/>拒绝</button>
    </div>
    {error && <p role="alert">{error}</p>}
  </div>
}

function Results({run}:{run:Run}) {
  const rules = run.acceptance_detail || []
  if (!rules.length && !run.acceptance_status && ['failed','partially_completed'].includes(run.status)) {
    return <><h3>履约中止 · 未进入验收</h3><p className="explain">{run.error_reason || run.error_kind || '未记录错误详情'}</p></>
  }
  const applicable = rules.filter(rule=>!rule.not_applicable && rule.outcome !== 'not_applicable')
  const passed = applicable.filter(rule=>rule.passed).length
  const rate = applicable.length ? Math.round(100*passed/applicable.length) : null
  return <>
    {rules.length > 0 && <div className="result-summary">
      <div className="donut" style={{background: 'conic-gradient(var(--brand) ' + (rate || 0) + '%, #dfe9ed 0)'}}>
        <b>{rate == null ? '—' : rate + '%'}</b>
      </div>
      <div><span>判据通过率</span><strong>{passed} / {applicable.length} 项通过</strong></div>
      <div><span>执行耗时</span><strong>{run.duration_ms == null ? '—' : run.duration_ms < 1000 ? run.duration_ms + ' ms' : (run.duration_ms / 1000).toFixed(2)+' s'}</strong></div>
    </div>}
    {run.human_decision && <p className="explain">人工{run.human_decision.decision === 'approve' ? '放行':'拒绝'} · {run.human_decision.decided_by} {run.human_decision.note}</p>}
    {run.rejection_class && <p className="explain">{run.rejection_class}</p>}
    {run.status === 'failed' && <p className="explain">{run.error_reason || run.error_kind}</p>}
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

function Trace({run}:{run:Run}) {
  const ops = run.op_trace ?? []
  return <>
    <h3>执行步骤 <small>{ops.length}</small></h3>
    {ops.map((op,i)=><div className="step" key={i}>
      <i className={'dot ' + tone(op.status)}/><div><strong>{op.op_id}</strong>
      <small>{op.started_at && dateTime(op.started_at,true)} {op.status}</small>
      {op.error && <p className="bad">{op.error}</p>}</div>
    </div>)}
    {!ops.length && <Empty text="本次履约没有操作轨迹"/>}
    <h3>插件记录</h3>
    {run.plugin_trace?.map((p,i)=><div className="step" key={i}>
      <div><strong>{p.plugin_id || p.extension_point}</strong><small>{p.op_id} {p.status} {p.calls != null && p.calls+' 次'}</small></div>
    </div>)}
    {!run.plugin_trace?.length && <p className="muted">{run.plugin_trace ? '无插件执行' : '未记录插件轨迹'}</p>}
  </>
}

function Exceptions({run}:{run:Run}) {
  const errors = run.op_trace?.filter(op=>op.error) ?? []
  if (!errors.length && !run.rejection_class && !run.error_kind && tone(run.status,run.acceptance_status)==='good' && !run.human_decision)
    return <Empty text="本次履约无异常记录"/>
  return <>
    <h3>履约异常</h3>
    <p className="explain">{run.rejection_class || run.error_kind || run.status}</p>
    {run.error_reason && <p>{run.error_reason}</p>}
    {errors.map((op,i)=><div key={i}><strong>{op.op_id}</strong><p>{op.error}</p></div>)}
    {run.policy_decision != null && <pre>{JSON.stringify(run.policy_decision,null,2)}</pre>}
    {run.human_decision && <pre>{JSON.stringify(run.human_decision,null,2)}</pre>}
  </>
}

export default function Evaluation({box,run,loading,error,refresh,openAsset,submit}:{
  box?:Box; run?:Run; loading:boolean; error?:string; refresh:()=>void; openAsset:()=>void; submit:()=>void
}) {
  const [tab,setTab] = useState(0)
  return <section className="panel evaluation" aria-label="任务履约评测">
    <div className="panel-head"><h2><ClipboardCheck/>任务履约评测</h2></div>
    <Tabs options={['评测结果','操作记录','异常记录']} current={tab} onChange={setTab}/>
    <div className="list-scroll report" key={run?.task_run_id + '-' + tab}>
      {box && <div className="run-header"><div><strong>{boxName(box)}</strong>{run && <Badge {...run}/>}</div>
        <small title={run?.task_run_id}>{box.meta.display_name} {run && '· ' + dateTime(run.created_at)}</small>
      </div>}
      {error && <Empty error text={error}/>}
      {run ? <>
        {run.status === 'waiting_external' && <Decision run={run} refresh={refresh}/>}
        {tab===0 ? <Results run={run}/> : tab===1 ? <Trace run={run}/> : <Exceptions run={run}/>}
        <details className="facts"><summary>履约详情</summary>
          <dl>{[['履约编号',run.task_run_id],['业务对象',run.subject_ref],['任务类型',run.intent],['发起来源',run.originator],
            ['执行状态',run.status],['验收结论',run.acceptance_status]].map(([key,val])=>
              <div key={key}><dt>{key}</dt><dd>{val || '—'}</dd></div>)}</dl></details>
      </> : !error && <Empty text={loading ? '正在读取履约记录' : '暂无履约记录'}/>}
    </div>
    {box && <div className="report-actions">
      {run?.artifact && <button className="secondary" onClick={openAsset}><FileBox size={16}/>查看履约资产<ArrowUpRight size={15}/></button>}
      <button className={run?.artifact ? 'tool' : 'secondary'} disabled={!box.task_entries.length}
        title={'提交至' + boxName(box)} onClick={submit}><Plus/>{!run?.artifact && '提交至' + boxName(box)}</button>
    </div>}
  </section>
}
