import { useCallback, useEffect, useLayoutEffect, useState } from 'react'
import type { Box, Dashboard, OrderReport, Task, TaskItem } from './types'
import { ApiError, json } from './api'

// Keep successful responses visible during refresh, without ever displaying another URL's data.
export function useResource<T>(url: string | undefined, refresh: number, poll = false): {
  data?: T; error?: string; at?: string; refreshing?: boolean
} {
  const [result, setResult] = useState<{ url: string; refresh: number; data?: T; error?: string; at?: string }>()
  useEffect(() => {
    if (!url) return
    const controller = new AbortController()
    const { signal } = controller
    let timer: number
    async function load() {
      try {
        const data = await json<T>(url!, { signal })
        if (!signal.aborted) setResult({ url: url!, refresh, data, at: new Date().toISOString() })
      } catch (error) {
        if (!signal.aborted) setResult(old => ({
          ...(old?.url === url && !(error instanceof ApiError && error.status < 500) ? old : {}), url: url!, refresh, error: String(error),
        }))
      }
      if (poll && !signal.aborted) timer = window.setTimeout(load, 15000)
    }
    load()
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [url, refresh, poll])
  return url && result?.url === url ? { ...result, refreshing: result.refresh !== refresh } : {}
}

export type Selection = {
  verdict?: string
  task_id?: string
  task?: string
  kind?: string
  item?: string
  box?: string
  order?: string
}

// Upgrade bookmarks in place so Back returns to the preceding page.
export function normalizeOrderUrl() {
  const url = new URL(location.href)
  const query = url.searchParams
  const legacy = query.get('run')
  if (legacy === null) return
  if (legacy && !query.get('order')) query.set('order', legacy)
  query.delete('run')
  history.replaceState(history.state, '', url)
}

function selection(): Selection {
  const query = new URLSearchParams(location.search)
  return {
    verdict: query.get('verdict') || undefined,
    task_id: query.get('task_id') || undefined,
    task: query.get('task') || undefined,
    kind: query.get('kind') || undefined,
    item: query.get('item') || undefined,
    box: query.get('box') || undefined,
    order: query.get('order') || undefined,
  }
}

export function useSelection() {
  const [value, setValue] = useState(selection)
  useLayoutEffect(() => {
    const pop = () => {
      normalizeOrderUrl()
      setValue(selection())
    }
    window.addEventListener('popstate', pop)
    return () => window.removeEventListener('popstate', pop)
  }, [])
  const navigate = useCallback((next: Selection, replace = false) => {
    const query = new URLSearchParams()
    for (const [key, val] of Object.entries(next)) if (val != null) query.set(key, val)
    if (replace) history.replaceState(null, '', '?' + query.toString())
    else history.pushState(null, '', '?' + query.toString())
    setValue(next)
  }, [])
  return [value, navigate] as const
}

export function taskForOrder(tasks: Task[], order: Pick<OrderReport,'task_id'|'order_id'>) {
  if (order.task_id) return tasks.find(t => t.task_id === order.task_id)
  return tasks.find(t => t.boxes.some(b => b.order_id === order.order_id))
}

// Older responses have only the latest order per flow. Never assign an
// ambiguous order to a sibling that uses the same flow.
export function latestOrder(task: Task, item: TaskItem) {
  if (item.latest_order !== undefined) return item.latest_order ?? undefined
  const order = task.boxes.find(b => b.box_id === item.beebox_id)
  if (order?.task_item_id) return order.task_item_id === item.task_item_id ? order : undefined
  return task.items.filter(i => i.beebox_id === item.beebox_id).length === 1 ? order : undefined
}

export function filterTasks(tasks: Task[], search: string, filter: string) {
  const query = search.trim().toLowerCase()
  return tasks.filter(t => (!filter || t.state === filter) &&
    [t.label,t.ref,t.task_id,...t.boxes.map(b=>b.display_name)].join(' ').toLowerCase().includes(query))
}

export function project(data: Dashboard, route: Selection) {
  const tasks = data.tasks
  const candidates = tasks.filter(t => route.task_id ? t.task_id === route.task_id
    : t.ref === route.task && (!route.kind || t.kind === route.kind))
  const referenced = route.order && data.recent.find(r => r.order_id === route.order)
  const task = candidates.length === 1 ? candidates[0] : route.order
    ? taskForOrder(candidates, referenced || { order_id: route.order }) : undefined
  const unresolved = !!(route.task_id || route.task) && !task
  const item = task?.items.find(i => i.task_item_id === route.item)
  // The task projection is already in dependency order. A step may not have an order yet.
  const planned = new Set(task?.items.map(i => i.beebox_id))
  const catalog = new Map(data.box_stats.map(box => [box.box_id, box]))
  const boxes: Box[] = []
  for (const id of new Set([...planned, ...catalog.keys()])) {
    const box = catalog.get(id)
    if (!box) continue
    if (item && item.beebox_id !== box.box_id) continue
    const sample = task && item ? latestOrder(task, item) : task?.boxes.find(b => b.box_id === box.box_id)
    if (task && !sample && !planned.has(id)) continue
    // Within a requirement a missing order must not inherit another requirement's status.
    boxes.push({ ...box, order: sample ?? null, ...(task && !sample
      ? {last_order_status:null, last_order_acceptance_status:null} : {}) })
  }
  const box = route.box ? boxes.find(b => b.box_id === route.box) : item ? boxes[0] : undefined
  const orderId = unresolved ? undefined : route.order || (item ? box?.order?.order_id : undefined)
  return { task, tasks, boxes, box, item, orderId, unresolved, candidates }
}
