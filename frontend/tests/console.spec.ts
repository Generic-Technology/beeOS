import { test, expect } from '@playwright/test'
import { box, dashboard, layout } from './fixtures'

const ring = ['demo_design_box', 'demo_intake_box', 'demo_testing_box', 'demo_ops_box']
const ids = ['demo_hub_box', ...ring]

const data = dashboard(
  [
    box('demo_hub_box', '枢纽盒'),
    box('demo_design_box', '设计盒'),
    box('demo_intake_box', '需求盒'),
    box('demo_testing_box', '测试盒'),
    box('demo_ops_box', '运维盒'),
  ],
  {
    fulfillment_scopes: { demo: ids },
    fulfillment_scope_names: { demo: '示例范围' },
    scope_layouts: {
      __all__: layout('__all__', ids),
      demo: layout('demo', ids, {
        layout: 'radial',
        shape: 'ring',
        center: 'demo_hub_box',
        ring,
      }),
    },
  },
)

for (const [width, height] of [[1440, 900], [390, 844]]) {
  test('topology, navigation and access at ' + width, async ({ page }) => {
    await page.setViewportSize({ width, height })
    await page.route('**/api/data', route => route.fulfill({ json: data }))
    await page.goto('/?scope=demo&view=topology')
    const canvas = page.locator('.topo-stage canvas')
    await expect(page.locator('.topo-box')).toHaveCount(ids.length)
    await expect(canvas).toBeVisible()
    const snapshot = await canvas.screenshot()
    const colored = await page.evaluate(async url => {
      const image = new Image()
      image.src = url
      await image.decode()
      const copy = document.createElement('canvas')
      copy.width = image.width
      copy.height = image.height
      const ctx = copy.getContext('2d')!
      ctx.drawImage(image, 0, 0)
      const rgba = ctx.getImageData(0, 0, copy.width, copy.height).data
      let count = 0
      for (let n = 0; n < rgba.length; n += 4) if (rgba[n + 1] - rgba[n] > 65) count++
      return count
    }, 'data:image/png;base64,' + snapshot.toString('base64'))
    expect(colored).toBeGreaterThan(1000)
    expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
    const access = page.locator('.access-log')
    await expect(access).toBeVisible()
    await page.getByRole('button', { name: '折叠接入区' }).click()
    await expect(access).toBeHidden()
    await page.getByRole('button', { name: '展开接入区' }).click()
    await expect(access).toBeVisible()
    await page.locator('[data-box="demo_design_box"]').click()
    await expect(page).toHaveURL(/box=demo_design_box/)
    await page.getByRole('button', { name: '放大', exact: true }).click()
    await expect(page.locator('.topo-zoom')).toContainText('125%')
    await page.getByRole('button', { name: '适应画布' }).click()
    await page.getByRole('button', { name: '平铺视图' }).click()
    await expect(page.locator('.topo-viewport.flat')).toBeVisible()
    if (width < 980) await page.getByRole('button', { name: '履约评测', exact: true }).click()
    await expect(page.locator('.run-header')).toContainText('设计盒')
    await page.getByRole('tab', { name: '操作记录' }).click()
    await expect(page.getByRole('tab', { name: '操作记录' })).toHaveAttribute('aria-selected', 'true')
  })
}
