import { createContext, useContext, useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { api, ApiError, json, post, setCsrfToken } from './api'
import type { Session } from './types'
import Brand, { workbenchLabel } from './Brand'
import './account.css'

type Auth = {session: Session; endSession: (message?: string) => void}
const SessionContext = createContext<Auth | null>(null)
export function useSession() {
  const auth = useContext(SessionContext)
  if (!auth) throw new Error('登录信息不可用')
  return auth
}

function Login({message, success}: {message: string; success: (session: Session) => void}) {
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  async function login(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const values = new FormData(form)
    setPending(true)
    setError('')
    try {
      success(await post<Session>(api.login, {
        username: String(values.get('username')).trim(), password: values.get('password'),
      }))
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '服务连接失败，请重试')
      const password = form.elements.namedItem('password') as HTMLInputElement
      password.value = ''
      setPending(false)
    }
  }
  return <form onSubmit={login}>
    <h1>账号登录</h1>
    {message && !error && <p role="status">{message}</p>}
    <fieldset disabled={pending}>
      <label>账号<input name="username" autoComplete="username" required autoFocus autoCapitalize="none" spellCheck={false}/></label>
      <label>密码<input name="password" type="password" autoComplete="current-password" required/></label>
      {error && <span role="alert">{error}</span>}
      <button className="action" type="submit">{pending ? '登录中…' : '登录'}</button>
    </fieldset>
  </form>
}

export function ChangePassword() {
  const {session, endSession} = useSession()
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  async function change(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const values = new FormData(event.currentTarget)
    const password = values.get('new_password')
    if (password !== values.get('repeat')) return setError('两次输入的新密码不一致')
    if (password === values.get('current_password')) return setError('新密码需与当前密码不同')
    setPending(true)
    setError('')
    try {
      await post(api.changePassword, {current_password: values.get('current_password'), new_password: password})
      endSession('密码已修改，请使用新密码重新登录。')
    } catch (e) {
      setError(e instanceof ApiError ? e.message : '修改失败，请重试')
      setPending(false)
    }
  }
  return <form onSubmit={change}>
    {session.must_change_password && <h1>请设置新密码</h1>}
    <p>{session.username} · 修改密码后，所有设备都需要重新登录。</p>
    <fieldset disabled={pending}>
      <input type="hidden" name="username" value={session.username} autoComplete="username"/>
      <label>当前密码<input name="current_password" type="password" autoComplete="current-password" required/></label>
      <label>新密码<input name="new_password" type="password" autoComplete="new-password" required
        placeholder="12 至 128 个字符" minLength={12} maxLength={128}/></label>
      <label>确认新密码<input name="repeat" type="password" autoComplete="new-password" required/></label>
      {error && <span role="alert">{error}</span>}
      <button className="action" type="submit">保存新密码</button>
    </fieldset>
  </form>
}

export function Logout() {
  const {endSession} = useSession()
  const [pending, setPending] = useState(false)
  const [error, setError] = useState('')
  async function logout() {
    setPending(true)
    try {
      await post(api.logout, {})
      endSession('已退出登录。')
    } catch {
      setError('退出失败，请重试')
      setPending(false)
    }
  }
  return <>
    <button className="secondary" disabled={pending} onClick={logout}>退出登录</button>
    {error && <span className="bad" role="alert">{error}</span>}
  </>
}

function Screen({children, workshop = false}: {children: ReactNode; workshop?: boolean}) {
  return <main className="access-screen">
    <section className="panel account-form"><Brand workshop={workshop}/>{children}</section>
  </main>
}

export default function AuthGate({ children, workshop }: { children: ReactNode; workshop?: boolean }) {
  const [session, setSession] = useState<Session | null>()
  const changes = useRef<BroadcastChannel | null>(null)
  const [message, setMessage] = useState('')
  const [error, setError] = useState('')
  function apply(current: Session | null) {
    setCsrfToken(current?.csrf_token ?? '')
    setSession(current)
  }
  function endSession(note = '') {
    setMessage(note)
    apply(null)
    changes.current?.postMessage('signed-out')
  }
  useEffect(() => {
    const controller = new AbortController()
    const expire = () => {
      apply(null)
      setMessage('登录已过期，请重新登录。')
    }
    if ('BroadcastChannel' in window) {
      changes.current = new BroadcastChannel('beeos:session')
      changes.current.onmessage = () => location.reload()
    }
    const restored = (event: PageTransitionEvent) => { if (event.persisted) location.reload() }
    window.addEventListener('beeos:unauthorized', expire)
    window.addEventListener('pageshow', restored)
    json<Session>(api.session, { signal: controller.signal })
      .then(apply)
      .catch(e => {
        if (controller.signal.aborted) return
        if (e instanceof ApiError && e.status === 401) apply(null)
        else setError(e instanceof ApiError ? e.message : '无法读取登录信息')
      })
    return () => {
      controller.abort()
      changes.current?.close()
      window.removeEventListener('beeos:unauthorized', expire)
      window.removeEventListener('pageshow', restored)
    }
  }, [])

  if (error) return <Screen workshop={workshop}>
    <span role="alert">{error}</span>
    <button className="secondary" onClick={()=>location.reload()}>重试</button>
  </Screen>
  if (session === undefined) return <Screen workshop={workshop}><p role="status">正在检查登录状态…</p></Screen>
  if (!session) return <Screen workshop={workshop}><Login message={message} success={user=>{
    apply(user)
    changes.current?.postMessage('signed-in')
  }}/></Screen>
  return <SessionContext.Provider value={{session, endSession}}>
    {session.must_change_password ? <Screen workshop={workshop}><ChangePassword/><Logout/></Screen>
      : workshop && session.role !== 'platform_admin'
        ? <Screen workshop={workshop}><h1>无访问权限</h1><p role="alert">体检台仅对平台管理员开放。</p>
          <a className="action" href="/">返回 {workbenchLabel}</a><Logout/></Screen>
        : children}
  </SessionContext.Provider>
}
