import { expect, test, type Page } from '@playwright/test'
import type { OrderReport } from '../src/types'
import { box, dashboard } from './fixtures'

const data = dashboard([box('demo_box', '设计盒')])

const order: OrderReport = {
  box_id: 'demo_box', order_id: 'historical', created_at: '2026-10-10T08:00:00Z',
  status: 'completed', acceptance_status: 'rejected', originator: 'test-agent',
  subject_ref: 'sales-order-10', rejection_class: '未满足验收条件',
  artifact_view: 'ddd_design', artifact: { model_elements: { entities: [{ name: '订单明细' }] } },
  op_trace: [{ op_id: 'generate_model_elements', status: 'completed' }],
}
const link = '/?box=' + order.box_id + '&order=' + order.order_id

async function mockData(page: Page) {
  await page.route('**/api/data', route => route.fulfill({ json: data }))
}

test('a rejected historical order keeps its original asset, trace and business context', async ({ page }) => {
  await mockData(page)
  await page.route('**/api/v1/orders/historical/report', route => route.fulfill({ json: order }))
  await page.goto(link)
  const report = page.getByRole('region', { name: '任务履约评测' })
  await expect(report.locator('.badge')).toHaveText('未通过')
  await page.getByRole('button', { name: '查看企业资产' }).click()
  const dialog = page.getByRole('dialog')
  await expect(dialog.locator('strong')).toHaveText('订单明细')
  await expect(dialog).toContainText('未满足验收条件')
  await page.keyboard.press('Escape')
  await report.getByRole('tab', { name: '操作记录' }).click()
  await expect(report).toContainText('generate_model_elements')
  await expect(report).toContainText('未记录插件轨迹')
  await report.getByText('履约详情').click()
  await expect(report).toContainText('sales-order-10')
  await expect(report).toContainText('test-agent')
  await report.getByRole('tab', { name: '异常记录' }).click()
  await expect(report).toContainText('未满足验收条件')
})

test('execution errors and plugin calls appear on the same order without implying rejection', async ({ page }) => {
  await mockData(page)
  const failed: OrderReport = {
    ...order, status: 'failed', acceptance_status: null, rejection_class: null, artifact: null,
    error_reason: '取数超时', op_trace: [{ op_id: 'parse', status: 'failed', error: 'ReadTimeout' }],
    plugin_trace: [{ plugin_id: 'audit', op_id: 'parse', status: 'completed', calls: 1 }],
  }
  await page.route('**/api/v1/orders/historical/report', route => route.fulfill({ json: failed }))
  await page.goto(link)
  const report = page.getByRole('region', { name: '任务履约评测' })
  await expect(report.locator('.badge')).toHaveText('已失败')
  await expect(report).toContainText('履约中止')
  await expect(report.getByRole('button', { name: '查看企业资产' })).toHaveCount(0)
  await report.getByRole('tab', { name: '操作记录' }).click()
  await expect(report.locator('.step')).toContainText(['ReadTimeout', 'audit'])
  await report.getByRole('tab', { name: '异常记录' }).click()
  await expect(report).toContainText('取数超时')
  await expect(report).toContainText('ReadTimeout')
})

test('manual decisions post to the fulfillment order decision endpoint', async ({ page }) => {
  await mockData(page)
  const waiting: OrderReport = {
    ...order,
    order_id: 'order-9',
    status: 'waiting_external',
    acceptance_status: 'rejected',
    waiting_reason: 'acceptance_decision', allowed_actions: ['submit_decision'],
    pending_external: { kind: 'acceptance_decision', question: '这次交付要不要放行？' },
  }
  await page.route('**/api/v1/orders/order-9/report', route => route.fulfill({ json: waiting }))
  await page.route('**/api/v1/orders/order-9/decision', route =>
    route.fulfill({ json: { order: { order_status: 'completed' } } }))
  await page.goto('/?box=demo_box&order=order-9')
  const report = page.getByRole('region', { name: '任务履约评测' })
  await expect(report.getByRole('heading', { name: '待人工判定' })).toBeVisible()
  await report.getByLabel('判定意见').fill('人看过，同意')
  const posted = page.waitForRequest('**/api/v1/orders/order-9/decision')
  await report.getByRole('button', { name: '放行' }).click()
  expect((await posted).postDataJSON()).toEqual({ decision: 'approve', note: '人看过，同意' })
  await expect(report.getByRole('alert')).toHaveCount(0)
})

