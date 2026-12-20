import { expect, test } from '@playwright/test'
import { box, dashboard, inspection, layout } from './fixtures'

test('the map accounts for every edge and shows only relevant legend entries', async ({ page }) => {
  const ids = ['hub_box', 'a_box', 'b_box']
  const demo = layout('demo', ids, {
    layout: 'radial',
    shape: 'ring',
    center: 'hub_box',
    ring: ['a_box', 'b_box'],
    handoffs: [['a_box', 'b_box'], ['b_box', 'hub_box']],
    feeds_center: ['a_box'],
    feedback: [['b_box', 'a_box']],
  })
  const data = dashboard(
    [box('hub_box', '枢纽盒'), box('a_box', '甲盒'), box('b_box', '乙盒')],
    {
      fulfillment_scopes: { demo: ids },
      fulfillment_scope_names: { demo: '示例范围' },
      scope_layouts: { demo },
    },
  )
  await page.route('**/api/data', route => route.fulfill({ json: data }))
  await page.goto('/?scope=demo')
  const layouts = [demo]
  expect(layouts.length).toBeGreaterThan(0)
  for (const item of layouts) {
    await page.goto('/?scope=' + encodeURIComponent(item.scope))
    const stage = page.locator('.topo-stage')
    await expect(stage.locator('[data-box]')).toHaveCount(item.boxes.length)
    const edge = (from: string, to: string) => from + '→' + to
    const handoffs: string[] = []
    const extras = new Map<string, string[]>()
    for (const [from, to] of item.handoffs) {
      if (item.ring[item.ring.indexOf(from) + 1] === to) handoffs.push(edge(from, to))
      else extras.set(from, [...extras.get(from) ?? [], to])
    }
    const labels = await stage.locator('[data-box]').evaluateAll(nodes => Object.fromEntries(
      nodes.map(node => [node.getAttribute('data-box')!, node.querySelector('strong')!.textContent])))
    for (const [from, targets] of extras) {
      const source = stage.locator('[data-box="' + from + '"]')
      await expect(source).toHaveAttribute('title', labels[from] + ' · 也交给 ' + targets.map(id => labels[id]).join('、'))
    }
    const legend = page.locator('.topo-legend')
    const groups = {
      handoff: handoffs,
      feed: item.feeds_center.map(from => edge(from, item.center!)),
      feedback: item.feedback.map(pair => edge(...pair)),
    }
    for (const [kind, expected] of Object.entries(groups)) {
      const lines = stage.locator('line.' + kind)
      const drawn = await lines.evaluateAll(nodes => nodes.map(node =>
        node.getAttribute('data-from') + '→' + node.getAttribute('data-to')))
      expect(drawn.sort()).toEqual(expected.sort())
      await expect(legend.locator('i.' + kind)).toHaveCount(expected.length ? 1 : 0)
    }
    const bounds = await stage.boundingBox()
    expect((await legend.boundingBox())!.y).toBeGreaterThanOrEqual(bounds!.y + bounds!.height - 1)
  }
})

test('Workshop shows the declared maturity, zero readings, units and sample size', async ({ page }) => {
  const catalog = {
    title: 'BeeOS Workshop',
    subtitle: '盒子体检台 · 只读',
    counts: { boxes: 2, failed: 0, unknown: 0, passed: 2 },
    boxes: [
      {
        ...inspection('live_box', '运行盒', 'pass'),
        maturity: 'live',
        metrics: [{
          name: 'failure_rate', definition: '失败率', actual: 0, target: 2, unit: 'pct',
          direction: 'lower_is_better', sample_size: 6,
        }],
      },
      { ...inspection('skeleton_box', '骨架盒', 'pass'), maturity: 'skeleton', metrics: [] },
    ],
  }
  const [live, skeleton] = catalog.boxes
  await page.route('**/api/workshop', route => route.fulfill({ json: catalog }))
  await page.goto('/workshop?box=' + encodeURIComponent(live.box_id))
  const report = page.locator('article')
  await expect(report.getByText('已实现', { exact: true })).toBeVisible()
  await report.getByRole('tab', { name: '指标' }).click()
  await expect(report.getByRole('cell')).toHaveText(['failure_rate', '失败率', '0%', '2%', '6 次'])
  await page.locator('.box-list button').filter({ hasText: skeleton.display_name }).first().click()
  await expect(report.getByText('未实现', { exact: true })).toBeVisible()
})

test('old artifacts use the manifest while unknown views keep the original JSON', async ({ page }) => {
  const data = dashboard([box('flow_box', '流程盒')])
  await page.route('**/api/data', route => route.fulfill({ json: data }))
  await page.route('**/api/boxes/flow_box', route =>
    route.fulfill({ json: { produces: { view: 'flow_graph' } } }))
  const artifact = { nodes: [{ node_id: '1', action: '入库核对' }] }
  for (const view of ['future_view', undefined]) {
    const id = view ?? 'old_record'
    await page.route('**/api/runs/' + id, route => route.fulfill({ json: {
      task_run_id: id, box_id: 'flow_box', status: 'completed', acceptance_status: 'accepted',
      created_at: '2026-10-01T00:00:00Z', artifact, artifact_view: view,
    } }))
    await page.goto('/?box=flow_box&run=' + id)
    await page.getByRole('button', { name: '查看履约资产' }).click()
    const dialog = page.getByRole('dialog')
    if (view) {
      await expect(dialog.locator('pre')).toHaveText(JSON.stringify(artifact, null, 2))
      await expect(dialog.getByRole('button', { name: '预览' })).toHaveCount(0)
    } else {
      await expect(dialog.getByText('流程节点 · 1')).toBeVisible()
      await expect(dialog).toContainText('入库核对')
    }
  }
})
