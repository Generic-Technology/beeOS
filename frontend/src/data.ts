import { useCallback, useEffect, useState } from 'react'
import type { Box, Dashboard, Run, Task } from './types'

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
  run?: string
}

function selection(): Selection {
  const query = new URLSearchParams(location.search)
  return {
    task: query.get('task') || undefined,
    kind: query.get('kind') || undefined,
    box: query.get('box') || undefined,
    run: query.get('run') || undefined,
  }
}

export function useSelection() {
  const [value, setValue] = useState(selection)
  useEffect(() => {
    const pop = () => setValue(selection())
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

export function inTask(run: Run, task: Task) {
  const kind = run.chain_ref ? run.chain_kind : run.subject_kind
  return (run.chain_ref || run.subject_ref) === task.ref && (kind || '') === task.kind
}

export function project(data: Dashboard, route: Selection) {
  const picked = data.tasks.find(t => t.ref === route.task && (route.kind == null || t.kind === route.kind))
  const tasks = data.tasks
  const task = picked
  const boxes: Box[] = []
  for (const box of data.box_stats) {
    const sample = task?.boxes.find(b => b.box_id === box.box_id)
    if (!task || sample) boxes.push({ ...box, task_run: sample ?? null })
  }
  const time = (b: Box) => b.task_run?.at || b.last_run_at || ''
  const box = boxes.find(b => b.box_id === route.box) ?? [...boxes].sort((a,b) => time(b).localeCompare(time(a)))[0]
  const runId = (box && box.box_id === route.box ? route.run : undefined) || box?.task_run?.task_run_id || box?.last_run_id || undefined
  return { task, tasks, boxes, box, runId }
}
