import { useEffect, useRef, useState } from 'react'
import { createRoot } from 'react-dom/client'
import { Box, Boxes, CircleAlert, CircleCheck, CircleHelp, Search } from 'lucide-react'
import AppHeader from './AppHeader'
import { useResource } from './data'
import { Empty, Tabs } from './Panels'
import './style.css'
import './workshop.css'

const states = {
  fail: { rank: 0, box: '体检有问题', check: '已验 · 有问题', icon: CircleAlert },
  unknown: { rank: 1, box: '部分没验到', check: '没验到', icon: CircleHelp },
  pass: { rank: 2, box: '体检通过', check: '已验 · 通过', icon: CircleCheck },
}
type Verdict = keyof typeof states
type Inspection = {
  box_id: string
  display_name: string
  version: number
  description: string
  value_stream: string
  fulfillment_scope: string
  maturity: string
  health: {
    verdict: Verdict
    checks: { id: string; title: string; why: string; status: Verdict; detail: string }[]
  }
  acceptance: { metric: string; op: string; expected: unknown }[]
  exceptions: { condition: string; action: string; reason: string }[]
  metrics: { name: string; definition: string; actual: number | null; target: number; unit: string; sample_size: number }[]
  handoffs: string[]
  feedback: string[]
  archive: string[]
  tasks: { type: string }[]
  beelines: { id: string; version: number; ops: { id: string; leaves_artifact: boolean }[] }[]
}

type Catalog = {
  counts: { boxes: number; failed: number; unknown: number; passed: number }
  boxes: Inspection[]
}

function Status({ value, check = false }: { value: Verdict; check?: boolean }) {
  const { icon: Icon, ...text } = states[value]
  return <span className={'health-state ' + value}>
    <Icon size={15}/>{check ? text.check : text.box}
  </span>
}

// Only two inline marks are supported. All declaration text stays escaped by React.
function inline(text: string) {
  return text.split(/(\*\*[^*]+\*\*|`[^`]+`)/g).map((part, i) => {
    if (i % 2 === 0) return part
    return part.startsWith('`')
      ? <code key={i}>{part.slice(1, -1)}</code>
      : <strong key={i}>{part.slice(2, -2)}</strong>
  })
}

function Directory({ boxes, counts, current, choose }: Catalog & {
  current: string; choose: (id: string) => void
}) {
  const [query, setQuery] = useState('')
  const list = useRef<HTMLDivElement>(null)
  const previous = useRef(current)
  const search = query.trim().toLowerCase()
  const matches = boxes.filter(b =>
    [b.display_name, b.box_id, b.fulfillment_scope].some(text => text.toLowerCase().includes(search)))
  const issues = boxes.filter(b => b.health.verdict !== 'pass')

  useEffect(() => {
    const active = list.current?.querySelector('[aria-pressed="true"]')
    // A browser history entry can point outside the current search.
    if (previous.current !== current && !active) setQuery('')
    previous.current = current
    active?.scrollIntoView({ block: 'nearest' })
  }, [current, search])

  return <aside className="panel directory" aria-label="盒子目录">
    <div className="panel-head">
      <h2><Boxes/>BeeBox 目录 <small>{counts.boxes}</small></h2>
      <div className="catalog-counts">
        <span><i className="dot good"/>通过 <b>{counts.passed}</b></span>
        <span><i className="dot bad"/>有问题 <b>{counts.failed}</b></span>
        <span><i className="dot warn"/>没验到 <b>{counts.unknown}</b></span>
      </div>
    </div>
    <div className="search-row">
      <label><Search size={16}/><input type="search" aria-label="搜索盒子" placeholder="搜索名称、ID 或协作边界"
        value={query} onChange={e => setQuery(e.target.value)}/></label>
    </div>
    <div className="box-list list-scroll" ref={list}>
      {matches.map(box => <button key={box.box_id} aria-pressed={current === box.box_id}
        onClick={() => choose(box.box_id)}>
        <span>{box.display_name}<small>{box.fulfillment_scope || box.value_stream || box.box_id}</small></span>
        <Status value={box.health.verdict}/>
      </button>)}
      {!matches.length && <Empty text="没有匹配的盒子"/>}
    </div>
    <div className="mobile-picker">
      <select id="box-picker" aria-label="选择盒子" value={current} onChange={e => choose(e.target.value)}>
        {boxes.map(b => <option key={b.box_id} value={b.box_id}>{b.display_name} · {states[b.health.verdict].box}</option>)}
      </select>
      {issues.length > 0 && <div className="issue-list">{issues.map(b =>
        <button key={b.box_id} onClick={() => choose(b.box_id)}>
          {b.display_name}<Status value={b.health.verdict}/>
        </button>)}</div>}
    </div>
  </aside>
}

function Table({ title, headers, rows, empty }: {
  title: string; headers: string[]; rows: string[][]; empty: string
}) {
  return <section className="inspection-table">
    <h3>{title}</h3>
    {rows.length ? <table aria-label={title}>
      <thead><tr>{headers.map(h => <th key={h} scope="col">{h}</th>)}</tr></thead>
      <tbody>{rows.map((row, i) => <tr key={i}>
        {row.map((cell, j) => <td key={headers[j]} data-label={headers[j]}><span>{inline(cell)}</span></td>)}
      </tr>)}</tbody>
    </table> : <p className="muted">{empty}</p>}
  </section>
}

