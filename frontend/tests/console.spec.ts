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
    { subject: 'agent-design', name: '设计 Agent', source: 'agent', access_type: 'Agent API', status: 'connected', boxes: ['demo_design_box'] },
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
    await expect(page.locator('.app-head').getByText('AI 原生', { exact: true })).toBeVisible()
    await expect(page.getByRole('heading', { name: '系统构建与迭代工作台' })).toBeVisible()
    if (width < 980) {
      await expect(page.locator('.mobile-nav').getByRole('button')).toHaveText(['业务需求管理', '业务需求交付', '业务需求验收'])
    } else {
      const headers = page.locator('.tasks, .fulfillment, .evaluation').locator('.panel-head')
      await expect(headers).toHaveCount(3)
      const borders = await headers.evaluateAll(nodes=>nodes.map(node=>getComputedStyle(node).borderBottom))
      expect(borders[0]).toMatch(/^1px solid /)
      expect(new Set(borders).size).toBe(1)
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
    const access = page.getByRole('region', { name: 'Agent' })
    await expect(access).toBeVisible()
    await expect(access.getByText(/调用记录/)).toHaveCount(0)
    await expect(page.locator('.agent-access-tile')).toHaveCount(2)
    await expect(page.locator('.agent-access-tile').first()).toHaveAttribute('aria-pressed', 'true')
    await page.locator('.agent-access-tile').nth(1).click()
    await expect(page.locator('.agent-access-tile').nth(1)).toHaveAttribute('aria-pressed', 'true')
    await page.getByRole('button', { name: '折叠 Agent' }).click()
    await expect(access.locator('.agent-access-tile')).toHaveCount(0)
    await page.getByRole('button', { name: '展开 Agent' }).click()
    await expect(access.locator('.agent-access-tile').nth(1)).toHaveAttribute('aria-pressed', 'true')
    await expect(access.getByText(/调用记录/)).toHaveCount(0)
    await page.locator('[data-box="demo_design_box"]').click()
    await expect(page).toHaveURL(/box=demo_design_box/)
    await expect(page.locator('.topo-viewport')).toBeVisible()
    if (width < 980) await page.getByRole('button', { name: '业务需求验收', exact: true }).click()
    await expect(page.getByRole('heading', { name: '业务需求验收' })).toBeVisible()
    await expect(page.locator('.overview')).toContainText('暂无需求可验收')
    const report = page.getByRole('region', { name: '业务需求验收' })
    await expect(report.getByRole('tab')).toHaveCount(0)
    await expect(report).not.toContainText(/操作记录|异常记录/)
  })
}

test('empty registry leaves the workbench usable without a default flow or Agent', async ({ page }) => {
  await page.route('**/api/data', route=>route.fulfill({json:dashboard([],{
    agent_accesses:[{name:'旧配置',subject:'retired',source:'agent',boxes:['retired_box']}],
  })}))
  await page.route('**/api/v1/assets**', route=>route.fulfill({json:{items:[]}}))
  await page.goto('/')
  await expect(page.getByRole('button',{name:'提交需求'})).toBeDisabled()
  await expect(page.getByRole('button',{name:/需求交付流程 0/})).toBeDisabled()
  await expect(page.locator('.topo-empty')).toContainText('暂无需求交付流程')
  await expect(page.locator('.topo-box')).toHaveCount(0)
  await expect(page.locator('.overview')).toContainText('暂无需求可验收')
  await expect(page.locator('.agent-count')).toContainText('0 个')
  await expect(page.getByText(/调用记录/)).toHaveCount(0)
  await expect(page.locator('.agent-access-tile')).toHaveCount(0)
  await expect(page.getByRole('region',{name:'Agent'})).toContainText('暂无接入的 Agent')
  const assets = page.getByRole('button',{name:'企业资产'})
  await assets.click()
  await expect(page.locator('.drawer')).toContainText('暂无已登记系统资产')
  await page.getByRole('tab',{name:'文档资产'}).click()
  await expect(page.locator('.drawer')).toContainText('暂无文档资产')
  await page.getByRole('button',{name:'关闭',exact:true}).click()
  await assets.click()
  await expect(page.getByRole('tab',{name:'系统资产'})).toHaveAttribute('aria-selected','true')
})
