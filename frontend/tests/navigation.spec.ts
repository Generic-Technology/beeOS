import { expect, test, type Page } from '@playwright/test'
import type { Dashboard, Run } from '../src/types'

// Keep the real registry and its topology. The test history is isolated from
// tasks created by other tests, including the latest status on each box.
async function withTasks(page: Page) {
  const data: Dashboard = await (await page.request.get('/api/data')).json()
  data.fulfillment_scopes.empty = []
  data.fulfillment_scope_names.empty = '空范围'
  data.tasks = []
  data.recent = []
  for (const box of data.box_stats) {
    box.last_run_at = box.last_run_id = box.last_run_status = box.last_run_state = null
  }
  function add(box_id: string, ref: string, label: string, status: string, acceptance_status: string | null) {
    const box = data.box_stats.find(b => b.box_id === box_id)!
    const task_run_id = 'run-' + data.tasks.length
    const at = '2026-12-01T10:0' + data.tasks.length + ':00Z'
    const run: Run = {
      task_run_id, box_id, subject_ref: ref, subject_kind: 'requirement', created_at: at,
      status, acceptance_status, originator: label, op_trace: [{ op_id: '处理' + label, status }],
    }
    data.recent.unshift(run)
    data.tasks.unshift({
      ref, label, kind: 'requirement', at, state: acceptance_status === 'accepted' ? 'done' : 'failed',
      boxes: [{ task_run_id, box_id, display_name: box.meta.display_name, at, runs: 1, status, acceptance_status }],
    })
    Object.assign(box, {
      last_run_id: task_run_id, last_run_at: at, last_run_status: acceptance_status, last_run_state: status,
    })
  }
  add('wms_requirement_box', '练习 / 1&2', '错题复习', 'completed', 'rejected')
  add('wms_requirement_box', 'exercise-2', '每日计算', 'completed', 'accepted')
  add('wms_analysis_box', 'warehouse', '库区管理', 'completed', 'accepted')
  await page.route('**/api/data', route => route.fulfill({ json: data }))
  await page.route('**/api/runs/*', route => {
    const run = data.recent.find(r => route.request().url().endsWith('/' + r.task_run_id))
    return run ? route.fulfill({ json: run }) : route.fulfill({ status: 404 })
  })
  return data
}

test('changing scope updates tasks, map, trace and access together', async ({ page }) => {
  const data = await withTasks(page)
  await page.goto('/?scope=WMS')
  const scope = page.getByRole('combobox', { name: '协作范围' })
  const tasks = page.locator('.task-text')
  const calls = page.locator('.access-log .source')
  const map = page.locator('.topo-box')
  await page.getByRole('tab', { name: '操作记录' }).click()
  await expect(page.locator('.scope-picker span')).toHaveText('WMS 仓储')
  await expect(tasks).toHaveText(['库区管理', '每日计算', '错题复习'])
  await expect(map).toHaveCount(data.fulfillment_scopes.WMS.length)
  await expect(page.locator('.step')).toContainText('处理库区管理')
  await expect(calls).toHaveText(['库区管理', '每日计算', '错题复习'])

  await scope.selectOption('__all__')
  await expect(tasks).toHaveCount(3)
  await expect(calls).toHaveCount(3)
  await expect(map).toHaveCount(data.boxes.length)
  await expect(page.getByRole('button', { name: '拓扑视图' })).toBeDisabled()
  await expect(page.getByRole('button', { name: '平铺视图' })).toHaveAttribute('aria-pressed', 'true')

  await scope.selectOption('empty')
  for (const text of ['暂无任务', '暂无 BeeBox', '暂无履约记录', '暂无可用的调用记录']) {
    await expect(page.getByText(text, { exact: true })).toBeVisible()
  }
  await expect(map).toHaveCount(0)
})

test('task filters and shared URLs keep a historical run separate from the latest one', async ({ page }) => {
  const data = await withTasks(page)
  await page.goto('/?scope=WMS&view=grid')
  const math = page.locator('[data-box=wms_requirement_box]')
  await expect(math).toContainText('已通过')
  const search = page.getByLabel('搜索任务')
  await search.fill('exercise-2')
  await expect(page.locator('.task-text')).toHaveText(['每日计算'])
  await page.getByLabel('筛选任务').selectOption('failed')
  await expect(page.getByText('没有匹配的任务')).toBeVisible()
  await search.clear()
  await expect(page.locator('.task-text')).toHaveText(['错题复习'])
  await page.locator('.task-row').click()
  const selected = page.url()
  const params = new URL(selected).searchParams
  expect(params.get('task')).toBe('练习 / 1&2')
  expect(params.get('kind')).toBe('requirement')
  expect(params.get('scope')).toBe('WMS')
  expect(params.get('view')).toBe('grid')
  await page.reload()
  await expect(page.locator('.task-row[aria-pressed=true]')).toContainText('错题复习')
  await expect(page.locator('.topo-box')).toHaveCount(1)
  await expect(math).toContainText('未通过')
  await expect(page.locator('.run-header')).toContainText('未通过')
  await expect(page.locator('.access-log .source')).toHaveText(['错题复习'])
  await page.getByRole('tab', { name: '履约单' }).click()
  await expect(page.locator('.order-row')).toHaveCount(1)
  await page.getByRole('button', { name: '返回范围总览' }).click()
  await expect(page.locator('.topo-box')).toHaveCount(data.fulfillment_scopes.WMS.length)
  await expect(math).toContainText('已通过')
  await page.goBack()
  await expect(page).toHaveURL(selected)
  await expect(math).toContainText('未通过')
  await page.goForward()
  await expect(math).toContainText('已通过')
})

test('radial layouts fit a wide viewport and keep the hub centered', async ({ page }) => {
  await page.setViewportSize({ width: 1500, height: 850 })
  const data: Dashboard = await (await page.request.get('/api/data')).json()
  await page.goto('/?scope=WMS&view=topology')
  const cards = page.locator('.topo-box')
  await expect(cards).toHaveCount(data.fulfillment_scopes.WMS.length)
  for (const card of await cards.all()) await expect(card).toBeInViewport({ ratio: 0.99 })
  const frame = (await page.locator('.topo-viewport').boundingBox())!
  const hub = (await page.locator('[data-box=wms_system_box]').boundingBox())!
  expect(Math.abs(hub.y + hub.height / 2 - frame.y - frame.height / 2)).toBeLessThan(3)
})
