import { useCallback, useEffect, useState } from 'react'
import type { Box, Dashboard, OrderReport, Task } from './types'

export function orderReportUrl(orderId: string) {
  return '/api/orders/' + encodeURIComponent(orderId) + '/report'
}

export async function json<T>(url: string, options?: RequestInit): Promise<T> {
  const response = await fetch(url, options)
  if (!response.ok) {
    const body = await response.json().catch(() => null)
    throw new Error(body?.error || '请求失败 (' + response.status + ')')
  }
  return response.json()
}

// Keep successful responses visible during refresh, without ever displaying another URL's data.
export function useResource<T>(url: string | undefined, refresh: number, poll = false): {
  data?: T; error?: string; at?: string
} {
  const [result, setResult] = useState<{ url: string; data?: T; error?: string; at?: string }>()
  useEffect(() => {
    if (!url) return
    const controller = new AbortController()
    const { signal } = controller
    let timer: number
    async function load() {
      try {
        const data = await json<T>(url!, { signal })
        if (!signal.aborted) setResult({ url: url!, data, at: new Date().toISOString() })
      } catch (error) {
        if (!signal.aborted) setResult(old => ({
          ...(old?.url === url ? old : {}), url: url!, error: String(error),
        }))
      }
      if (poll && !signal.aborted) timer = window.setTimeout(load, 15000)
    }
    load()
    return () => { controller.abort(); window.clearTimeout(timer) }
  }, [url, refresh, poll])
  return url && result?.url === url ? result : {}
}

export type Selection = {
  task?: string
  kind?: string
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
    task: query.get('task') || undefined,
    kind: query.get('kind') || undefined,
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

export function inTask(order: OrderReport, task: Task) {
  return (order.subject_ref || '') === task.ref && (order.subject_kind || '') === task.kind
}

export function project(data: Dashboard, route: Selection) {
  const picked = data.tasks.find(t => t.ref === route.task && (route.kind == null || t.kind === route.kind))
  const tasks = data.tasks
  const task = picked
  const boxes: Box[] = []
  for (const box of data.box_stats) {
    const sample = task?.boxes.find(b => b.box_id === box.box_id)
    if (!task || sample) boxes.push({ ...box, order: sample ?? null })
  }
  const time = (b: Box) => b.order?.at || b.last_order_at || ''
  const box = boxes.find(b => b.box_id === route.box) ?? [...boxes].sort((a,b) => time(b).localeCompare(time(a)))[0]
  const orderId = route.order || box?.order?.order_id || box?.last_order_id || undefined
  return { task, tasks, boxes, box, orderId }
}
