import { expect, test, type Page } from '@playwright/test'
import { box, dashboard } from './fixtures'
import type { Session } from '../src/types'

const admin: Session = {
  username: 'owner', user_id: 'id-1', role:'platform_admin', can_decide:true,
  organization_id:'first', organization_name:'示例企业', csrf_token:'csrf-only', must_change_password:false,
}
const member = {...admin, user_id:'id-2', username:'second', role:'member' as const, can_decide:false}
const data = dashboard([box('demo_box', '演示盒')])
const secret = 'example-test-password'

async function mockSession(page:Page, session:Session) {
  await page.route('**/api/v1/session', route=>route.fulfill({json:session}))
  await page.route('**/api/data', route=>route.fulfill({json:data}))
}

async function openSettings(page:Page) {
  await page.goto('/')
  await page.getByRole('button',{name:'账号设置'}).click()
  return page.getByRole('dialog')
}

test('workbench title and admin controls fit narrow headers', async ({page})=>{
  await mockSession(page, {...admin, username:'operations.administrator'})
  await page.goto('/')
  const header = page.locator('.app-head')
  for (const width of [320, 441, 561, 641]) {
    await page.setViewportSize({width, height:800})
    await expect(header.getByText('AI 原生', {exact:true})).toBeInViewport({ratio:1})
    await expect(header.getByRole('heading')).toBeInViewport({ratio:1})
    await expect(header.getByRole('link',{name:'体检台'})).toBeInViewport({ratio:1})
    await expect(header.getByRole('button',{name:'账号设置'})).toBeInViewport({ratio:1})
  }
})

test('login uses a session cookie, refresh restores it and logout requires CSRF', async ({ page }) => {
  const cookie = 'beeos_session=fixture-session; HttpOnly; SameSite=Lax; Path=/'
  const denied = {status:401,json:{error:'账号或密码错误'}}
  await page.route('**/api/v1/session', async route=> {
    const value = await route.request().headerValue('cookie')
    await route.fulfill(value?.includes('fixture-session') ? {json:admin} : denied)
  })
  await page.route('**/api/v1/session/login', route=> {
    const req = route.request()
    return route.fulfill(req.postDataJSON().password === secret
      ? {json:admin, headers:{'Set-Cookie':cookie}} : denied)
  })
  await page.route('**/api/v1/session/logout', route=>route.fulfill({json:{ok:true},
    headers:{'Set-Cookie':'beeos_session=; Path=/; Max-Age=0'}}))
  await page.route('**/api/data',route=>route.fulfill({json:data}))
  await page.goto('/')
  await expect(page).toHaveTitle('iBuild · 系统构建与迭代工作台')
  await expect(page.locator('.access-screen .brand')).toHaveText('iBuild')
  await page.getByLabel('账号').fill('owner')
  await page.getByLabel('密码').fill('incorrect')
  await page.getByRole('button',{name:'登录'}).click()
  await expect(page.getByRole('alert')).toHaveText('账号或密码错误')
  await page.getByLabel('密码').fill(secret)
  const loginRequest = page.waitForRequest('**/api/v1/session/login')
  await page.getByRole('button',{name:'登录'}).click()
  expect((await loginRequest).postDataJSON()).toEqual({username:'owner',password:secret})
  await expect(page.getByRole('link',{name:'体检台'})).toBeVisible()
  await page.reload()
  await expect(page.getByRole('link',{name:'体检台'})).toBeVisible()
  const exposed = await page.evaluate(()=>JSON.stringify([localStorage,sessionStorage,document.cookie,location.href]))
  for (const value of [secret,'fixture-session','csrf-only']) expect(exposed).not.toContain(value)
  await page.route('**/api/v1/users',route=>route.fulfill({json:{users:[]}}))
  await page.route('**/api/v1/organizations',route=>route.fulfill({json:{organizations:[],available_boxes:[]}}))
  await page.getByRole('button',{name:'账号设置'}).click()
  const request = page.waitForRequest('**/api/v1/session/logout')
  await page.getByRole('button',{name:'退出登录'}).click()
  expect((await request).headers()['x-csrf-token']).toBe('csrf-only')
  await expect(page.getByRole('heading',{name:'账号登录'})).toBeVisible()
  await page.reload()
  await expect(page.getByRole('heading',{name:'账号登录'})).toBeVisible()
})

test('workshop requires a platform account including direct links', async ({page})=>{
  await mockSession(page,member)
  const requests:string[]=[]
  await page.route('**/api/workshop',route=>{requests.push('workshop');return route.fulfill({status:403})})
  await page.goto('/')
  await expect(page.locator('.topo-box')).toHaveCount(1)
  await expect(page.getByRole('link',{name:'体检台'})).toHaveCount(0)
  await page.goto('/workshop')
  await expect(page.getByRole('alert')).toContainText('仅对平台管理员开放')
  await expect(page.getByRole('link',{name:'返回 iBuild 工作台'})).toHaveAttribute('href','/')
  expect(requests).toEqual([])
})

test('workshop refuses redirected API responses', async ({ page }) => {
  await mockSession(page, admin)
  let redirected = false
  await page.route('https://external.invalid/**', route => {
    redirected = true
    return route.abort()
  })
  await page.route('**/api/workshop', route => route.fulfill({
    status: 302, headers: { location: 'https://external.invalid/api/workshop' },
  }))
  await page.goto('/workshop')
  await expect(page.getByRole('alert')).toBeVisible()
  expect(redirected).toBe(false)
})

