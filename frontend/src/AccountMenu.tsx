import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { Building2, ChevronDown, Plus, UserRound, X } from 'lucide-react'
import { api, ApiError, post } from './api'
import { useResource } from './data'
import { ChangePassword, Logout, useSession } from './AuthGate'
import { roles, type Account, type Organization } from './types'

type Companies = { organizations: Organization[]; available_boxes: string[] }
type EditorProps = { cancel: () => void; saved: (message: string) => void }
const identifier = { required: true, minLength: 3, maxLength: 64, pattern: '[a-zA-Z0-9._\\-]{3,64}',
  title: '3 至 64 个英文字母、数字、点、下划线或连字符' }
const secret = { required: true, type: 'password', minLength: 12, maxLength: 128,
  placeholder: '12 至 128 个字符', autoComplete: 'new-password' }

function Editor({title, children, cancel, save}: {
  title: string; children: ReactNode; cancel: () => void; save: (data: FormData) => Promise<void>
}) {
  const [error, setError] = useState('')
  const [pending, setPending] = useState(false)
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const values = new FormData(event.currentTarget)
    setError('')
    setPending(true)
    try {
      await save(values)
    } catch(e) {
      setError(e instanceof ApiError ? e.message : '保存失败，请重试')
      setPending(false)
    }
  }
  return <form className="account-form" onSubmit={submit}>
    <h3>{title}</h3>
    <fieldset disabled={pending}>
      {children}
      {error && <span role="alert">{error}</span>}
      <div className="editor-actions">
        <button type="button" className="secondary" onClick={cancel}>取消</button>
        <button type="submit" className="action">保存</button>
      </div>
    </fieldset>
  </form>
}

function UserEditor({user, companies, cancel, saved}: EditorProps & {user?: Account; companies?: Companies}) {
  const {session} = useSession()
  const platform = session.role === 'platform_admin'
  const [role, setRole] = useState(user?.role ?? 'member')
  const [reset, setReset] = useState(false)
  async function save(data: FormData) {
    const can_decide = role === 'member' ? data.has('can_decide') : undefined
    if (!user) {
      const username = String(data.get('username')).trim()
      await post(api.users, {
        role, username, can_decide, password: data.get('password'),
        organization_id: platform ? data.get('organization_id') : session.organization_id,
      })
      saved('已创建账号 ' + username)
      return
    }
    const enabled = data.has('enabled')
    const grantChanged = role === 'member' && can_decide !== user.can_decide
    if (!reset && !grantChanged && enabled === user.enabled) return cancel()
    await post(api.user(user.user_id), {
      enabled: enabled !== user.enabled ? enabled : undefined,
      can_decide: grantChanged ? can_decide : undefined,
      password: reset ? data.get('password') : undefined,
    })
    saved('已更新账号 ' + user.username)
  }
  return <Editor title={user ? '编辑账号 · ' + user.username : '新建账号'} cancel={cancel} save={save}>
    {user ? <>
      <p>{user.organization_name} · {roles[user.role]}</p>
      <label className="option"><input type="checkbox" name="enabled" defaultChecked={user.enabled}/>启用账号</label>
      <label className="option"><input type="checkbox" checked={reset}
        onChange={e=>setReset(e.currentTarget.checked)}/>重置密码</label>
    </> : <>
      {platform ? <>
        <label>所属企业<select required name="organization_id" defaultValue={session.organization_id}>
          {companies?.organizations.filter(org=>org.enabled).map(org=>
            <option key={org.organization_id} value={org.organization_id}>{org.name} · {org.organization_id}</option>)}
        </select></label>
        <label>角色<select value={role} onChange={e=>setRole(e.target.value as Account['role'])}>
          <option value="member">业务员</option><option value="org_admin">企业管理员</option>
        </select></label>
      </> : <p>{session.organization_name} · 业务员</p>}
      <label>账号<input name="username" {...identifier} autoComplete="off" placeholder={identifier.title}/></label>
    </>}
    {(!user || reset) && <>
      <label>临时密码<input name="password" {...secret}/></label>
      <small>用户下次登录时需要设置新密码。</small>
    </>}
    {role === 'member' && <label className="option">
      <input type="checkbox" name="can_decide" defaultChecked={user?.can_decide}/>允许人工验收
    </label>}
  </Editor>
}

function CompanyEditor({company, boxes, cancel, saved}: EditorProps & {company?: Organization; boxes: string[]}) {
  const {session} = useSession()
  const own = company?.organization_id === session.organization_id
  async function save(data: FormData) {
    const fields = { name: String(data.get('name')).trim(), boxes: data.getAll('boxes') }
    if (company) {
      await post(api.organization(company.organization_id), {
        ...fields, enabled: own ? undefined : data.has('enabled'),
      })
    } else {
      await post(api.organizations, {...fields, organization_id: data.get('organization_id')})
    }
    saved((company ? '已更新企业 ' : '已创建企业 ') + fields.name)
  }
  return <Editor title={company ? '编辑企业 · ' + company.organization_id : '新建企业'} cancel={cancel} save={save}>
    {!company && <label>企业编号<input name="organization_id" {...identifier} placeholder={identifier.title}/></label>}
    <label>企业名称<input name="name" required maxLength={128} defaultValue={company?.name}/></label>
    {company && !own && <label className="option">
      <input type="checkbox" name="enabled" defaultChecked={company.enabled}/>启用企业
    </label>}
    <div className="box-choices" role="group" aria-label="可用盒子">
      <strong>可用盒子</strong>
      {!boxes.length && <small>还没有可用盒子</small>}
      {boxes.map(id=><label key={id} className="option">
        <input type="checkbox" name="boxes" value={id} defaultChecked={company?.boxes.includes(id)}/>{id}
      </label>)}
    </div>
  </Editor>
}

