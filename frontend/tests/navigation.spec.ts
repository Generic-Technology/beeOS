import { expect, test, type Page } from '@playwright/test'
import type { Dashboard, OrderReport } from '../src/types'
import { box, dashboard } from './fixtures'

function demoData(): Dashboard {
  const boxes = [
    box('demo_intake_box', '需求盒'),
    box('demo_analysis_box', '分析盒'),
    box('demo_hub_box', '枢纽盒'),
    box('demo_extra_box', '扩展盒'),
  ]
  return dashboard(boxes)
}

// 使用合成的看板数据，将履约历史与其它用例隔离。
async function withTasks(page: Page) {
  const data = demoData()
  data.tasks = []
  data.recent = []
  for (const item of data.box_stats) {
    item.last_order_at = item.last_order_id = item.last_order_status = item.last_order_acceptance_status = null
  }
  function add(box_id: string, ref: string, label: string, status: string, acceptance_status: string | null) {
    const target = data.box_stats.find(b => b.box_id === box_id)!
    const task_id = 'task-' + data.tasks.length
    const order_id = 'order-' + data.tasks.length
    const at = '2026-12-01T10:0' + data.tasks.length + ':00Z'
    const record: OrderReport = {
      task_id, order_id, box_id, subject_ref: ref, subject_kind: 'requirement', created_at: at,
      status, acceptance_status, originator: label, op_trace: [{ op_id: '处理' + label, status }],
    }
    data.recent.unshift(record)
    data.tasks.unshift({
      task_id, ref, label, kind: 'requirement', at, order_count: 1, state: acceptance_status === 'accepted' ? 'done' : 'failed',
      boxes: [{ order_id, box_id, display_name: target.meta.display_name, at, order_count: 1, status, acceptance_status }],
      items: [],
    })
    Object.assign(target, {
      last_order_id: order_id, last_order_at: at, last_order_status: status, last_order_acceptance_status: acceptance_status,
    })
  }
  add('demo_intake_box', '练习 / 1&2', '错题复习', 'completed', 'rejected')
  add('demo_intake_box', 'exercise-2', '每日计算', 'completed', 'accepted')
  add('demo_analysis_box', 'warehouse', '库区管理', 'completed', 'accepted')
  await page.route('**/api/data', route => route.fulfill({ json: data }))
  await page.route('**/api/v1/orders/*/report', route => {
    const record = data.recent.find(r => route.request().url().endsWith('/' + r.order_id + '/report'))
    return record ? route.fulfill({ json: record }) : route.fulfill({ status: 404 })
  })
  return data
}

test('selected task details show its items and task-scoped fulfillment view', async ({ page }) => {
  const data = await withTasks(page)
  const target = data.tasks.find(t => t.ref === 'warehouse')!
  target.items = [{
    task_item_id: 'item-warehouse', item_key: 'default', item_type: 'run_demo',
    item_name: '库区管理任务子项', item_desc: null, pre_item: [],
    beebox_id: 'demo_analysis_box', item_status: 'completed',
    handoff: null, created_at: '2026-12-01T10:02:00Z',
    updated_at: '2026-12-01T10:02:00Z', finished_at: '2026-12-01T10:02:00Z',
  }]
  await page.goto('/')
  await page.locator('.task-row').filter({ hasText: '库区管理' }).click()
  const card = page.locator('.task-card')
  await expect(card).toHaveCount(1)
  await expect(card).toHaveAttribute('aria-label', '需求详情 库区管理')
  const detail = card.locator('.task-detail')
  await expect(detail.locator('.item-row')).toHaveCount(1)
  await expect(detail.locator('.item-row')).toContainText('库区管理任务子项')
  await expect(detail.locator('.item-row')).toContainText('分析盒')
  await expect(detail.locator('.item-row')).toContainText('已完成')
  await expect(detail.locator('[data-kind="items"] .list-caption')).toContainText('子任务')
  await expect(detail.locator('[data-kind="items"] .list-caption')).toContainText('1 个')
  await expect(detail.locator('.order-row')).toHaveCount(0)
  await expect(page.getByLabel('当前交付范围')).toContainText('需求整体')
  await detail.locator('.item-row').click()
  await expect(page).toHaveURL(/item=item-warehouse/)
  await expect(page.getByLabel('当前交付范围')).toContainText('库区管理任务子项')
  await expect(page.getByRole('region', { name: '业务需求验收' })).toContainText('分析盒')
})