test('four regions keep separate scroll positions and selections across polling', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 800 })
  await page.clock.install()
  await mockData(page)
  const trace = Array.from({ length: 50 }, (_, i) => ({ op_id: 'step-' + i, status: 'completed' }))
  let reads = 0
  await page.route('**/api/v1/orders/historical/report', route => route.fulfill({ json: {
    ...order, op_trace: trace, plugin_trace: [], originator: 'actor-' + ++reads,
  } }))
  await page.goto(link)
  await expect(page.getByRole('heading', { name: 'IFE｜集成履约环境' })).toBeVisible()
  const [tasks, map, report, access] = await Promise.all(
    ['任务管理', '任务履约', '任务履约评测', '履约 Agent'].map(async name => {
      const region = page.getByRole('region', { name, exact: true })
      await expect(region).toBeInViewport()
      return (await region.boundingBox())!
    })
  )
  expect(tasks.x + tasks.width).toBeLessThan(map.x)
  expect(map.x + map.width).toBeLessThan(report.x)
  expect(map.y + map.height).toBeLessThan(access.y)
  await page.getByRole('tab', { name: '操作记录' }).click()
  const panel = page.locator('.report')
  await expect(panel.locator('.step')).toHaveCount(trace.length)
  await expect(panel).toContainText('无插件执行')
  await panel.evaluate(node => { node.scrollTop = 180 })
  await page.clock.fastForward(16000)
  await page.getByText(/调用记录/).click()
  await expect(page.locator('.access-log')).toContainText('actor-2')
  await expect(page.getByRole('tab', { name: '操作记录' })).toHaveAttribute('aria-selected', 'true')
  await expect(panel).toHaveJSProperty('scrollTop', 180)
  await expect(page.getByRole('region', { name: '任务管理' })).toBeInViewport()
  expect(await page.evaluate(() => window.scrollY)).toBe(0)
})

test('version confirmation uses its own permission, payload and endpoint', async ({ page }) => {
  await mockData(page)
  const waiting: OrderReport = {
    ...order, status: 'waiting_external', acceptance_status: null, waiting_reason: 'version_check',
    allowed_actions: ['confirm_order_version'], pending_external: { kind: 'version_check', reason: '版本已更新' },
  }
  await page.route('**/api/v1/orders/historical/report', route => route.fulfill({ json: waiting }))
  await page.route('**/api/v1/orders/historical/confirm-version', route => route.fulfill({ json: { order: {} } }))
  await page.goto(link)
  await expect(page.getByText(/版本已更新/)).toBeVisible()
  await expect(page.getByRole('button', { name: '放行' })).toHaveCount(0)
  await page.getByLabel('确认说明').fill('已核对版本')
  const posted = page.waitForRequest('**/api/v1/orders/historical/confirm-version')
  await page.getByRole('button', { name: '确认版本' }).click()
  expect((await posted).postDataJSON()).toEqual({ note: '已核对版本' })
})

test('read-only access hides actions and uses the server verdict totals', async ({ page }) => {
  await page.route('**/api/data', route => route.fulfill({ json: { ...data, allowed_actions: [] } }))
  await page.route('**/api/v1/orders/historical/report', route => route.fulfill({ json: {
    ...order, status: 'waiting_external', waiting_reason: 'acceptance_decision', allowed_actions: [],
    acceptance_detail: [{ metric: 'sample', passed: true }],
    acceptance_summary: { applicable: 3, passed: 2 },
  } }))
  await page.goto(link)
  await expect(page.locator('.result-summary')).toContainText('2 / 3 项通过')
  await expect(page.getByRole('button', { name: /放行|拒绝|确认版本|执行履约单|提交任务|提交至/ })).toHaveCount(0)
})

test('execution is offered only when the order permits it', async ({ page }) => {
  await mockData(page)
  await page.route('**/api/v1/orders/historical/report', route => route.fulfill({ json: {
    ...order, status: 'pending', waiting_reason: null, allowed_actions: ['execute_order'],
  } }))
  await page.route('**/api/v1/orders/historical/execute', route => route.fulfill({ json: { order: {} } }))
  await page.goto(link)
  const posted = page.waitForRequest('**/api/v1/orders/historical/execute')
  await page.getByRole('button', { name: '执行履约单' }).click()
  expect((await posted).postDataJSON()).toEqual({})
})
