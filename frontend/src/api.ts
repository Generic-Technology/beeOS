// Only the two UI projections are page-specific. Commands and reports share v1 with other clients.
export const api = {
  session: '/api/v1/session',
  login: '/api/v1/session/login',
  logout: '/api/v1/session/logout',
  changePassword: '/api/v1/session/password',
  users: '/api/v1/users',
  user: (id: string) => '/api/v1/users/' + encodeURIComponent(id),
  organizations: '/api/v1/organizations',
  organization: (id: string) => '/api/v1/organizations/' + encodeURIComponent(id),
  dashboard: '/api/data',
  workshop: '/api/workshop',
  tasks: '/api/v1/tasks',
  box: (id: string) => '/api/v1/boxes/' + encodeURIComponent(id),
  artifacts: (id: string) => api.box(id) + '/artifacts',
  assets: (params: Record<string, string | number | undefined> = {}) => {
    const query = new URLSearchParams()
    for (const [key, value] of Object.entries(params)) if (value != null && value !== '') query.set(key, String(value))
    const suffix = query.toString()
    return '/api/v1/assets' + (suffix ? '?' + suffix : '')
  },
  order: (id: string, action: 'report' | 'decision' | 'confirm-version' | 'execute' | 'package') =>
    '/api/v1/orders/' + encodeURIComponent(id) + '/' + action,
}

// The browser manages the HttpOnly session. Keep the CSRF token in this document only.
let csrfToken = ''
export function setCsrfToken(value: string) {
  csrfToken = value
}

export class ApiError extends Error {
  constructor(readonly status: number, message: string) {
    super(message)
  }
}

export async function json<T>(path: string, options?: RequestInit): Promise<T> {
  const url = new URL(path, location.origin)
  if (url.origin !== location.origin || !url.pathname.startsWith('/api/')) throw new Error('无效的接口地址')
  const sentToken = csrfToken
  const headers = new Headers(options?.headers)
  if (options?.method === 'POST' && path !== api.login && sentToken) headers.set('X-CSRF-Token', sentToken)
  const response = await fetch(url, { ...options, headers, credentials: 'same-origin', mode: 'same-origin', redirect: 'error', cache: 'no-store' })
  if (!response.ok) {
    if (response.status === 401 && path !== api.login && path !== api.session &&
        !options?.signal?.aborted && sentToken === csrfToken) {
      window.dispatchEvent(new Event('beeos:unauthorized'))
    }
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
