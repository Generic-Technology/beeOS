import { expect, test, type Page } from '@playwright/test'
import { box, dashboard, entry, order } from './fixtures'

const planner = box('planner', '需求分析', { task_entries: [entry({ task_type: 'plan_system' })] })
const worker = box('worker', '工程生成', { task_entries: [entry({ task_type: 'delivery_system_scaffold' })] })
const plan = {
  valid: true,
  items: [
    { item_key: 'requirement', box_id: 'planner', box_task: 'plan_system', ready: true },
    { item_key: 'scaffold', box_id: 'worker', box_task: 'delivery_system_scaffold', ready: false },
  ],
}

async function openComposer(page: Page, data = dashboard([box('other', '普通流程'), worker, planner])) {
  await page.route('**/api/data', route => route.fulfill({ json: data }))
  await page.route('**/api/v1/tasks/check', route => route.fulfill({ json: plan }))
  await page.route('**/api/v1/tasks', route => route.fulfill({ status: 503, json: { error: '服务暂不可用' } }))
  await page.goto('/')
  if (page.viewportSize()!.width < 600) await page.getByRole('button', { name: '业务需求管理' }).click()
  await page.getByRole('region', { name: '业务需求管理' }).getByRole('button', { name: '提交需求' }).click()
  return page.getByRole('dialog')
}

test('delivery preview uses the advertised planner, hides workers and submits the checked body idempotently', async ({ page }) => {
  const dialog = await openComposer(page)
  const select = dialog.getByLabel('需求交付流程')
  await expect(select).toHaveValue('planner')
  await expect(select.getByRole('option')).toHaveText(['普通流程', '系统构建与迭代'])
  await select.selectOption('other')
  await expect(dialog.getByLabel('需求参数 · JSON')).toBeVisible()
  await select.selectOption('planner')
  await dialog.getByLabel('系统名称').fill(' 档案管理 ')
  await dialog.getByLabel('业务需求').fill(' 归档项目 ')
  const check = page.waitForRequest('**/api/v1/tasks/check')
  await dialog.getByRole('button', { name: '预览交付计划' }).click()
  const body = (await check).postDataJSON()
  expect(body).toEqual({
    execute: true, biz_id: expect.any(String), biz_type: 'system_delivery', task_type: 'system_delivery',
    task_name: '档案管理', task_content: '归档项目', box_id: 'planner', box_task: 'plan_system',
    payload: { name: '档案管理', requirement: '归档项目', template: 'basic_system', goal: 'verify', customize: false },
  })
  await expect(dialog.getByRole('listitem')).toHaveText(['需求分析', '工程生成'])
  const confirm = dialog.getByRole('button', { name: '确认提交' })
  for (let attempt = 0; attempt < 2; attempt++) {
    const submission = page.waitForRequest('**/api/v1/tasks')
    await confirm.click()
    const posted = await submission
    expect(posted.postDataJSON()).toEqual(body)
    expect(posted.headers()['idempotency-key']).toBe(body.biz_id)
    await expect(dialog.getByRole('alert')).toHaveText('服务暂不可用')
  }
  await dialog.getByLabel('业务需求').fill('新增归档功能')
  await expect(confirm).toHaveCount(0)
  await expect(dialog.getByRole('listitem')).toHaveCount(0)
  const revised = page.waitForRequest('**/api/v1/tasks/check')
  await dialog.getByRole('button', { name: '预览交付计划' }).click()
  expect((await revised).postDataJSON().biz_id).not.toBe(body.biz_id)
})

