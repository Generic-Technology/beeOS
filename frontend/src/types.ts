export type TaskEntry = {
  task_type: string
  trigger: string
  sample_payload: Record<string, unknown>
  beeline_ops: string[]
  payload_kind: string
  accepts_free_text: boolean
  media_fields: {name: string; accept: string[]}[]
  fields: {
    name: string
    type: string
    required: boolean
    description: string
    media?: string | null
    values?: string[] | null
    item_type?: string | null
  }[]
}

type State = { status: string; acceptance_status: string | null }

export type TaskBox = State & {
  box_id: string
  task_run_id: string
  display_name: string
  at: string
  runs: number
}

export type Task = {
  ref: string
  kind: string
  label: string
  at: string
  state: string
  boxes: TaskBox[]
}

export type Box = {
  box_id: string
  meta: {display_name: string; role: string; value_stream: string}
  task_entries: TaskEntry[]
  box_context: {
    handoffs: {id: string; name: string}[]
    produces: {type: string; result_schema: string; fields: string[]}
    metrics: {name: string; value: unknown; unit?: string}[]
  }
  task_run: Omit<TaskBox, 'display_name'|'box_id'> | null
  last_run_at: string | null
  last_run_id: string | null
  last_run_status: string | null
  last_run_state: string | null
  total: number
  acceptance_rate: string
}

export type ScopeLayout = {
  scope: string
  layout: string
  reason: string
  shape: string
  center: string | null
  boxes: string[]
  ring: string[]
  handoffs: [string, string][]
  feeds_center: string[]
  feedback: [string, string][]
}

export type Rule = {
  metric: string
  op: string
  expected: unknown
  actual: unknown
  outcome?: string
  passed: boolean
  not_applicable?: boolean
}

export type Run = State & {
  task_run_id: string
  box_id: string
  intent?: string
  originator?: string
  subject_ref?: string | null
  subject_kind?: string | null
  chain_ref?: string | null
  chain_kind?: string | null
  created_at: string
  duration_ms?: number
  rejection_class?: string | null
  acceptance_detail?: Rule[] | null
  artifact?: Record<string,unknown> | null
  artifact_view?: string | null
  artifact_truncated?: boolean
  error_reason?: string | null
  error_kind?: string | null
  pending_external?: Record<string,unknown> | null
  policy_decision?: unknown
  plugin_trace?: {plugin_id?: string; status?: string; calls?: number; op_id?: string; extension_point?: string}[]
  human_decision?: {decision: string; decided_by: string; note: string}
  op_trace?: {
    op_id: string
    status: string
    error?: string
    started_at?: string
    finished_at?: string
    plugins?: Record<string,unknown>[]
  }[]
}

export type Dashboard = {
  boxes: string[]
  tasks: Task[]
  box_stats: Box[]
  fulfillment_scopes: Record<string,string[]>
  fulfillment_scope_names: Record<string,string>
  scope_layouts: Record<string,ScopeLayout>
  recent: Run[]
  exceptions: Run[]
}

// Keep the original display name for inspection, with compact labels on the map.
const labels: Record<string,string> = {
  'WMS Requirement Box': '需求捕获', 'WMS Design Box': '仓储设计',
  'WMS Development Box': '代码开发', 'WMS Testing Box': '场景测试',
  'WMS Ops Box': '运维核对', 'WMS Analysis Box': '效果分析',
  'WMS System Box': '系统档案', 'Receipt Capture Box': '小票识别',
}

export function boxName(box: Box) {
  return labels[box.meta.display_name] ?? (box.meta.display_name || box.box_id)
}

export function stateText(status?: string | null, acceptance?: string | null) {
  if (status === 'waiting_external') return '待判定'
  if (status === 'failed') return '已失败'
  if (status === 'partially_completed') return '部分完成'
  if (status === 'rejected' || acceptance === 'rejected') return '未通过'
  if (acceptance === 'accepted') return '已通过'
  if (status === 'completed') return '已完成'
  if (status === 'triggered') return '待执行'
  if (status === 'retrying') return '重试中'
  return status ? '执行中' : '未运行'
}

export function tone(status?: string | null, acceptance?: string | null) {
  if (status === 'waiting_external' || status === 'partially_completed') return 'warn'
  if (status === 'failed' || status === 'rejected' || acceptance === 'rejected') return 'bad'
  if (status === 'completed' || acceptance === 'accepted') return 'good'
  return status ? 'info' : 'muted'
}

export function dateTime(value?: string | null, clockOnly = false) {
  if (!value) return '暂无记录'
  const d = new Date(value)
  if (isNaN(+d)) return value
  const num = (n: number) => String(n).padStart(2,'0')
  const clock = [d.getHours(),d.getMinutes(),d.getSeconds()].map(num).join(':')
  return clockOnly ? clock : num(d.getMonth()+1) + '-' + num(d.getDate()) + ' ' + clock.slice(0,5)
}