test('the acceptance overview filters requirements before opening a specific trace', async ({ page }) => {
  const data = await withTasks(page)
  await page.goto('/')
  const tasks = page.locator('.task-text')
  const map = page.locator('.topo-box')
  const report = page.getByRole('region', { name: '业务需求验收' })
  await expect(tasks).toHaveText(['库区管理', '每日计算', '错题复习'])
  await expect(map).toHaveCount(data.boxes.length)
  await expect(page.getByText(/调用记录/)).toHaveCount(0)
  await expect(report.getByRole('tab')).toHaveCount(0)
  await report.getByRole('button', { name: /已通过/ }).click()
  await expect(report.getByRole('button', { name: /每日计算/ })).toBeVisible()
  await expect(report).not.toContainText('错题复习')
  await report.getByRole('button', { name: /库区管理/ }).click()
  await expect(page.locator('.task-card')).toContainText('库区管理')
  await expect(map).toHaveCount(1)
  await expect(report).not.toContainText(/操作记录|异常记录/)
  await report.getByRole('button', { name: /分析盒/ }).click()
  await report.locator('summary').filter({ hasText: '操作记录' }).click()
  await expect(report.getByText('处理库区管理')).toBeVisible()
  await expect(report.locator('summary').filter({ hasText: '异常记录' })).toHaveCount(0)
})

test('mobile acceptance filtering preserves the current search and stays in the acceptance panel', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await withTasks(page)
  await page.goto('/')
  const nav = page.locator('.mobile-nav')
  await nav.getByRole('button', { name: '业务需求管理' }).click()
  await page.getByLabel('搜索需求').fill('需求盒')
  await nav.getByRole('button', { name: '业务需求验收' }).click()
  const report = page.getByRole('region', { name: '业务需求验收' })
  await expect(report).toContainText('1 / 2 项需求已通过')
  await report.getByRole('button', { name: /已通过/ }).click()
  await expect(report.getByRole('button', { name: /每日计算/ })).toBeVisible()
  await expect(report).not.toContainText(/库区管理|错题复习/)
  await report.getByRole('button', { name: '返回验收汇总' }).click()
  await expect(report).toContainText('1 / 2 项需求已通过')
  await report.getByRole('button', { name: /未通过/ }).click()
  await report.getByRole('button', { name: /错题复习/ }).click()
  await expect(report.locator('.scope-title')).toBeVisible()
  await expect(report.locator('.scope-title')).toContainText('错题复习未通过')
  await report.locator('.delivery-row').click()
  await expect(report.locator('details').filter({ hasText: '异常记录' })).toHaveJSProperty('open', true)
  await report.getByRole('button', { name: '返回需求验收' }).click()
  await report.getByRole('button', { name: '返回需求列表' }).click()
  await expect(report.locator('.delivery-row')).toHaveCount(1)
  await expect(report.locator('.delivery-row')).toContainText('错题复习')
  await report.getByRole('button', { name: '返回验收汇总' }).click()
  await expect(report).toContainText('1 / 2 项需求已通过')
})

test('a verdict list survives reload and browser history on mobile', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 720 })
  await withTasks(page)
  await page.goto('/')
  await page.getByRole('button', { name: '业务需求验收', exact: true }).click()
  const report = page.getByRole('region', { name: '业务需求验收' })
  await report.getByRole('button', { name: /已通过/ }).click()
  await page.reload()
  await expect(report.locator('.delivery-row')).toHaveCount(2)
  await report.getByRole('button', { name: /库区管理/ }).click()
  await expect(report.locator('.scope-title')).toContainText('库区管理')
  await page.goBack()
  await expect(report.locator('.delivery-row')).toHaveCount(2)
  await expect(report).not.toContainText('错题复习')
  await page.goBack()
  await expect(report.locator('.overview')).toContainText('2 / 3 项需求已通过')
})

