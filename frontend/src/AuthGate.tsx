import { type ReactNode, useSyncExternalStore } from 'react'
import { accessState, setToken, subscribe } from './api'

export default function AuthGate({ children }: { children: ReactNode }) {
  const state = useSyncExternalStore(subscribe, accessState)
  if (state !== 'required' && state !== 'rejected') return children
  return <main className="access-screen">
    <form className="panel" autoComplete="off" onSubmit={event => {
      event.preventDefault()
      const field = event.currentTarget.elements.namedItem('token') as HTMLInputElement
      if (field.value.trim()) setToken(field.value)
      field.value = ''
    }}>
      <h1>访问 BeeOS</h1>
      <label htmlFor="token">访问令牌</label>
      <input id="token" type="password" required autoFocus autoComplete="off" spellCheck={false}/>
      {state === 'rejected' && <span className="bad" role="alert">令牌无效或已过期，请重新输入。</span>}
      <small>令牌仅在当前页面有效，刷新或切换页面后需要重新输入。</small>
      <button className="action">继续</button>
    </form>
  </main>
}