test('factory profile previews and submits a new project without mixing in existing systems', async ({ page }) => {
  const dialog = await openComposer(page)
  const profile = dialog.getByLabel('业务项目')
  await expect(profile).toHaveValue('')
  await profile.selectOption('factory-base')
  await expect(dialog.getByLabel('系统名称')).toHaveValue('AI 工厂经营管理系统')
  await expect(dialog.getByLabel('业务需求')).toHaveValue(/客户、供应商和产品/)
  await expect(dialog.getByText(/不接入 ERP/)).toBeVisible()
  await dialog.getByLabel('交付目标').selectOption('release')
  const check = page.waitForRequest('**/api/v1/tasks/check')
  await dialog.getByRole('button', { name: '预览交付计划' }).click()
  const body = (await check).postDataJSON()
  expect(body.payload).toMatchObject({ template: 'basic_system', profile: 'factory-base', goal: 'release', customize: false })
  const submit = page.waitForRequest('**/api/v1/tasks')
  const confirm = dialog.getByRole('button', { name: '确认提交' })
  await confirm.click()
  expect((await submit).postDataJSON()).toEqual(body)
  await dialog.getByLabel('系统模板').selectOption('crm')
  await expect(confirm).toHaveCount(0)
  await expect(profile).toHaveCount(0)
  await expect(dialog.getByLabel('系统名称')).toHaveValue('')
  await dialog.getByLabel('系统模板').selectOption('basic_system')
  await expect(profile).toHaveValue('')
  await dialog.getByLabel('系统名称').fill('自定义名称')
  await profile.selectOption('factory-ai-system')
  await dialog.getByRole('checkbox').check()
  await dialog.getByLabel('已有工程编号').fill('ab'.repeat(16))
  await expect(profile).toHaveCount(0)
  await expect(dialog.getByLabel('系统名称')).toHaveValue('自定义名称')
  await expect(dialog.getByLabel('业务需求')).toHaveValue('')
  await dialog.getByLabel('业务需求').fill('维护已有工程')
  const baseline = page.waitForRequest('**/api/v1/tasks/check')
  await dialog.getByRole('button', { name: '预览交付计划' }).click()
  expect((await baseline).postDataJSON().payload).not.toHaveProperty('profile')
})

