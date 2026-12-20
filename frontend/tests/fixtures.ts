import type { Box, Dashboard, Run, ScopeLayout, TaskEntry } from '../src/types'

export function entry(overrides: Partial<TaskEntry> = {}): TaskEntry {
  return {
    task_type: 'handle_request',
    trigger: '测试投料',
    sample_payload: {},
    beeline_ops: ['step_one'],
    payload_kind: 'json',
    accepts_free_text: false,
    media_fields: [],
    fields: [],
    ...overrides,
  }
}

export function box(box_id: string, display_name: string, overrides: Partial<Box> = {}): Box {
  return {
    box_id,
    meta: { display_name, role: '示例角色', value_stream: '示例' },
    task_entries: [entry()],
    box_context: {
      handoffs: [],
      produces: { type: 'sample_result', result_schema: 'schema_sample_result', fields: [] },
      metrics: [],
    },
    task_run: null,
    last_run_at: null,
    last_run_id: null,
    last_run_status: null,
    last_run_state: null,
    total: 0,
    acceptance_rate: '—',
    ...overrides,
  }
}

export function layout(scope: string, ids: string[], overrides: Partial<ScopeLayout> = {}): ScopeLayout {
  return {
    scope,
    layout: 'flat',
    reason: '',
    shape: '',
    center: null,
    boxes: ids,
    ring: [],
    handoffs: [],
    feeds_center: [],
    feedback: [],
    ...overrides,
  }
}

export function dashboard(boxes: Box[], overrides: Partial<Dashboard> = {}): Dashboard {
  const ids = boxes.map(item => item.box_id)
  return {
    boxes: ids,
    tasks: [],
    box_stats: boxes,
    fulfillment_scopes: {},
    fulfillment_scope_names: {},
    scope_layouts: { '__all__': layout('__all__', ids) },
    recent: [],
    exceptions: [],
    ...overrides,
  }
}

export function run(overrides: Partial<Run> = {}): Run {
  return {
    task_run_id: 'run-1',
    box_id: 'demo_box',
    created_at: '2026-12-01T10:00:00Z',
    status: 'completed',
    acceptance_status: 'accepted',
    op_trace: [],
    ...overrides,
  }
}

type Verdict = 'pass' | 'fail' | 'unknown'

export function inspection(box_id: string, display_name: string, verdict: Verdict) {
  return {
    box_id,
    display_name,
    version: 1,
    description: '检查 **字段** 与 `类型`，保留 <em> 原文',
    value_stream: '测试',
    role: '测试角色',
    fulfillment_scope: '测试范围',
    maturity: 'live',
    artifact_view: 'generic',
    handoffs: ['next_box'],
    feedback: [],
    archive: [],
    tasks: [],
    beelines: [],
    acceptance: [{ metric: 'score', op: 'gte', expected: 0 }],
    exceptions: [{ condition: 'score < 0', action: 'reject', reason: '分数越界' }],
    metrics: [{ name: 'coverage', definition: '覆盖率', target: 90, actual: null, sample_size: 0 }],
    health: {
      box_id,
      verdict,
      counts: { pass: 0, fail: 0, unknown: 0, [verdict]: 1 },
      checks: [{
        id: 'schema',
        title: '字段检查',
        why: '字段应当存在',
        status: verdict,
        detail: verdict === 'fail' ? '缺少字段' : '',
        evidence: {},
      }],
    },
  }
}
