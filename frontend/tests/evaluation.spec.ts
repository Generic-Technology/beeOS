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
  const report = page.getByRole('region', { name: '业务需求验收' })
  await expect(report.locator('.badge')).toHaveText('未通过')
  await expect(report.getByRole('button', { name: '查看企业资产' })).toHaveCount(0)
  await expect(report.getByRole('tab')).toHaveCount(0)
  const exceptions = report.locator('details').filter({ hasText: '异常记录' })
  await expect(exceptions).toHaveJSProperty('open', true)
  await expect(exceptions.getByText('未满足验收条件')).toBeVisible()
  const trace = report.locator('details').filter({ hasText: '操作记录' })
  const facts = report.locator('details').filter({ hasText: '交付详情' })
  await expect(trace).toHaveJSProperty('open', false)
  await expect(facts).toHaveJSProperty('open', false)
  await trace.locator('summary').click()
  await expect(trace.getByText('generate_model_elements')).toBeVisible()
  await expect(trace.getByText('未记录插件轨迹')).toBeVisible()
  await facts.locator('summary').click()
  await expect(facts.getByText('sales-order-10')).toBeVisible()
  await expect(facts.getByText('test-agent')).toBeVisible()
  await expect(trace).toHaveJSProperty('open', true)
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
  const report = page.getByRole('region', { name: '业务需求验收' })
  await expect(report.locator('.badge')).toHaveText('已失败')
  await expect(report).toContainText('交付中止')
  await expect(report.getByRole('button', { name: '查看企业资产' })).toHaveCount(0)
  const exceptions = report.locator('details').filter({ hasText: '异常记录' })
  await expect(exceptions).toHaveJSProperty('open', true)
  await expect(exceptions.getByText('取数超时')).toBeVisible()
  await expect(exceptions.getByText('ReadTimeout')).toBeVisible()
  await report.locator('summary').filter({ hasText: '操作记录' }).click()
  await expect(report.locator('.step')).toContainText(['ReadTimeout', 'audit'])
})

test('an accepted delivery keeps earlier exceptions available but collapsed', async ({ page }) => {
  await mockData(page)
  await page.route('**/api/v1/orders/historical/report', route => route.fulfill({ json: {
    ...order, acceptance_status: 'accepted', rejection_class: null, exception_count: 2,
  } }))
  await page.goto(link)
  const report = page.getByRole('region', { name: '业务需求验收' })
  await expect(report.locator('.order-header')).toContainText('已通过')
  const exceptions = report.locator('details').filter({ hasText: '异常记录' })
  await expect(exceptions).toHaveJSProperty('open', false)
  await expect(exceptions.locator('summary')).toContainText('2')
  await exceptions.locator('summary').click()
  await expect(exceptions).toHaveJSProperty('open', true)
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
  const report = page.getByRole('region', { name: '业务需求验收' })
  await expect(report.getByRole('heading', { level: 3 }).first()).toHaveText('待人工判定')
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
  await expect(page.getByRole('heading', { name: '系统构建与迭代工作台' })).toBeVisible()
  const [tasks, map, report, access] = await Promise.all(
    ['业务需求管理', '业务需求交付', '业务需求验收', 'Agent'].map(async name => {
      const region = page.getByRole('region', { name, exact: true })
      await expect(region).toBeInViewport()
      return (await region.boundingBox())!
    })
  )
  expect(tasks.x + tasks.width).toBeLessThan(map.x)
  expect(map.x + map.width).toBeLessThan(report.x)
  expect(map.y + map.height).toBeLessThan(access.y)
  const panel = page.locator('.report')
  const operations = panel.locator('details').filter({ hasText: '操作记录' })
  const exceptions = panel.locator('details').filter({ hasText: '异常记录' })
  await operations.locator('summary').click()
  await exceptions.locator('summary').click()
  await expect(panel.locator('.step')).toHaveCount(trace.length)
  await expect(panel).toContainText('无插件执行')
  await panel.evaluate(node => { node.scrollTop = 180 })
  await page.clock.fastForward(16000)
  await expect(panel.locator('.facts')).toContainText('actor-2')
  await expect(operations).toHaveJSProperty('open', true)
  await expect(exceptions).toHaveJSProperty('open', false)
  await expect(panel).toHaveJSProperty('scrollTop', 180)
  await expect(page.getByRole('region', { name: '业务需求管理' })).toBeInViewport()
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
  await expect(page.getByRole('button', { name: /放行|拒绝|确认版本|执行履约单|提交需求|提交至/ })).toHaveCount(0)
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
