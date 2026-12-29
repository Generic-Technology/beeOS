import { LayoutDashboard, RefreshCw, Wrench } from 'lucide-react'
import Brand from './Brand'
import { useSession } from './AuthGate'
import AccountMenu from './AccountMenu'
import { dateTime } from './types'

type Props = {
  workshop?: boolean
  error?: string
  at?: string
  refresh: number
  reload: () => void
}

export default function AppHeader({ workshop, error, at, refresh, reload }: Props) {
  const { session } = useSession()
  return <header className="app-head">
    <Brand name={workshop ? 'BeeOS' : 'IFE'}/>
    <h1>{workshop ? 'BeeOS Workshop｜盒子体检台' : 'IFE｜集成履约环境'}</h1>
    {workshop && <small>只读</small>}
    <span className="sync" role="status">
      <i className={'dot ' + (error ? 'bad' : at ? 'good' : 'muted')}/>
      {error ? '刷新失败' : at ? '已同步 ' + dateTime(at, true) : '同步中'}
    </span>
    <button key={refresh} className="tool refresh" title="刷新数据" aria-label="刷新数据" onClick={reload}><RefreshCw/></button>
    {workshop
      ? <a className="workshop" href="/" aria-label="IFE 履约控制台" title="IFE 履约控制台"><LayoutDashboard size={16}/><span>IFE 履约控制台</span></a>
      : session.role === 'platform_admin' && <a className="workshop" href="/workshop" aria-label="体检台" title="Workshop"><Wrench size={16}/><span>体检台</span></a>}
    <AccountMenu/>
  </header>
}