function Wiring({ box }: { box: Inspection }) {
  const connections = [
    ['接收任务', box.tasks.map(t => t.type).join('、')],
    ['交给', box.handoffs.join('、')],
    ['反馈给', box.feedback.join('、')],
    ['产物进档案', box.archive.join('、')],
  ].filter(([, value]) => value)
  return <>
    <Table title="接线" headers={['关系', '任务类型 / 目标盒子']} rows={connections} empty="没有声明接线"/>
    {box.beelines.map(path => <Table key={path.id} title={'作业路线 · ' + path.id + ' v' + path.version}
      headers={['步骤', '操作', '保留产物']} empty="没有声明操作"
      rows={path.ops.map((op, i) => [String(i + 1), op.id, op.leaves_artifact ? '是' : '否'])}/>)}
  </>
}

function Report({ box }: { box: Inspection }) {
  const [tab, setTab] = useState(0)
  const body = useRef<HTMLDivElement>(null)
  function selectTab(index: number) {
    const panel = body.current
    const tabs = panel?.previousElementSibling
    if (panel && tabs && panel.getBoundingClientRect().top < tabs.getBoundingClientRect().bottom) {
      panel.scrollIntoView({ block: 'start' })
    }
    setTab(index)
  }
  return <article className="panel inspection" aria-label="体检报告">
    <div className="inspection-head">
      <div className="box-identity">
        <div className="box-symbol"><Box size={25}/></div>
        <div><h2>{box.display_name}</h2><small>{box.box_id} · v{box.version}</small></div>
        <Status value={box.health.verdict}/>
      </div>
      <div className="box-attributes">
        {box.value_stream && <span>价值流 · {box.value_stream}</span>}
        {box.fulfillment_scope && box.fulfillment_scope !== box.value_stream &&
          <span>协作边界 · {box.fulfillment_scope}</span>}
        <span>{box.maturity === 'skeleton' ? '未实现' : '已实现'}</span>
      </div>
      {box.description && <p>{inline(box.description)}</p>}
    </div>
    <Tabs options={['体检结论', '判据与例外', '指标', '接线']} current={tab} onChange={selectTab}/>
    <div className="inspection-body" role="tabpanel" key={tab} ref={body}>
      {tab === 0 && box.health.checks.map(c =>
        <section className="health-check" key={c.id}>
          <h3>{c.title}</h3><Status value={c.status} check/>
          <p>{inline(c.why)}</p>
          {c.detail && <p className="check-detail">{inline(c.detail)}</p>}
        </section>)}
      {tab === 1 && <>
        <Table title="判据（合同）" headers={['量', '比较', '期望']} empty="没有声明判据"
          rows={box.acceptance.map(a => [a.metric, a.op, JSON.stringify(a.expected)])}/>
        <Table title="例外条款" headers={['条件', '动作', '为什么']} empty="没有声明例外"
          rows={box.exceptions.map(e => [e.condition, e.action, e.reason || '—'])}/>
      </>}
      {tab === 2 && <Table title="指标" headers={['指标', '定义', '实测', '目标', '样本']} empty="没有声明指标"
        rows={box.metrics.map(m => {
          const suffix = m.unit === 'pct' ? '%' : m.unit ? ' ' + m.unit : ''
          return [m.name, m.definition, m.actual == null ? '没测到' : m.actual + suffix,
            m.target + suffix, m.sample_size + ' 次']
        })}/>}
      {tab === 3 && <Wiring box={box}/>}
    </div>
  </article>
}

function requestedBox() {
  return new URLSearchParams(location.search).get('box')
}

function boxUrl(id: string) {
  const url = new URL(location.href)
  url.searchParams.set('box', id)
  return url
}

function Workshop({ data }: { data: Catalog }) {
  const [requested, setRequested] = useState(requestedBox)
  const boxes = [...data.boxes].sort((a, b) => states[a.health.verdict].rank - states[b.health.verdict].rank)
  const selected = boxes.find(b => b.box_id === requested) ?? boxes[0]
  const current = selected?.box_id

  useEffect(() => {
    const pop = () => setRequested(requestedBox())
    window.addEventListener('popstate', pop)
    return () => window.removeEventListener('popstate', pop)
  }, [])

  // Normalize absent or stale deep links without adding a history entry.
  useEffect(() => {
    if (current && current !== requested) {
      history.replaceState(null, '', boxUrl(current))
      setRequested(current)
    }
  }, [current, requested])

  function choose(id: string) {
    if (id === current) return
    history.pushState(null, '', boxUrl(id))
    setRequested(id)
  }

  if (!selected) return <Empty text="目录里一只盒子都没有。"/>
  return <main className="workshop-layout">
    <Directory boxes={boxes} counts={data.counts} current={selected.box_id} choose={choose}/>
    <Report key={selected.box_id} box={selected}/>
  </main>
}

function App() {
  const [refresh, setRefresh] = useState(0)
  const { data, error, at } = useResource<Catalog>('/api/workshop', refresh)
  const reload = () => setRefresh(n => n + 1)
  return <>
    <AppHeader workshop error={error} at={at} refresh={refresh} reload={reload}/>
    {error && <div className="workshop-error" role="alert">
      {data && '当前显示上次同步的结果。'}{error}
      <button className="secondary" onClick={reload}>重试</button>
    </div>}
    {data ? <Workshop data={data}/> : !error && <Empty text="正在载入体检台"/>}
  </>
}

createRoot(document.getElementById('root')!).render(<App/>)
