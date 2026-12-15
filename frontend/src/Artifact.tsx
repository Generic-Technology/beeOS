import { useEffect, useRef, useState } from 'react'
import { ArrowRight, Check, Copy, Download, FileText, X } from 'lucide-react'
import { boxName, stateText, type Box, type Run } from './types'
import './artifact.css'

interface Props {
  run: Run
  box: Box
  boxes: Box[]
  onClose: () => void
  onRelay: (boxId: string, taskType: string, handoff: Record<string, string>) => void
}

type Payload = Record<string, unknown>

function isObject(value: unknown): value is Payload {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function rows(value: unknown): Payload[] {
  return Array.isArray(value) ? value.filter(isObject) : []
}

function text(value: unknown, empty = ''): string {
  if (value == null || value === '') return empty
  if (Array.isArray(value)) return value.map(item => text(item)).join('、')
  return isObject(value) ? JSON.stringify(value) : String(value)
}

function Receipt({ data }: { data: Payload }) {
  const items = rows(data.items)
  const discounts = items.some(item => text(item.discount_rate))
  const amounts = [
    ['小计', data.subtotal], ['税额', data.tax],
    [data.included_discount ? '优惠（已包含）' : '优惠', data.discount], ['实付', data.total],
  ] as const
  return <>
    <h3>{text(data.merchant_name, '小票明细')}</h3>
    <p>{[data.receipt_no, data.receipt_date, data.receipt_time, data.payment_method].filter(Boolean).join(' · ')}</p>
    {text(data.low_confidence_fields) && <p className="art-warning">待核对字段　{text(data.low_confidence_fields)}</p>}
    <div className="art-scroll"><table className="art-receipt">
      <thead><tr><th>#</th><th>商品</th><th>数量</th><th>单价</th>{discounts && <th>折扣</th>}<th>金额</th></tr></thead>
      <tbody>{items.map((item, i) => <tr key={i}>
        <td>{text(item.line_no, String(i + 1))}</td><td>{text(item.name, '未识别')}</td>
        <td>{text(item.qty)}</td><td>{text(item.unit_price)}</td>
        {discounts && <td>{text(item.discount_rate) && text(item.discount_rate) + '折'}</td>}
        <td>{text(item.amount)}</td>
      </tr>)}</tbody>
    </table></div>
    {!items.length && <p>未识别到商品明细</p>}
    <dl className="art-amounts">{amounts.map(([label, value]) =>
      <div key={label}><dt>{label}</dt><dd>{typeof value === 'number' ? value.toFixed(2) : text(value, '未识别')}</dd></div>)}
    </dl>
  </>
}

function MathReview({ data }: { data: Payload }) {
  const questions = rows(data.wrong_questions)
  const plan = rows(data.training_plan)
  return <>
    <h3>{text(data.activity, '数学练习')}</h3>
    <p>{[data.observed_at, data.evidence].filter(Boolean).join(' · ')}</p>
    <p>{typeof data.mastery === 'number' ? '得分率 ' + Number((data.mastery * 100).toFixed(2)) + '%' : '没有得分率'}　{text(data.error_types)}</p>
    {text(data.missing_fields) && <p className="art-warning">未获取字段　{text(data.missing_fields)}</p>}
    <h4>错题清单 · {questions.length}</h4>
    {questions.length ? <div className="art-scroll"><table>
      <thead><tr><th>#</th><th>题目</th><th>作答</th><th>正确答案</th><th>错因</th></tr></thead>
      <tbody>{questions.map((q, i) => <tr key={i}>
        <td>{text(q.no, String(i + 1))}</td><td>{text(q.question)}</td><td>{text(q.student_answer, '空白')}</td>
        <td>{text(q.correct_answer)}{q.answer_source === '模型推算' && <small>模型推算</small>}</td>
        <td>{text(q.error_type)}<small>{text(q.error_note)}</small></td>
      </tr>)}</tbody>
    </table></div> : <p>本次未读出错题。</p>}
    <h4>训练方案</h4>
    <p>{text(data.training_summary, plan.length ? '' : '本次暂无训练方案。')}</p>
    {plan.map((p, i) => <section key={i}>
      <strong>{text(p.focus || p.error_type)} {text(p.minutes) && ' · ' + text(p.minutes) + ' 分钟'}</strong>
      <p>{text(p.how)}</p>
      {Array.isArray(p.drills) && <ul>{p.drills.map((d, n) => <li key={n}>{text(d)}</li>)}</ul>}
    </section>)}
  </>
}

function Requirements({ data }: { data: Payload }) {
  const nodes = rows(data.nodes)
  const edges = rows(data.edges)
  const doc = isObject(data.document) ? data.document : {}
  const items = rows(doc.items)
  const matrix = rows(doc.trace_matrix)
  return <>
    <h3>{text(doc.title || data.business_goal, '需求文档')}</h3>
    {doc.title && doc.title !== data.business_goal ? <p>{text(data.business_goal)}</p> : null}
    <h4>流程节点 · {nodes.length}</h4>
    {nodes.map((node, i) => <section key={i}>
      <strong>{text(node.node_id, String(i + 1))}　{text(node.action)}</strong>
      <small>{text(node.trace_to)}</small>
      {text(node.guard) && <p>{text(node.guard)}</p>}
      {(['reads', 'writes', 'measures'] as const).map(key => text(node[key]) &&
        <p key={key}>{{ reads: '读入', writes: '产出', measures: '度量' }[key]}　{text(node[key])}</p>)}
      {edges.filter(edge => edge.from === node.node_id).map((edge, n) =>
        <p key={n}>→ {text(edge.to)}　{text(edge.guard)}</p>)}
    </section>)}
    {!!items.length && <details open>
      <summary>需求条目 · {items.length}</summary>
      {items.map((item, i) => <section key={i}>
        <small>{[item.doc_id, item.item_type, item.flow_position, item.priority].filter(Boolean).join(' · ')}</small>
        <strong>{text(item.description)}</strong>
        <blockquote>{text(item.source_quote, '暂无原文引用')}</blockquote>
        <p>验收标准　{text(item.acceptance_criteria, '无')}</p>
      </section>)}
    </details>}
    {!!matrix.length && <details>
      <summary>原文追溯矩阵 · {matrix.length}</summary>
      <div className="art-scroll"><table>
        <thead><tr><th>原文句</th><th>内容</th><th>角色</th><th>关联条目</th><th>状态</th></tr></thead>
        <tbody>{matrix.map((row, i) => <tr key={i}>
          <td>{text(row.sentence_id)}</td><td>{text(row.text)}</td><td>{text(row.role)}</td>
          <td>{text(row.claimed_by)}</td><td>{text(row.status)}</td>
        </tr>)}</tbody>
      </table></div>
    </details>}
  </>
}

function Design({ data }: { data: Payload }) {
  const design = data.design_elements || data.model_elements
  if (!isObject(design)) return <pre>{JSON.stringify(data, null, 2)}</pre>
  const groups = { entities: '实体', specifications: '规范', domain_services: '领域服务', domain_events: '领域事件', domain_metrics: '领域指标' }
  return <>
    <h3>{text(data.business_goal, '领域设计')}</h3>
    {Object.entries(groups).map(([key, label]) => {
      const elements = rows(design[key])
      return elements.length ? <details open key={key}>
        <summary>{label} · {elements.length}</summary>
        {elements.map((el, i) => <section key={i}>
          <strong>{text(el.name || el.entity_id || el.rule_id || el.process_id || el.metric_id)}</strong>
          <small>{text(el.trace_to)}</small>
        </section>)}
      </details> : null
    })}
  </>
}

const views: Record<string, typeof Receipt> = {
  receipt: Receipt, math_review: MathReview, flow_graph: Requirements, ddd_design: Design,
}

function Handoff({ run, box, boxes, onRelay }: Omit<Props, 'onClose'>) {
  const [choice, setChoice] = useState('')
  const targets = box.box_context.handoffs.flatMap(({ id }) => {
    const target = boxes.find(candidate => candidate.box_id === id)
    if (!target) return []
    return target.task_entries.flatMap(entry => {
      const refs = entry.fields.filter(f => f.type.startsWith('ref:'))
      // The destination's local schema may have a different ID. Never guess between multiple fields.
      return refs.map(field => ({
        id, task: entry.task_type, field: field.name,
        label: [boxName(target), target.task_entries.length > 1 && entry.task_type, refs.length > 1 && field.name].filter(Boolean).join(' · '),
      }))
    })
  })
  if (!targets.length || !run.artifact || run.artifact_truncated || run.artifact._truncated) return null
  if (run.acceptance_status !== 'accepted' || run.status !== 'completed') {
    return <footer>尚未通过验收，无法交接下游</footer>
  }
  const selected = targets.length === 1 ? targets[0] : choice ? targets[Number(choice)] : null
  return <footer>
    <select aria-label="下游任务与字段" value={targets.length === 1 ? '0' : choice} onChange={e => setChoice(e.target.value)}>
      {targets.length > 1 && <option value="">选择下游任务与字段</option>}
      {targets.map((target, index) => <option key={index} value={index}>{target.label}</option>)}
    </select>
    <button type="button" disabled={!selected} onClick={() => selected &&
      onRelay(selected.id, selected.task, { [selected.field]: run.task_run_id })}>
      交接下游 <ArrowRight size={15} />
    </button>
  </footer>
}

export default function Artifact({ run, box, boxes, onClose, onRelay }: Props) {
  const dialog = useRef<HTMLDialogElement>(null)
  const [view, setView] = useState(run.artifact_view ?? '')
  const [raw, setRaw] = useState(false)
  const [copy, setCopy] = useState('')
  const data = run.artifact
  const truncated = run.artifact_truncated || data?._truncated === true
  const Preview = Object.hasOwn(views, view) ? views[view] : undefined
  const json = JSON.stringify(data, null, 2)

  useEffect(() => {
    const el = dialog.current!
    el.showModal()
    return () => el.close()
  }, [])

  useEffect(() => {
    if (run.artifact_view) return
    const controller = new AbortController()
    fetch('/api/boxes/' + encodeURIComponent(box.box_id), { signal: controller.signal })
      .then(response => response.json())
      .then(manifest => setView(manifest.produces?.view || 'generic'))
      .catch(() => { if (!controller.signal.aborted) setView('generic') })
    return () => controller.abort()
  }, [box.box_id, run.artifact_view])

  async function copyJson() {
    try {
      await navigator.clipboard.writeText(json)
      setCopy('已复制')
    } catch {
      setRaw(true)
      setCopy('无法访问剪贴板')
    }
  }

  function download() {
    const url = URL.createObjectURL(new Blob([json], { type: 'application/json' }))
    const link = document.createElement('a')
    link.href = url
    link.download = box.box_id + '-' + run.task_run_id + '.json'
    link.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  }

  return <dialog className="bee-artifact" ref={dialog} aria-labelledby="artifact-title"
    onCancel={e => { e.preventDefault(); onClose() }}>
    <header>
      <FileText size={18} />
      <h2 id="artifact-title">{boxName(box)} · 资产详情</h2>
      <button type="button" aria-label="关闭" title="关闭" onClick={onClose}><X size={18} /></button>
    </header>
    <div className="art-meta">
      <span>{stateText(run.status, run.acceptance_status)} · {box.box_context.produces.type}</span>
      <small>{run.task_run_id}</small>
    </div>
    {data && !truncated && <div className="art-tools">
      {Preview && <button type="button" aria-pressed={!raw} onClick={() => setRaw(false)}>预览</button>}
      <button type="button" aria-pressed={raw || !Preview} onClick={() => setRaw(true)}>JSON</button>
      <span role="status">{copy}</span>
      <button type="button" aria-label="复制 JSON" title="复制 JSON" onClick={copyJson}>{copy === '已复制' ? <Check size={16} /> : <Copy size={16} />}</button>
      <button type="button" aria-label="下载 JSON" title="下载 JSON" onClick={download}><Download size={16} /></button>
    </div>}
    <div className="art-body" key={raw ? 'raw' : view}>
      {run.rejection_class && <p className="art-warning">拒绝原因　{run.rejection_class}</p>}
      {truncated ? <p className="art-warning">产物已超出存储上限，记录不完整，无法下载或交接。</p>
        : !data ? <p>本次履约没有保存产物。</p>
        : raw || !Preview ? <pre>{json}</pre>
        : <>{text(data._extractor_note) && <p className="art-warning">{text(data._extractor_note)}</p>}<Preview data={data} /></>}
    </div>
    <Handoff run={run} box={box} boxes={boxes} onRelay={onRelay} />
  </dialog>
}
