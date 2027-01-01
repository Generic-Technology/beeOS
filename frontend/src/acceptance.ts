import { latestOrder } from './data'
import type { Task, TaskBox } from './types'

export const verdicts = {
  accepted: ['已通过', 'good'],
  rejected: ['未通过', 'bad'],
  pending: ['待验收', 'warn'],
  failed: ['交付失败', 'bad'],
  cancelled: ['已取消', 'muted'],
} as const
export type Verdict = keyof typeof verdicts

export function deliveryVerdict(order?: Pick<TaskBox, 'status' | 'acceptance_status'>): Verdict {
  if (!order || ['pending','running','waiting_external'].includes(order.status)) return 'pending'
  if (order.status === 'cancelled') return 'cancelled'
  if (order.status === 'rejected' || order.acceptance_status === 'rejected') return 'rejected'
  if (order.status === 'failed' || order.status === 'partially_completed') return 'failed'
  return order.acceptance_status === 'accepted' ? 'accepted' : 'pending'
}

export function deliveries(task: Task) {
  return task.items.length ? task.items.map(item => ({
    id: item.task_item_id, name: item.item_name || item.item_key, order: latestOrder(task,item),
  })) : task.boxes.map(order => ({id: order.order_id, name: order.display_name, order}))
}

function combine(results: Verdict[]): Verdict {
  if (results.includes('rejected')) return 'rejected'
  if (results.includes('failed')) return 'failed'
  if (results.length && results.every(v=>v === 'accepted')) return 'accepted'
  return 'pending'
}

// Each requirement counts once, regardless of the number of items or attempts.
export function requirementVerdict(task: Task): Verdict {
  if (task.state === 'cancelled') return 'cancelled'
  const result = combine(deliveries(task).map(row => deliveryVerdict(row.order)))
  if (result === 'rejected') return result
  if (task.state === 'failed') return 'failed'
  return task.state === 'done' || result === 'failed' ? result : 'pending'
}

export function flowVerdict(task: Task, boxId: string) {
  const items = task.items.filter(item=>item.beebox_id === boxId)
  if (items.length < 2) return undefined
  return combine(items.map(item=>deliveryVerdict(latestOrder(task,item))))
}