for (const status of [401,403]) {
  test('expired or revoked access clears dashboard data on ' + status, async ({ page }) => {
    await mockSession(page,member)
    await page.goto('/')
    await expect(page.locator('.topo-box')).toHaveCount(1)
    await page.route('**/api/data', route=>route.fulfill({ status, json: { error: '访问被拒绝' } }))
    await page.getByRole('button', { name: '刷新数据' }).click()
    if (status === 401) await expect(page.getByText(/登录已过期/)).toBeVisible()
    else await expect(page.getByRole('alert')).toContainText('访问被拒绝')
    await expect(page.locator('.topo-box')).toHaveCount(0)
  })
}

for (const forced of [false,true]) {
  test('password change revokes the session, forced=' + forced, async ({page})=>{
    await mockSession(page,{...member,must_change_password:forced})
    await page.route('**/api/v1/session/password',route=>route.fulfill({json:{ok:true}}))
    if (forced) {
      await page.goto('/')
      await expect(page.getByRole('heading',{name:'请设置新密码'})).toBeVisible()
      await expect(page.getByRole('banner')).toHaveCount(0)
    } else {
      const dialog=await openSettings(page)
      await expect(dialog.getByRole('tab')).toHaveCount(1)
    }
    await page.getByLabel('当前密码').fill('old-test-password')
    await page.getByLabel('新密码',{exact:true}).fill(secret)
    await page.getByLabel('确认新密码').fill('mismatch-password')
    await page.getByRole('button',{name:'保存新密码'}).click()
    await expect(page.getByRole('alert')).toContainText('不一致')
    await page.getByLabel('确认新密码').fill(secret)
    const request=page.waitForRequest('**/api/v1/session/password')
    await page.getByRole('button',{name:'保存新密码'}).click()
    expect((await request).postDataJSON()).toEqual({current_password:'old-test-password',new_password:secret})
    await expect(page.getByRole('heading',{name:'账号登录'})).toBeVisible()
  })
}

test('org admin manages only their members and may grant acceptance on mobile', async ({page})=>{
  await page.setViewportSize({width:375,height:760})
  await mockSession(page,{...admin,role:'org_admin'})
  const users=[{...member,enabled:true},{...member,username:'hidden',organization_id:'other',enabled:true}]
  await page.route('**/api/v1/users',route=>route.fulfill({json:route.request().method()==='GET'?{users}:{ok:true}}))
  await page.route('**/api/v1/users/id-2',route=>route.fulfill({json:{ok:true}}))
  const dialog=await openSettings(page)
  await expect(dialog.getByRole('tab',{name:'企业管理'})).toHaveCount(0)
  await expect(dialog.getByText('hidden')).toHaveCount(0)
  await dialog.getByRole('button',{name:'新建账号'}).click()
  await dialog.getByLabel('账号',{exact:true}).fill('new-member')
  await dialog.getByLabel('临时密码').fill(secret)
  await dialog.getByLabel('允许人工验收').check()
  const created=page.waitForRequest(r=>r.url().endsWith('/users')&&r.method()==='POST')
  await dialog.getByRole('button',{name:'保存'}).click()
  expect((await created).postDataJSON()).toEqual({username:'new-member',password:secret,role:'member',organization_id:'first',can_decide:true})
  expect((await created).headers()['x-csrf-token']).toBe('csrf-only')
  await dialog.getByRole('button',{name:'编辑 second'}).click()
  await dialog.getByLabel('重置密码').check()
  await dialog.getByLabel('临时密码').fill(secret)
  await dialog.getByLabel('启用账号').uncheck()
  await dialog.getByLabel('允许人工验收').check()
  expect(await dialog.evaluate(el=>el.scrollWidth<=el.clientWidth)).toBe(true)
  const changed=page.waitForRequest('**/api/v1/users/id-2')
  await dialog.getByRole('button',{name:'保存'}).click()
  expect((await changed).postDataJSON()).toEqual({enabled:false,password:secret,can_decide:true})
})

test('a platform administrator configures organizations and grants boxes', async ({page})=>{
  await mockSession(page,admin)
  const org={organization_id:'other',name:'其他企业',boxes:['demo_box'],enabled:true}
  const list={organizations:[org],available_boxes:['demo_box','second_box']}
  await page.route('**/api/v1/users',route=>route.fulfill({json:{users:[admin,member]}}))
  await page.route('**/api/v1/organizations',route=>route.fulfill({json:list}))
  await page.route('**/api/v1/organizations/other',route=>route.fulfill({json:{ok:true}}))
  const dialog=await openSettings(page)
  await expect(dialog.getByText('second')).toBeVisible()
  await expect(dialog.getByRole('button',{name:'编辑 owner'})).toHaveCount(0)
  await dialog.getByRole('tab',{name:'企业管理'}).click()
  await dialog.getByRole('button',{name:'新建企业'}).click()
  await dialog.getByLabel('企业编号').fill('org-2')
  await dialog.getByLabel('企业名称').fill('新企业')
  await dialog.getByLabel('demo_box').check()
  const created=page.waitForRequest(r=>r.url().endsWith('/organizations')&&r.method()==='POST')
  await dialog.getByRole('button',{name:'保存'}).click()
  expect((await created).postDataJSON()).toEqual({organization_id:'org-2',name:'新企业',boxes:['demo_box']})
  await dialog.getByRole('button',{name:'编辑 其他企业'}).click()
  await dialog.getByLabel('demo_box').uncheck()
  await dialog.getByLabel('second_box').check()
  await dialog.getByLabel('启用企业').uncheck()
  const changed=page.waitForRequest('**/api/v1/organizations/other')
  await dialog.getByRole('button',{name:'保存'}).click()
  expect((await changed).postDataJSON()).toEqual({enabled:false,name:'其他企业',boxes:['second_box']})
})
