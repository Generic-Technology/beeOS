import { expect, test, type Page } from '@playwright/test'
import type { Dashboard, Run } from '../src/types'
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

// 看板数据来自合成夹具（当前没有注册的产品盒子）。测试历史与其它用例隔离。
async function withTasks(page: Page) {
  const data = demoData()
  data.tasks = []
  data.recent = []
  for (const item of data.box_stats) {
    item.last_run_at = item.last_run_id = item.last_run_status = item.last_run_state = null
  }
  function add(box_id: string, ref: string, label: string, status: string, acceptance_status: string | null) {
    const target = data.box_stats.find(b => b.box_id === box_id)!
    const task_run_id = 'run-' + data.tasks.length
    const at = '2026-12-01T10:0' + data.tasks.length + ':00Z'
    const record: Run = {
      task_run_id, box_id, subject_ref: ref, subject_kind: 'requirement', created_at: at,
      status, acceptance_status, originator: label, op_trace: [{ op_id: '处理' + label, status }],
    }
    data.recent.unshift(record)
    data.tasks.unshift({
      ref, label, kind: 'requirement', at, state: acceptance_status === 'accepted' ? 'done' : 'failed',
      boxes: [{ task_run_id, box_id, display_name: target.meta.display_name, at, runs: 1, status, acceptance_status }],
      items: [],
    })
    Object.assign(target, {
      last_run_id: task_run_id, last_run_at: at, last_run_status: acceptance_status, last_run_state: status,
    })
  }
  add('demo_intake_box', '练习 / 1&2', '错题复习', 'completed', 'rejected')
  add('demo_intake_box', 'exercise-2', '每日计算', 'completed', 'accepted')
  add('demo_analysis_box', 'warehouse', '库区管理', 'completed', 'accepted')
  await page.route('**/api/data', route => route.fulfill({ json: data }))
  await page.route('**/api/runs/*', route => {
    const record = data.recent.find(r => route.request().url().endsWith('/' + r.task_run_id))
    return record ? route.fulfill({ json: record }) : route.fulfill({ status: 404 })
  })
  return data
}

test('task items tab lists the selected task items', async ({ page }) => {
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
  await page.getByRole('tab', { name: '任务子项' }).click()
  await expect(page.locator('.item-row')).toHaveCount(1)
  await expect(page.locator('.item-row')).toContainText('库区管理任务子项')
  await expect(page.locator('.item-row')).toContainText('分析盒')
  await expect(page.locator('.item-row')).toContainText('已完成')
  await expect(page.locator('.list-caption')).toContainText('任务子项 · 1')
  await page.getByRole('tab', { name: '履约单' }).click()
  const order = page.locator('.order-row')
  await expect(order).toHaveCount(1)
  await expect(order).toContainText('库区管理')
  await expect(order).toContainText('warehouse · requirement')
  await expect(order).toContainText('库区管理任务子项')
  await expect(order).toContainText('分析盒')
  await expect(order).toContainText('履约单')
})

test('tasks, map, trace and access stay in sync', async ({ page }) => {
  const data = await withTasks(page)
  await page.goto('/')
  const tasks = page.locator('.task-text')
  const calls = page.locator('.access-log .source')
  const map = page.locator('.topo-box')
  await page.getByRole('tab', { name: '操作记录' }).click()
  await expect(tasks).toHaveText(['库区管理', '每日计算', '错题复习'])
  await expect(map).toHaveCount(data.boxes.length)
  await expect(page.locator('.step')).toContainText('处理库区管理')
  await expect(calls).toHaveText(['库区管理', '每日计算', '错题复习'])
})

test('task filters and shared URLs keep a historical run separate from the latest one', async ({ page }) => {
  const data = await withTasks(page)
  await page.goto('/')
  const math = page.locator('[data-box=demo_intake_box]')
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
  await page.reload()
  await expect(page.locator('.task-row[aria-pressed=true]')).toContainText('错题复习')
  await expect(page.locator('.topo-box')).toHaveCount(1)
  await expect(math).toContainText('未通过')
  await expect(page.locator('.run-header')).toContainText('未通过')
  await expect(page.locator('.access-log .source')).toHaveText(['错题复习'])
  await page.getByRole('tab', { name: '履约单' }).click()
  await expect(page.locator('.order-row')).toHaveCount(1)
  await page.getByRole('button', { name: '返回任务总览' }).click()
  await expect(page.locator('.topo-box')).toHaveCount(data.boxes.length)
  await expect(math).toContainText('已通过')
  await page.goBack()
  await expect(page).toHaveURL(selected)
  await expect(math).toContainText('未通过')
  await page.goForward()
  await expect(math).toContainText('已通过')
})