function Management({users}: {users:boolean}) {
  const {session} = useSession()
  const platform = session.role === 'platform_admin'
  const [refresh,setRefresh] = useState(0)
  const [search,setSearch] = useState('')
  const [message,setMessage] = useState('')
  const [edit,setEdit] = useState<string>()
  const accounts = useResource<{users: Account[]}>(users ? api.users : undefined, refresh)
  const companies = useResource<Companies>(platform ? api.organizations : undefined, refresh)
  const error = accounts.error || companies.error
  if (error) return <div role="alert">{error} <button className="secondary" onClick={()=>setRefresh(n=>n+1)}>重试</button></div>
  if ((users && !accounts.data) || (platform && !companies.data)) return <p role="status">正在加载…</p>
  const userRows = accounts.data?.users.filter(u => platform ||
    (u.role === 'member' && u.organization_id === session.organization_id)) ?? []
  const orgRows = companies.data?.organizations ?? []
  function start(id: string) {
    setMessage('')
    setEdit(id)
  }
  const editor = {
    cancel: () => setEdit(undefined),
    saved: (message:string) => {
      setEdit(undefined)
      setSearch('')
      setMessage(message)
      setRefresh(n=>n+1)
    },
  }
  if (edit !== undefined) return users
    ? <UserEditor user={userRows.find(user=>user.user_id === edit)} companies={companies.data} {...editor}/>
    : <CompanyEditor company={orgRows.find(org=>org.organization_id === edit)} boxes={companies.data!.available_boxes} {...editor}/>
  const match = (...terms:string[])=>terms.join(' ').toLowerCase().includes(search.trim().toLowerCase())
  const rows = users ? userRows.filter(u=>match(u.username,u.organization_name,u.organization_id)).map(u=>({
    id: u.user_id, title: u.username, enabled: u.enabled,
    edit: u.user_id !== session.user_id && u.role !== 'platform_admin',
    detail: [u.organization_name, roles[u.role], u.role === 'member' && u.can_decide && '可验收',
      u.must_change_password && '待改密'].filter(Boolean).join(' · '),
  })) : orgRows.filter(o=>match(o.name,o.organization_id)).map(o=>({
    id: o.organization_id, title: o.name, enabled: o.enabled, edit:true,
    detail: o.organization_id + ' · ' + o.boxes.length + ' 个盒子',
  }))
  return <>
    <div className="admin-tools">
      <input type="search" placeholder={users ? '搜索账号或企业' : '搜索企业名称或编号'}
        aria-label="搜索" value={search} onChange={e=>setSearch(e.target.value)}/>
      <button className="action" onClick={()=>start('')}><Plus size={15}/>{users ? '新建账号' : '新建企业'}</button>
    </div>
    {message && <p role="status" className="good">{message}</p>}
    {!rows.length && <p className="empty">{search ? '未找到匹配项' : users ? '暂无账号' : '暂无企业'}</p>}
    {rows.map(row=><div key={row.id} className="account-row">
      <div><strong>{row.title}</strong><small>{row.detail}</small></div>
      <span className={row.enabled ? 'good' : 'muted'}>{row.enabled ? '已启用' : '已停用'}</span>
      {row.edit && <button className="secondary" aria-label={'编辑 ' + row.title} onClick={()=>start(row.id)}>编辑</button>}
    </div>)}
  </>
}

function Settings({close}: {close:()=>void}) {
  const {session} = useSession()
  const dialog = useRef<HTMLDialogElement>(null)
  const tabs = [
    ...(session.role !== 'member' ? ['账号管理'] : []),
    ...(session.role === 'platform_admin' ? ['企业管理'] : []),
    '修改密码',
  ]
  const [tab, setTab] = useState(tabs[0])
  useEffect(()=>{
    const element = dialog.current!
    element.showModal()
    return () => element.close()
  },[])
  return <dialog ref={dialog} className="account-settings" aria-label="账号设置" onCancel={close}>
    <div className="account-title">
      <Building2 size={21}/>
      <div><strong>{session.username}</strong><small>{session.organization_name} · {roles[session.role]}</small></div>
      <button className="tool" aria-label="关闭" onClick={close}><X/></button>
    </div>
    <div className="tabs" role="tablist">
      {tabs.map(name=><button key={name} role="tab" aria-selected={tab===name} onClick={()=>setTab(name)}>{name}</button>)}
    </div>
    <section key={tab} className="account-body">
      {tab === '修改密码' ? <div className="account-form"><ChangePassword/></div> : <Management users={tab==='账号管理'}/>}
    </section>
    <footer><Logout/></footer>
  </dialog>
}

export default function AccountMenu() {
  const {session} = useSession()
  const [open,setOpen] = useState(false)
  if (session.user_id === 'local' && session.csrf_token === 'local') return null
  return <>
    <button className="account-button" aria-label="账号设置" title={session.username} onClick={()=>setOpen(true)}>
      <UserRound size={17}/><span>{session.username}</span><ChevronDown size={14}/>
    </button>
    {open && <Settings close={()=>setOpen(false)}/>}
  </>
}
