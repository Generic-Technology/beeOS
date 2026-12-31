import { test, expect } from '@playwright/test'
import { box, dashboard } from './fixtures'

const ids = [
  'demo_hub_box', 'demo_design_box', 'demo_intake_box', 'demo_testing_box', 'demo_ops_box',
]

const data = dashboard([
  box('demo_hub_box', '枢纽盒'),
  box('demo_design_box', '设计盒'),
  box('demo_intake_box', '需求盒'),
  box('demo_testing_box', '测试盒'),
  box('demo_ops_box', '运维盒'),
], {
  agent_access: [
    { subject: 'agent-archive', name: '档案 Agent', source: 'agent', access_type: 'Agent API', status: 'connected', boxes: ['demo_design_box'] },
    { subject: 'agent-audit', name: '审计 Agent', source: 'agent', access_type: 'MCP', status: 'online', boxes: ['demo_testing_box'] },
  ],
})

for (const [width, height] of [[1440, 900], [390, 844], [320, 720]]) {
  test('topology, navigation and access at ' + width, async ({ page }) => {
    await page.setViewportSize({ width, height })
    await page.route('**/api/data', route => route.fulfill({ json: data }))
    await page.goto('/')
    await expect(page.locator('.app-head .brand')).toHaveText('iBuild')
    await expect(page.locator('.app-head .brand')).not.toHaveCSS('font-size', '0px')
    await expect(page.getByRole('heading', { name: '系统构建与迭代工作台' })).toBeVisible()
    if (width < 980) {
      await expect(page.locator('.mobile-nav').getByRole('button')).toHaveText(['业务需求管理', '业务需求交付', '业务需求验收'])
    }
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
    await expect(page.getByRole('region', { name: '交付 Agent' })).toBeVisible()
    await expect(page.locator('.agent-access-tile')).toHaveCount(2)
    await expect(page.locator('.agent-access-tile').first()).toHaveAttribute('aria-pressed', 'true')
    await page.locator('.agent-access-tile').nth(1).click()
    await expect(page.locator('.agent-access-tile').nth(1)).toHaveAttribute('aria-pressed', 'true')
    await expect(access).toBeHidden()
    await page.getByRole('button', { name: '折叠交付 Agent' }).click()
    await expect(access).toBeHidden()
    await page.getByRole('button', { name: '展开交付 Agent' }).click()
    await page.locator('summary').filter({ hasText: '调用记录' }).click()
    await expect(access).toBeVisible()
    await expect(access).toContainText('当前需求暂无调用记录')
    await page.locator('[data-box="demo_design_box"]').click()
    await expect(page).toHaveURL(/box=demo_design_box/)
    await expect(page.locator('.topo-viewport')).toBeVisible()
    if (width < 980) await page.getByRole('button', { name: '业务需求验收', exact: true }).click()
    await expect(page.getByRole('heading', { name: '业务需求验收' })).toBeVisible()
    await expect(page.locator('.order-header')).toContainText('设计盒')
    await page.getByRole('tab', { name: '操作记录' }).click()
    await expect(page.getByRole('tab', { name: '操作记录' })).toHaveAttribute('aria-selected', 'true')
  })
}
