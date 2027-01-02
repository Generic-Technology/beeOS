export type Role = 'platform_admin' | 'org_admin' | 'member'
export const roles = { platform_admin: '平台管理员', org_admin: '企业管理员', member: '业务员' }
export type Session = {
  user_id: string
  username: string
  role: Role
  organization_id: string
  organization_name: string
  can_decide: boolean
  must_change_password: boolean
  csrf_token: string
}
export type Account = Omit<Session, 'csrf_token'> & {enabled: boolean}
export type Organization = { organization_id: string; name: string; enabled: boolean; boxes: string[] }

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
  has_exception?: boolean
  box_id: string
  order_id: string
  task_item_id?: string | null
  item_key?: string | null
  display_name: string
  at: string
  order_count: number
}

export type Task = {
  ref: string
  kind: string
  label: string
  task_id: string
  task_type?: string
  task_status?: string
  organization_id?: string | null
  creator_type?: string | null
  creator_id?: string | null
  order_count: number
  at: string
  state: 'done' | 'failed' | 'cancelled' | 'waiting' | 'in_progress'
  boxes: TaskBox[]
  items: TaskItem[]
}

export type TaskItem = {
  latest_order?: TaskBox | null
  task_item_id: string
  item_key: string
  item_type: string
  item_name?: string | null
  item_desc?: string | null
  pre_item: string[]
  beebox_id: string
  item_status: string
  handoff?: Record<string, string> | null
  created_at?: string | null
  updated_at?: string | null
  finished_at?: string | null
}

export type Box = {
  box_id: string
  meta: {display_name: string; role: string; value_stream: string}
  task_entries: TaskEntry[]
  box_context: {
    produces: {type: string; result_schema: string; fields: string[]}
    metrics: {name: string; value: unknown; unit?: string}[]
  }
  order: Omit<TaskBox, 'display_name'|'box_id'> | null
  last_order_at: string | null
  last_order_id: string | null
  last_order_status: string | null
  last_order_acceptance_status: string | null
  total: number
  acceptance_rate: string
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

export type OrderReport = State & {
  order_id: string
  box_id: string
  task_id?: string
  task_item_id?: string
  item_key?: string
  intent?: string
  originator?: string
  organization_id?: string | null
  creator_type?: string | null
  creator_id?: string | null
  /** The authenticated execution identity, when the server exposes it. */
  agent_id?: string | null
  agent_name?: string | null
  access_type?: string | null
  access_status?: string | null
  access_permissions?: string[] | null
  subject_ref?: string | null
  subject_kind?: string | null
  created_at: string
  duration_ms?: number
  rejection_class?: string | null
  acceptance_detail?: Rule[] | null
  artifact?: Record<string,unknown> | null
  artifact_view?: string | null
  artifact_truncated?: boolean
  can_download_package?: boolean
  error_reason?: string | null
  error_kind?: string | null
  exception_count?: number
  allowed_actions?: string[]
  waiting_reason?: 'acceptance_decision' | 'version_check' | null
  acceptance_summary?: {applicable: number; passed: number}
  pending_external?: Record<string,unknown> | null
  policy_decision?: unknown
  plugin_trace?: {plugin_id?: string; status?: string; calls?: number; op_id?: string; extension_point?: string}[]
  human_decision?: {decision: string; decided_by: string; note: string}
  op_trace?: {
    op_id: string
    status: string
    error?: string
    error_kind?: string
    started_at?: string
    finished_at?: string
    plugins?: Record<string,unknown>[]
  }[]
}

export type AssetView = {
  asset_type: 'system' | 'document' | string
  asset_ref?: string | null
  name: string
  /** Optional directory link for registered system or data assets. */
  url?: string | null
  access_url?: string | null
  link?: string | null
  description?: string | null
  status?: string | null
  acceptance_status?: string | null
  relation?: string | null
  materialized?: boolean
  source: {
    result_record_id?: string | null
    order_id?: string | null
    task_id?: string | null
    task_item_id?: string | null
    box_id?: string | null
  }
  content?: Record<string, unknown> | null
  created_at: string
  updated_at?: string | null
}

export type Dashboard = {
  allowed_actions: string[]
  boxes: string[]
  tasks: Task[]
  box_stats: Box[]
  recent: OrderReport[]
  exceptions: OrderReport[]
  /** Current task fulfillment Agent access context. Older servers omit this. */
  agent_access?: AgentAccess | AgentAccess[] | null
  /** Preferred plural form for a future Agent registry response. */
  agent_accesses?: AgentAccess[] | null
}

export type AgentAccess = {
  subject?: string | null
  name?: string | null
  display_name?: string | null
  role?: string | null
  source?: string | null
  access_type?: string | null
  status?: string | null
  permissions?: string[] | null
  boxes?: string[] | null
  last_activity?: string | null
  current_task?: string | null
}

export function boxName(box: Box) {
  return box.meta.display_name || box.box_id
}

export function stateText(status?: string | null, acceptance?: string | null) {
  if (status === 'waiting_external') return '等待处理'
  if (status === 'pending') return '待执行'
  if (status === 'cancelled') return '已取消'
  if (status === 'failed') return '已失败'
  if (status === 'partially_completed') return '部分完成'
  if (status === 'rejected' || acceptance === 'rejected') return '未通过'
  if (acceptance === 'accepted') return '已通过'
  if (status === 'completed' || status === 'succeeded') return '已完成'
  if (status === 'triggered') return '待执行'
  if (status === 'retrying') return '重试中'
  return status ? '执行中' : '未运行'
}

export function tone(status?: string | null, acceptance?: string | null) {
  if (status === 'waiting_external' || status === 'partially_completed') return 'warn'
  if (status === 'failed' || status === 'rejected' || acceptance === 'rejected') return 'bad'
  if (status === 'completed' || status === 'succeeded' || acceptance === 'accepted') return 'good'
  if (status === 'cancelled') return 'muted'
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
