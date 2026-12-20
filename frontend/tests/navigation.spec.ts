import { expect, test, type Page } from '@playwright/test'
import type { Dashboard, Run } from '../src/types'
import { box, dashboard, layout } from './fixtures'

const boxIds = ['demo_intake_box', 'demo_analysis_box', 'demo_hub_box', 'demo_extra_box']

function demoData(): Dashboard {
  const boxes = [
    box('demo_intake_box', '需求盒'),
    box('demo_analysis_box', '分析盒'),
    box('demo_hub_box', '枢纽盒'),
    box('demo_extra_box', '扩展盒'),
  ]
  return dashboard(boxes, {
    fulfillment_scopes: { demo: [...boxIds] },
    fulfillment_scope_names: { demo: '示例范围' },
    scope_layouts: {
      __all__: layout('__all__', [...boxIds]),
      demo: layout('demo', [...boxIds], {
        layout: 'radial',
        shape: 'ring',
        center: 'demo_hub_box',
        ring: ['demo_intake_box', 'demo_analysis_box', 'demo_extra_box'],
      }),
    },
  })
}

// 看板数据来自合成夹具（当前没有注册的产品盒子）。测试历史与其它用例隔离。
async function withTasks(page: Page) {
  const data = demoData()
  data.fulfillment_scopes.empty = []
  data.fulfillment_scope_names.empty = '空范围'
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

test('changing scope updates tasks, map, trace and access together', async ({ page }) => {
  const data = await withTasks(page)
  await page.goto('/?scope=demo')
  const scope = page.getByRole('combobox', { name: '协作范围' })
  const tasks = page.locator('.task-text')
  const calls = page.locator('.access-log .source')
  const map = page.locator('.topo-box')
  await page.getByRole('tab', { name: '操作记录' }).click()
  await expect(page.locator('.scope-picker span')).toHaveText('示例范围')
  await expect(tasks).toHaveText(['库区管理', '每日计算', '错题复习'])
  await expect(map).toHaveCount(data.fulfillment_scopes.demo.length)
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
  await page.goto('/?scope=demo&view=grid')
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
  expect(params.get('scope')).toBe('demo')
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
  await expect(page.locator('.topo-box')).toHaveCount(data.fulfillment_scopes.demo.length)
  await expect(math).toContainText('已通过')
  await page.goBack()
  await expect(page).toHaveURL(selected)
  await expect(math).toContainText('未通过')
  await page.goForward()
  await expect(math).toContainText('已通过')
})

test('radial layouts fit a wide viewport and keep the hub centered', async ({ page }) => {
  await page.setViewportSize({ width: 1500, height: 850 })
  const data = demoData()
  await page.route('**/api/data', route => route.fulfill({ json: data }))
  await page.goto('/?scope=demo&view=topology')
  const cards = page.locator('.topo-box')
  await expect(cards).toHaveCount(data.fulfillment_scopes.demo.length)
  for (const card of await cards.all()) await expect(card).toBeInViewport({ ratio: 0.99 })
  const frame = (await page.locator('.topo-viewport').boundingBox())!
  const hub = (await page.locator('[data-box=demo_hub_box]').boundingBox())!
  expect(Math.abs(hub.y + hub.height / 2 - frame.y - frame.height / 2)).toBeLessThan(3)
})
