import { LayoutDashboard, RefreshCw, Wrench } from 'lucide-react'
import Brand from './Brand'
import { useSession } from './AuthGate'
import AccountMenu from './AccountMenu'

type Props = {
  workshop?: boolean
  error?: string
  at?: string
  refresh: number
  reload: () => void
}

export default function AppHeader({ workshop, refresh, reload }: Props) {
  const { session } = useSession()
  return <header className="app-head">
    <Brand name={workshop ? 'BeeOS' : 'IFE'}/>
    <h1>{workshop ? 'BeeOS Workshop｜盒子体检台' : '集成履约环境'}</h1>
    {workshop && <small>只读</small>}
    <div className="header-actions">
      <button key={refresh} className="tool refresh" title="刷新数据" aria-label="刷新数据" onClick={reload}><RefreshCw/></button>
      {workshop
        ? <a className="workshop" href="/" aria-label="IFE 履约控制台" title="IFE 履约控制台"><LayoutDashboard size={16}/><span>IFE 履约控制台</span></a>
        : session.role === 'platform_admin' && <a className="workshop" href="/workshop" aria-label="体检台" title="Workshop"><Wrench size={16}/><span>体检台</span></a>}
      <AccountMenu/>
    </div>
  </header>
}
