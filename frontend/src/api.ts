// Only the two UI projections are page-specific. Commands and reports share v1 with other clients.
export const api = {
  dashboard: '/api/data',
  workshop: '/api/workshop',
  tasks: '/api/v1/tasks',
  box: (id: string) => '/api/v1/boxes/' + encodeURIComponent(id),
  artifacts: (id: string) => api.box(id) + '/artifacts',
  order: (id: string, action: 'report' | 'decision' | 'confirm-version' | 'execute') =>
    '/api/v1/orders/' + encodeURIComponent(id) + '/' + action,
}

type Access = 'anonymous' | 'required' | 'rejected' | 'authenticated'
let token = ''
let state: Access = 'anonymous'
const listeners = new Set<() => void>()
export const accessState = () => state
export function subscribe(listener: () => void) {
  listeners.add(listener)
  return () => { listeners.delete(listener) }
}

export function setToken(value: string, rejected = false) {
  token = value.trim()
  state = token ? 'authenticated' : rejected ? 'rejected' : 'required'
  listeners.forEach(listener => listener())
}

export class ApiError extends Error {
  constructor(readonly status: number, message: string) {
    super(message)
  }
}

export async function json<T>(path: string, options?: RequestInit): Promise<T> {
  const url = new URL(path, location.origin)
  if (url.origin !== location.origin || !url.pathname.startsWith('/api/')) throw new Error('无效的接口地址')
  const credential = token
  const headers = new Headers(options?.headers)
  if (credential) headers.set('Authorization', 'Bearer ' + credential)
  const response = await fetch(url, { ...options, headers, mode: 'same-origin', redirect: 'error', cache: 'no-store' })
  if (!response.ok) {
    if (response.status === 401 && credential === token && !options?.signal?.aborted) setToken('', !!credential)
    const body = await response.json().catch(() => null)
    throw new ApiError(response.status, body?.error || '请求失败 (' + response.status + ')')
  }
  return response.json()
}

export function post<T>(path: string, payload: object, key?: string) {
  const headers = new Headers({ 'Content-Type': 'application/json' })
  if (key) headers.set('Idempotency-Key', key)
  return json<T>(path, { method: 'POST', headers, body: JSON.stringify(payload) })
}