test('factory management updates show a bound file preview and disable coding until the baseline is removed', async ({ page }) => {
  await page.setViewportSize({ width: 380, height: 700 })
  const dialog = await openComposer(page)
  const profile = dialog.getByLabel('业务项目')
  await profile.selectOption('factory-ai-system')
  await expect(dialog.getByText(/默认使用业务规则/)).toBeVisible()
  await expect(dialog.getByLabel('业务需求')).toHaveValue(/经营驾驶舱/)
  const goal = dialog.getByLabel('交付目标')
  await goal.selectOption('generate')
  const base = dialog.getByLabel('已有工程编号')
  await base.fill('AB'.repeat(16))
  await expect(goal).toHaveValue('verify')
  await expect(dialog.getByRole('checkbox')).toBeDisabled()
  await goal.selectOption('release')
  const changes = { created: ['backend/' + 'a'.repeat(120) + '.java'], updated: ['system.manifest.json'], preview_sha256: '7'.repeat(64) }
  await page.route('**/api/v1/tasks/check', route => route.fulfill({ json: { ...plan, changes } }))
  const check = page.waitForRequest('**/api/v1/tasks/check')
  await dialog.getByRole('button', { name: '预览交付计划' }).click()
  const body = (await check).postDataJSON()
  expect(body.payload).toMatchObject({ template: 'basic_system', profile: 'factory-ai-system', base_id: 'ab'.repeat(16), goal: 'release', customize: false })
  await dialog.getByText('增量变更 · 新增 1 个文件，修改 1 个文件').click()
  await expect(dialog.locator('code')).toHaveText(['新增 ' + changes.created[0], '修改 system.manifest.json'])
  expect(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
  const submit = page.waitForRequest('**/api/v1/tasks')
  await dialog.getByRole('button', { name: '确认提交' }).click()
  expect((await submit).postDataJSON()).toEqual({ ...body, payload: { ...body.payload, preview_sha256: changes.preview_sha256 } })
  await base.clear()
  await expect(dialog.getByRole('checkbox')).toBeEnabled()
  await expect(dialog.getByText(/增量变更/)).toHaveCount(0)
  await expect(dialog.getByRole('button', { name: '确认提交' })).toHaveCount(0)
})

test('delivery supports local release of a customized baseline, validates inputs and honors submit-only access', async ({ page }) => {
  await page.setViewportSize({ width: 380, height: 700 })
  const dialog = await openComposer(page, dashboard([planner, worker], { allowed_actions: ['submit_task', 'check_intake'] }))
  await expect(dialog.getByText(/履约单将等待执行/)).toBeVisible()
  await dialog.getByLabel('系统名称').fill('仓储系统')
  await dialog.getByLabel('业务需求').fill('按批次盘点')
  await dialog.getByLabel('系统模板').selectOption('wms')
  const goal = dialog.getByLabel('交付目标')
  const customize = dialog.getByRole('checkbox')
  await goal.selectOption('generate')
  await expect(customize).toBeDisabled()
  await goal.selectOption('release')
  await expect(dialog.getByText(/不部署到生产环境/)).toBeVisible()
  await customize.check()
  const base = dialog.getByLabel('已有工程编号')
  await base.fill('invalid')
  const preview = dialog.getByRole('button', { name: '预览交付计划' })
  await preview.click()
  await expect(dialog.getByRole('alert')).toContainText('工程编号')
  await base.fill('AB'.repeat(16))
  await page.route('**/api/v1/tasks/check', route =>
    route.fulfill({ status: 403, json: { error: '无权使用此工程' } }), { times: 1 })
  await preview.click()
  await expect(dialog.getByRole('alert')).toHaveText('无权使用此工程')
  await expect(dialog.getByRole('button', { name: '确认提交' })).toHaveCount(0)
  const check = page.waitForRequest('**/api/v1/tasks/check')
  await preview.click()
  const request = (await check).postDataJSON()
  expect(request.execute).toBe(false)
  expect(request.payload).toEqual({
    name: '仓储系统', requirement: '按批次盘点', template: 'wms', goal: 'release', customize: true, base_id: 'ab'.repeat(16),
  })
  await expect(dialog.getByRole('listitem')).toHaveCount(2)
  await expect(dialog.getByRole('list')).toBeInViewport()
  expect(await dialog.evaluate(el => el.scrollWidth <= el.clientWidth)).toBe(true)
  await page.route('**/api/v1/tasks', route => route.fulfill({ json: {
    task_id: 'pending', orders: [{ task_item_id: 'first', order_id: 'waiting' }],
    items: [{ task_item_id: 'first', item_key: 'requirement' }, { task_item_id: 'next', item_key: 'scaffold' }],
  } }))
  await dialog.getByRole('button', { name: '确认提交' }).click()
  await expect(dialog).toHaveCount(0)
  await expect(page).toHaveURL('/?task_id=pending&box=planner&order=waiting')
})

test('internal workers alone cannot be submitted as direct tasks', async ({ page }) => {
  const dialog = await openComposer(page, dashboard([worker]))
  await expect(dialog.getByRole('alert')).toContainText('没有可用的需求入口')
  await expect(dialog.getByRole('combobox')).toHaveCount(0)
  await expect(dialog.getByRole('button', { name: '提交需求' })).toHaveCount(0)
})

test('delivery opens the last reported step, copies its project ID and downloads an inspected archive', async ({ page }) => {
  await page.addInitScript(() => {
    let copied = ''
    Object.defineProperty(navigator, 'clipboard', { value: {
      writeText: async (text: string) => { copied = text },
      readText: async () => copied,
    } })
  })
  const inspection = box('inspector', '发布包巡检', { task_entries: [entry({ task_type: 'delivery_inspection' })] })
  const data = dashboard([inspection, worker, planner])
  const dialog = await openComposer(page, data)
  await page.route('**/api/v1/tasks/check', route => route.fulfill({ json: {
    valid: true, items: [...plan.items, { item_key: 'inspection', box_id: 'inspector', box_task: 'delivery_inspection', ready: false }],
  } }))
  await dialog.getByLabel('系统名称').fill('客户系统')
  await dialog.getByLabel('业务需求').fill('查看客户信息')
  await dialog.getByLabel('系统模板').selectOption('crm')
  await dialog.getByLabel('交付目标').selectOption('release')
  await dialog.getByRole('button', { name: '预览交付计划' }).click()

  const project = 'a'.repeat(32)
  await page.route('**/api/v1/tasks', route => {
    const at = '2026-12-01T10:00:00Z'
    data.tasks.push({
      task_id: 'built', label: '客户系统', kind: 'system_delivery', ref: 'crm', at,
      state: 'done', order_count: 2, items: [
        { task_item_id: 'first', item_key: 'requirement', item_type: 'plan_system', beebox_id: 'planner',
          item_status: 'completed', pre_item: [] },
        { task_item_id: 'second', item_key: 'inspection', item_type: 'delivery_inspection', beebox_id: 'inspector',
          item_status: 'completed', pre_item: ['requirement'] },
      ],
      boxes: [{ order_id: 'result', box_id: 'inspector', display_name: '发布包巡检', at, order_count: 1,
        status: 'completed', acceptance_status: 'accepted' }],
    })
    return route.fulfill({ json: {
      task_id: 'built', items: [{ task_item_id: 'second', item_key: 'inspection' }, { task_item_id: 'first', item_key: 'requirement' }],
      orders: [{ task_item_id: 'first', order_id: 'start' }, { task_item_id: 'second', order_id: 'result' }],
    } })
  })
  await page.route('**/api/v1/orders/result/report', route => route.fulfill({ json: order({
    task_id: 'built', order_id: 'result', box_id: 'inspector', artifact_view: 'system_delivery',
    can_download_package: true,
    artifact: { project_id: project, summary: '本地源码包检查通过', stage: 'inspection', ok: true,
      template: 'crm', scope: 'template_build', archive_sha256: 'f'.repeat(64) },
  }) }))
  await page.route('**/api/v1/orders/result/package**', route => route.fulfill({
    headers: { 'Content-Disposition': 'attachment; filename=source.zip' }, contentType: 'application/zip', body: 'source',
  }))
  await dialog.getByRole('button', { name: '确认提交' }).click()
  await expect(page).toHaveURL('/?task_id=built&box=inspector&order=result')
  await expect(page.locator('.topo-box')).toHaveText([/需求分析/, /发布包巡检/])
  const outcome = page.getByRole('region', { name: '系统交付结果' })
  await expect(outcome).toContainText('本地源码包检查通过')
  await expect(outcome).toContainText('客户关系管理（CRM）')
  await expect(outcome).toContainText(project)
  await outcome.getByRole('button', { name: '复制工程编号' }).click()
  await expect(outcome.getByRole('status')).toHaveText('已复制')
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(project)
  const download = page.waitForEvent('download')
  await expect(outcome.getByRole('link', { name: '下载源码包' })).toHaveAttribute('href', '/api/v1/orders/result/package?download=1')
  await outcome.getByRole('link', { name: '下载源码包' }).click()
  expect((await download).suggestedFilename()).toBe('source.zip')
})

test('failed inspections, uninspected, missing or unauthorized archives do not offer downloads', async ({ page }) => {
  await page.route('**/api/data', route => route.fulfill({ json: dashboard([worker]) }))
  for (const { can_download_package, ...artifact } of [
    { can_download_package: true, stage: 'inspection', ok: false, archive_sha256: 'f'.repeat(64) },
    { can_download_package: true, stage: 'deployment', ok: true, archive_sha256: 'f'.repeat(64) },
    { can_download_package: true, stage: 'inspection', ok: true },
    { can_download_package: false, stage: 'inspection', ok: true, archive_sha256: 'f'.repeat(64) },
  ]) {
    await page.route('**/api/v1/orders/result/report', route => route.fulfill({ json: order({
      order_id: 'result', box_id: 'worker', artifact_view: 'system_delivery', can_download_package,
      artifact: { ...artifact, summary: '尚未提供可下载的源码包' },
    }) }))
    await page.goto('/?box=worker&order=result')
    await expect(page.getByText('尚未提供可下载的源码包')).toBeVisible()
    await expect(page.getByRole('link', { name: '下载源码包' })).toHaveCount(0)
  }
})