test('a saved link upgrades in place and preserves the original task, filters and hash', async ({ page }) => {
  await withTasks(page)
  await page.goto('/?order=order-2')
  await expect(page.locator('.order-header')).toContainText('分析盒')
  const previous = page.url()
  const query = new URLSearchParams({
    task: '练习 / 1&2', kind: 'requirement', box: 'demo_intake_box', run: 'order-0', filter: 'a&b',
  })
  await page.goto('/?' + query + '#details')
  await expect(page.locator('.topo-box[data-box=demo_intake_box]')).toContainText('未通过')
  const url = new URL(page.url())
  expect(Object.fromEntries(url.searchParams)).toEqual({
    task: '练习 / 1&2', kind: 'requirement', box: 'demo_intake_box', order: 'order-0', filter: 'a&b',
  })
  expect(url.hash).toBe('#details')
  await page.goBack()
  await expect(page).toHaveURL(previous)
})

test('order-only links select the matching box and an explicit order wins over a legacy ID', async ({ page }) => {
  await withTasks(page)
  await page.goto('/?run=order-0')
  await expect(page).toHaveURL('/?order=order-0')
  await expect(page.locator('.order-header')).toContainText('需求盒')
  await expect(page.getByRole('region', { name: '业务需求验收' })).toContainText('未通过')
  await page.goto('/?run=order-0&order=order-1')
  await expect(page).toHaveURL('/?order=order-1')
  await expect(page.locator('.order-header')).toContainText('已通过')
})

test('opening a historical asset selects and downloads the corresponding order', async ({ page }) => {
  const data = await withTasks(page)
  const historical = data.recent.find(r => r.order_id === 'order-0')!
  historical.artifact = { document: '原始内容' }
  historical.artifact_view = 'generic'
  await page.route('**/api/v1/boxes/demo_intake_box/artifacts', route =>
    route.fulfill({ json: { artifacts: [historical] } }))
  await page.route('**/api/v1/assets**', route => route.fulfill({ json:
    /type=(system|data)/.test(route.request().url()) ? { items: [] } : {
      items: [{ asset_type: 'document', name: '历史资产', status: 'completed', acceptance_status: 'accepted',
        source: { order_id: 'order-0', box_id: 'demo_intake_box' }, created_at: '2026-12-01T10:00:00Z' }],
    },
  }))
  await page.goto('/?box=demo_intake_box')
  await expect(page.locator('.overview')).toContainText('2 / 3 项需求已通过')
  await page.getByRole('button', { name: '企业资产', exact: true }).click()
  const types = page.getByRole('tablist', { name: '企业资产类型' })
  await expect(types.getByRole('tab')).toHaveText(['系统资产', '数据资产', '文档资产'])
  await expect(types.getByRole('tab', { selected: true })).toHaveText('系统资产')
  await expect(page.locator('.asset-type-empty')).toContainText('暂无已登记系统资产')
  await page.getByRole('tab', { name: '数据资产' }).click()
  await expect(page.locator('.asset-type-empty')).toContainText('暂无已登记数据资产')
  await page.getByRole('tab', { name: '文档资产' }).click()
  await page.locator('.asset-row').click()
  await expect(page).toHaveURL('/?box=demo_intake_box&order=order-0')
  const dialog = page.getByRole('dialog')
  await expect(dialog).toContainText('原始内容')
  const download = page.waitForEvent('download')
  await dialog.getByRole('button', { name: '下载 JSON' }).click()
  expect((await download).suggestedFilename()).toBe('demo_intake_box-order-0.json')
})

test('task filters and shared URLs keep a historical order separate from the latest one', async ({ page }) => {
  const data = await withTasks(page)
  await page.goto('/')
  const math = page.locator('[data-box=demo_intake_box]')
  await expect(math).toContainText('已通过')
  const search = page.getByLabel('搜索需求')
  await search.fill('exercise-2')
  await expect(page.locator('.task-text')).toHaveText(['每日计算'])
  await page.getByLabel('筛选需求').selectOption('failed')
  await expect(page.getByText('没有匹配的需求')).toBeVisible()
  await search.clear()
  await expect(page.locator('.task-text')).toHaveText(['错题复习'])
  await page.locator('.task-row').click()
  const selected = page.url()
  const params = new URL(selected).searchParams
  expect(params.get('task_id')).toBe('task-0')
  expect(params.has('task')).toBe(false)
  await page.reload()
  await expect(page.locator('.task-row[aria-pressed=true]')).toContainText('错题复习')
  await expect(page.locator('.topo-box')).toHaveCount(1)
  await expect(math).toContainText('未通过')
  await expect(page.getByRole('region', { name: '业务需求验收' })).toContainText('已失败')
  await expect(page.locator('.scope-title')).toContainText('错题复习')
  await page.getByRole('button', { name: '取消需求选择' }).click()
  await expect(page.locator('.topo-box')).toHaveCount(data.boxes.length)
  await expect(math).toContainText('已通过')
  await page.goBack()
  await expect(page).toHaveURL(selected)
  await expect(math).toContainText('未通过')
  await page.goForward()
  await expect(math).toContainText('已通过')
})

