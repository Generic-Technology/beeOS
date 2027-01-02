import { expect, test } from '@playwright/test'
import { box, dashboard, inspection } from './fixtures'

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
  await page.route('**/api/v1/boxes/flow_box', route =>
    route.fulfill({ json: { produces: { view: 'flow_graph' } } }))
  let assetOrderId = 'old_record'
  await page.route('**/api/v1/assets**', route => route.fulfill({ json: {
    items: [{ asset_type: 'document', name: '流程资产', status: 'completed', acceptance_status: 'accepted',
      source: { order_id: assetOrderId, box_id: 'flow_box' }, created_at: '2026-10-01T00:00:00Z' }],
  }}))
  const artifact = { nodes: [{ node_id: '1', action: '入库核对' }] }
  for (const view of ['future_view', undefined]) {
    const id = view ?? 'old_record'
    assetOrderId = id
    await page.route('**/api/v1/orders/' + id + '/report', route => route.fulfill({ json: {
      order_id: id, box_id: 'flow_box', status: 'completed', acceptance_status: 'accepted',
      created_at: '2026-10-01T00:00:00Z', artifact, artifact_view: view,
    } }))
    await page.goto('/?box=flow_box&order=' + id)
    await page.getByRole('button', { name: '企业资产' }).click()
    await page.getByRole('tab', { name: '文档资产' }).click()
    await page.getByRole('button', { name: /流程资产/ }).click()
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
