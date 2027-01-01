import { LayoutDashboard, RefreshCw, Wrench } from 'lucide-react'
import Brand, { workbenchLabel } from './Brand'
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
  return <header className={workshop ? 'app-head' : 'app-head workbench-head'}>
    <Brand workshop={workshop}/>
    {!workshop && <span className="native-label">AI 原生</span>}
    <h1>{workshop ? 'BeeOS Workshop｜盒子体检台' : '系统构建与迭代工作台'}</h1>
    {workshop && <small>只读</small>}
    <div className="header-actions">
      <button key={refresh} className="tool refresh" title="刷新数据" aria-label="刷新数据" onClick={reload}><RefreshCw/></button>
      {workshop
        ? <a className="workshop" href="/" aria-label={workbenchLabel} title={workbenchLabel}><LayoutDashboard size={16}/><span>{workbenchLabel}</span></a>
        : session.role === 'platform_admin' && <a className="workshop" href="/workshop" aria-label="体检台" title="Workshop"><Wrench size={16}/><span>体检台</span></a>}
      <AccountMenu/>
    </div>
  </header>
}
