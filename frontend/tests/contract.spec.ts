import { expect, test } from '@playwright/test'
import type { Dashboard } from '../src/types'

test('the map accounts for every edge and shows only relevant legend entries', async ({ page, request }) => {
  const data: Dashboard = await (await request.get('/api/data')).json()
  const layouts = Object.values(data.scope_layouts).filter(layout => layout.layout === 'radial')
  expect(layouts.length).toBeGreaterThan(0)
  for (const layout of layouts) {
    await page.goto('/?scope=' + encodeURIComponent(layout.scope))
    const stage = page.locator('.topo-stage')
    await expect(stage.locator('[data-box]')).toHaveCount(layout.boxes.length)
    const edge = (from: string, to: string) => from + '→' + to
    const handoffs: string[] = []
    const extras = new Map<string, string[]>()
    for (const [from, to] of layout.handoffs) {
      if (layout.ring[layout.ring.indexOf(from) + 1] === to) handoffs.push(edge(from, to))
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
      feed: layout.feeds_center.map(from => edge(from, layout.center!)),
      feedback: layout.feedback.map(pair => edge(...pair)),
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

test('Workshop shows the declared maturity, zero readings, units and sample size', async ({ page, request }) => {
  const catalog = await (await request.get('/api/workshop')).json()
  const [live, skeleton] = catalog.boxes
  live.maturity = 'live'
  live.metrics = [{ name: 'failure_rate', definition: '失败率', actual: 0, target: 2, unit: 'pct',
    direction: 'lower_is_better', sample_size: 6 }]
  skeleton.maturity = 'skeleton'
  skeleton.metrics = []
  await page.route('**/api/workshop', route => route.fulfill({ json: catalog }))
  await page.goto('/workshop?box=' + encodeURIComponent(live.box_id))
  const report = page.locator('article')
  await expect(report.getByText('已实现', { exact: true })).toBeVisible()
  await report.getByRole('tab', { name: '指标' }).click()
  await expect(report.getByRole('cell')).toHaveText(['failure_rate', '失败率', '0%', '2%', '6 次'])
  await page.locator('.box-list button').filter({ hasText: skeleton.display_name }).first().click()
  await expect(report.getByText('未实现', { exact: true })).toBeVisible()
})

test('old artifacts use the manifest while unknown views keep the original JSON', async ({ page, request }) => {
  const { boxes }: { boxes: { box_id: string; artifact_view: string }[] } = await (await request.get('/api/workshop')).json()
  const box = boxes.find(b => b.artifact_view === 'flow_graph')!
  const artifact = { nodes: [{ node_id: '1', action: '入库核对' }] }
  for (const view of ['future_view', undefined]) {
    const id = view ?? 'old_record'
    await page.route('**/api/runs/' + id, route => route.fulfill({ json: {
      task_run_id: id, box_id: box.box_id, status: 'completed', acceptance_status: 'accepted',
      created_at: '2026-10-01T00:00:00Z', artifact, artifact_view: view,
    } }))
    await page.goto('/?box=' + encodeURIComponent(box.box_id) + '&run=' + id)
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