test('ambiguous business references require a choice and cannot mix task records', async ({ page }) => {
  const data = await withTasks(page)
  data.tasks[1].ref = data.tasks[0].ref
  data.recent[1].subject_ref = data.tasks[0].ref
  await page.goto('/?task=warehouse&kind=requirement')
  await expect(page.getByRole('heading', { name: /多个需求/ })).toBeVisible()
  await expect(page.locator('.order-header')).toHaveCount(0)
  await page.getByRole('button', { name: /每日计算/ }).click()
  await expect(page).toHaveURL('/?task_id=task-1')
  await expect(page.locator('.scope-title')).toContainText('每日计算')
  await page.goto('/?task=warehouse&kind=requirement&run=order-2')
  await expect(page.locator('.task-card')).toContainText('库区管理')
  await expect(page.locator('.facts')).toContainText('库区管理')
  await page.goto('/?task_id=task-1&order=order-2')
  await expect(page.getByRole('alert')).toContainText('交付记录与所选需求不匹配')
  await page.goto('/?task_id=unknown&task=warehouse')
  await expect(page.getByRole('heading', { name: '未找到对应需求' })).toBeVisible()
  await expect(page.locator('.order-header')).toHaveCount(0)
})

test('all five task states follow the dashboard even when the latest order disagrees', async ({ page }) => {
  const data = await withTasks(page)
  data.tasks[0].state = 'waiting'
  data.tasks[1].state = 'cancelled'
  data.tasks[2].state = 'in_progress'
  await page.goto('/')
  const filter = page.getByLabel('筛选需求')
  for (const [state, label] of [['waiting','等待处理'],['cancelled','已取消'],['in_progress','交付中']]) {
    await filter.selectOption(state)
    await expect(page.locator('.task-row')).toContainText(label)
  }
  await filter.selectOption('done')
  await expect(page.locator('.task-row')).toHaveCount(0)
})

test('acceptance follows the visible requirements without implicitly opening an order', async ({page}) => {
  const data = await withTasks(page)
  data.tasks[0].creator_type = 'agent'
  data.tasks[0].creator_id = 'previous-user'
  data.recent[0].creator_type = 'agent'
  data.recent[0].creator_id = 'previous-user'
  const requests: string[] = []
  page.on('request', request=>{ if (request.url().endsWith('/report')) requests.push(request.url()) })
  await page.goto('/')
  const report = page.getByRole('region',{name:'业务需求验收'})
  await expect(report).toContainText('2 / 3 项需求已通过')
  await expect(report.locator('.donut')).toHaveText('67%')
  await expect(report.locator('.verdict-count').filter({hasText:'未通过'})).toContainText('1 项')
  await expect(page.locator('.agent-access-tile')).toHaveCount(0)
  await page.getByLabel('筛选需求').selectOption('done')
  await expect(report).toContainText('2 / 2 项需求已通过')
  await page.getByLabel('搜索需求').fill('warehouse')
  await expect(report).toContainText('1 / 1 项需求已通过')
  await page.locator('.task-row').click()
  await expect(report.locator('.scope-title')).toContainText('库区管理已通过')
  await expect(report.locator('.delivery-row')).toHaveCount(1)
  await expect(page.locator('.agent-access-tile')).toHaveCount(0)
  await page.getByRole('button', {name:'取消需求选择'}).click()
  await expect(report).toContainText('1 / 1 项需求已通过')
  await page.locator('.task-row').click()
  await page.getByLabel('搜索需求').fill('练习')
  await expect(report).toContainText('当前筛选范围内暂无需求')
  await expect(report.locator('.donut')).toHaveCount(0)
  await page.getByLabel('筛选需求').selectOption('')
  await expect(report).toContainText('0 / 1 项需求已通过')
  await page.locator('.task-row').click()
  await expect(report.locator('.scope-title')).toContainText('错题复习未通过')
  expect(requests).toEqual([])
  await expect(report.getByRole('tab')).toHaveCount(0)
  await expect(report.locator('.delivery-row')).toHaveCount(1)
  await report.locator('.delivery-row').click()
  await expect(report.locator('details').filter({hasText:'异常记录'})).toHaveJSProperty('open', true)
  await report.getByRole('button',{name:'返回需求验收'}).click()
  await expect(report.locator('.scope-title')).toContainText('错题复习未通过')
  await report.getByRole('button',{name:'返回验收汇总'}).click()
  await expect(report).toContainText('0 / 1 项需求已通过')
})

