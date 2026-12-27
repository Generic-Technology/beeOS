import { useCallback, useEffect, useState } from 'react'
import type { Box, Dashboard, OrderReport, Task } from './types'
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
  useEffect(() => {
    const pop = () => {
      normalizeOrderUrl()
      setValue(selection())
    }
    window.addEventListener('popstate', pop)
    return () => window.removeEventListener('popstate', pop)
  }, [])
  const navigate = useCallback((next: Selection) => {
    const query = new URLSearchParams()
    for (const [key, val] of Object.entries(next)) if (val != null) query.set(key, val)
    history.pushState(null, '', '?' + query.toString())
    setValue(next)
  }, [])
  return [value, navigate] as const
}

export function taskForOrder(tasks: Task[], order: Pick<OrderReport,'task_id'|'order_id'>) {
  if (order.task_id) return tasks.find(t => t.task_id === order.task_id)
  return tasks.find(t => t.boxes.some(b => b.order_id === order.order_id))
}

export function project(data: Dashboard, route: Selection) {
  const tasks = data.tasks
  const candidates = tasks.filter(t => route.task_id ? t.task_id === route.task_id
    : t.ref === route.task && (!route.kind || t.kind === route.kind))
  const referenced = route.order && data.recent.find(r => r.order_id === route.order)
  const task = candidates.length === 1 ? candidates[0] : route.order
    ? taskForOrder(candidates, referenced || { order_id: route.order }) : undefined
  const unresolved = !!(route.task_id || route.task) && !task
  const boxes: Box[] = []
  for (const box of data.box_stats) {
    const sample = task?.boxes.find(b => b.box_id === box.box_id)
    if (!task || sample) boxes.push({ ...box, order: sample ?? null })
  }
  const item = task?.items.find(item => item.task_item_id === route.item)
  const scopedBoxes = item ? boxes.filter(box => box.box_id === item.beebox_id) : boxes
  const time = (b: Box) => b.order?.at || b.last_order_at || ''
  const box = scopedBoxes.find(b => b.box_id === route.box) ?? [...scopedBoxes].sort((a,b) => time(b).localeCompare(time(a)))[0]
  const orderId = unresolved ? undefined : route.order || box?.order?.order_id || (!task && box?.last_order_id) || undefined
  return { task, tasks, boxes: scopedBoxes, box, item, orderId, unresolved, candidates }
}
