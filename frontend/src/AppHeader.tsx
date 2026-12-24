import { LayoutDashboard, LogOut, RefreshCw, Wrench } from 'lucide-react'
import { accessState, setToken } from './api'
import { dateTime } from './types'

type Props = {
  workshop?: boolean
  error?: string
  at?: string
  refresh: number
  reload: () => void
}

export default function AppHeader({ workshop, error, at, refresh, reload }: Props) {
  return <header className="app-head">
    <div className="brand">
      <svg width="33" height="36" viewBox="0 0 36 38" aria-hidden="true">
        <path d="M18 1 33 9.5 18 18 3 9.5Z" fill="#f1b130"/>
        <path d="M2 12 16.5 20.3V37L2 28.7Z" fill="#11af9d"/>
        <path d="M34 12 19.5 20.3V37L34 28.7Z" fill="#087366"/>
      </svg>
      BeeOS
    </div>
    <h1>{workshop ? '盒子体检台' : '履约控制台'}</h1>
    {workshop && <small>只读</small>}
    <span className="sync" role="status">
      <i className={'dot ' + (error ? 'bad' : at ? 'good' : 'muted')}/>
      {error ? '刷新失败' : at ? '已同步 ' + dateTime(at, true) : '同步中'}
    </span>
    <button key={refresh} className="tool refresh" title="刷新数据" aria-label="刷新数据" onClick={reload}><RefreshCw/></button>
    {workshop
      ? <a className="workshop" href="/" aria-label="履约控制台" title="履约控制台"><LayoutDashboard size={16}/><span>履约控制台</span></a>
      : <a className="workshop" href="/workshop" aria-label="体检台" title="Workshop"><Wrench size={16}/><span>体检台</span></a>}
    {accessState() === 'authenticated' && <button className="tool" title="清除令牌" aria-label="清除令牌" onClick={()=>setToken('')}><LogOut size={16}/></button>}
  </header>
}