test('two items using one flow keep separate results and never inherit a sibling order', async ({page}) => {
  const data = await withTasks(page)
  const task = data.tasks[0]
  const flow = task.boxes[0]
  task.items = ['a','b','c'].map((id,i)=>({
    task_item_id:id, item_key:id, item_name:'步骤 ' + id, item_type:'process',
    pre_item:[], beebox_id:flow.box_id, item_status:i===2?'pending':'completed',
    latest_order:i===2? null : {...flow, task_item_id:id, order_id:'attempt-' + id, order_count:2,
      acceptance_status:i===0?'rejected':'accepted'},
  }))
  data.tasks = [task]
  data.recent = []
  await page.route('**/api/v1/orders/attempt-a/report', route => route.fulfill({json:{
    ...flow, task_item_id:'a', task_id:task.task_id, order_id:'attempt-a', created_at:task.at,
    acceptance_status:'rejected', acceptance_detail:[{metric:'验证 A',passed:false}],
  }}))
  await page.goto('/')
  const report = page.getByRole('region',{name:'业务需求验收'})
  await expect(report).toContainText('0 / 1 项需求已通过')
  await page.locator('.task-row').click()
  await expect(report.locator('.scope-title')).toContainText('未通过')
  await expect(page.locator('.topo-box')).toContainText('未通过')
  await expect(report.locator('.delivery-row .badge')).toHaveText(['未通过','已通过','待验收'])
  await page.locator('.task-item-nav').first().click()
  await expect(report).toContainText('验证 A')
  await expect(page.locator('.topo-box')).toContainText('未通过')
  await page.locator('.task-item-nav').last().click()
  await expect(report).toContainText('当前子任务暂无验收结果')
  await expect(report).not.toContainText('验证 A')
  await expect(page.locator('.topo-box')).toContainText('未运行')
  await page.goto('/?task_id=' + task.task_id + '&item=b&order=attempt-a')
  await expect(page.getByRole('alert')).toContainText('交付记录与所选子任务不匹配')
  await expect(report).not.toContainText('验证 A')
})

test('completed without verdict, waiting for a decision and failed before acceptance are distinct', async ({page}) => {
  const data = await withTasks(page)
  data.tasks[0].boxes[0].acceptance_status = null
  data.tasks[1].state = 'waiting'
  Object.assign(data.tasks[1].boxes[0],{status:'waiting_external',acceptance_status:'rejected'})
  Object.assign(data.tasks[2].boxes[0],{status:'failed',acceptance_status:null})
  await page.goto('/')
  const report = page.getByRole('region', { name: '业务需求验收' })
  for (const [status,count] of [['已通过',0], ['未通过',0], ['待验收',2], ['交付失败',1], ['已取消',0]] as const) {
    const button = report.getByRole('button', { name: new RegExp(status) })
    await expect(button).toContainText(count + ' 项')
    await expect(button).toBeEnabled({ enabled: count > 0 })
  }
  await report.getByRole('button', { name: /待验收/ }).click()
  await expect(report.getByRole('button', { name: /库区管理|每日计算/ })).toHaveCount(2)
  await expect(report).not.toContainText('错题复习')
  await report.getByRole('button', { name: '返回验收汇总' }).click()
  await report.getByRole('button', { name: /交付失败/ }).click()
  await expect(report.getByRole('button', { name: /错题复习/ })).toBeVisible()
})
