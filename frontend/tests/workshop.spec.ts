import { expect, test } from '@playwright/test'

function box(box_id: string, display_name: string, verdict: 'pass' | 'fail' | 'unknown') {
  return {
    box_id, display_name, version: 1, description: '检查 **字段** 与 `类型`，保留 <em> 原文',
    value_stream: '测试', role: '测试角色',
    maturity: 'live', artifact_view: 'generic',
    tasks: [{ type: 'run_demo' }], beelines: [],
    acceptance: [{ metric: 'score', op: 'gte', expected: 0 }],
    exceptions: [{ condition: 'score < 0', action: 'reject', reason: '分数越界' }],
    metrics: [{ name: 'coverage', definition: '覆盖率', target: 90, actual: null, sample_size: 0 }],
    health: {
      box_id, verdict, counts: { pass: 0, fail: 0, unknown: 0, [verdict]: 1 },
      checks: [{ id: 'schema', title: '字段检查', why: '字段应当存在', status: verdict,
        detail: verdict === 'fail' ? '缺少字段' : '', evidence: {} }],
    },
  }
}

// 两个同状态的盒子故意按 ID 逆序，验证排序保留了目录顺序。
const catalog = {
  title: 'BeeOS Workshop', subtitle: '盒子体检台 · 只读',
  counts: { boxes: 4, failed: 1, unknown: 1, passed: 2 },
  boxes: [box('z', '入库盒', 'pass'), box('bad', '异常盒', 'fail'),
    box('pending', '待查盒', 'unknown'), box('a', '出库盒', 'pass')],
}

test('workshop returns a valid live catalog and opens a shared box link', async ({ page, request }) => {
  test.skip(!process.env.BEEOS_TEST_DATABASE_URL, '需要设置 BEEOS_TEST_DATABASE_URL')
  const response = await request.get('/api/workshop')
  expect(response.ok()).toBeTruthy()
  const live: { boxes: { box_id: string; display_name: string }[] } = await response.json()
  expect(Array.isArray(live.boxes)).toBeTruthy()
  if (live.boxes.length) {
    const selected = live.boxes.at(-1)!
    await page.goto('/workshop/?box=' + encodeURIComponent(selected.box_id))
    const list = page.locator('.box-list button')
    await expect(list).toHaveCount(live.boxes.length)
    await expect(page.locator('article h2')).toHaveText(selected.display_name)
    await expect(page.locator('article')).toContainText(selected.box_id)
    return
  }
  // 当前注册表为空（旧盒子已删除）：接口仍返回合法空目录，页面走空态。
  await page.goto('/workshop/')
  await expect(page.getByText('目录里一只盒子都没有。')).toBeVisible()
})

test('workshop prioritizes issues and preserves selection in browser history', async ({ page }) => {
  await page.route('**/api/workshop', route => route.fulfill({ json: catalog }))
  await page.goto('/workshop?box=a')
  await expect(page.locator('.app-head .brand')).toHaveText('BeeOS')
  await expect(page.locator('.app-head').getByText('AI 原生', { exact: true })).toHaveCount(0)
  await expect(page.getByRole('link', { name: 'iBuild 工作台' })).toHaveAttribute('href', '/')
  const article = page.locator('article')
  await expect(article.locator('h2')).toHaveText('出库盒')
  await expect(article.getByText('已验 · 通过')).toBeVisible()

  await page.goto('/workshop')
  await expect(page).toHaveURL(/\/workshop\?box=bad$/)
  const buttons = page.locator('.box-list button')
  await expect(buttons).toHaveCount(4)
  await expect(buttons).toContainText(['异常盒', '待查盒', '入库盒', '出库盒'])
  await expect(buttons).toContainText(['体检有问题', '部分没验到', '体检通过', '体检通过'])
  await expect(buttons.first()).toHaveAttribute('aria-pressed', 'true')
  await expect(article).toHaveCount(1)
  await expect(article.locator('h2')).toHaveText('异常盒')
  await expect(article.getByText('已验 · 有问题')).toBeVisible()
  await expect(article.getByText('缺少字段')).toBeVisible()

  await buttons.nth(1).click()
  await expect(page).toHaveURL(/\?box=pending$/)
  await expect(article.locator('h2')).toHaveText('待查盒')
  await expect(article.getByText('没验到', { exact: true })).toBeVisible()
  await page.goBack()
  await expect(article.locator('h2')).toHaveText('异常盒')
  // 首次选择应替换空链接，回退一步直接回到之前分享的盒子。
  await page.goBack()
  await expect(article.locator('h2')).toHaveText('出库盒')
  await page.goForward()
  await expect(page).toHaveURL(/\?box=bad$/)
  await expect(article.locator('h2')).toHaveText('异常盒')
  await page.goForward()
  await expect(page).toHaveURL(/\?box=pending$/)
  await expect(article.locator('h2')).toHaveText('待查盒')
})

test('mobile picker handles stale links and keeps issues visible across tabs', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await page.route('**/api/workshop', route => route.fulfill({ json: catalog }))
  await page.goto('/workshop?box=removed')
  const picker = page.locator('#box-picker')
  await expect(picker).toHaveValue('bad')
  await expect(page).toHaveURL(/\?box=bad$/)
  await expect(picker.locator('option')).toHaveText([
    '异常盒 · 体检有问题', '待查盒 · 部分没验到', '入库盒 · 体检通过', '出库盒 · 体检通过',
  ])
  await picker.selectOption('z')
  await expect(page).toHaveURL(/\?box=z$/)
  await expect(page.getByRole('button', { name: /异常盒/ })).toBeVisible()
  const article = page.locator('article')
  await expect(article.locator('h2')).toHaveText('入库盒')
  await expect(article).toContainText('<em> 原文')
  await expect(article.locator('em')).toHaveCount(0)
  await article.getByText('判据与例外').click()
  await expect(article).toContainText('score')
  await expect(article).toContainText('分数越界')
  await article.getByText('指标', { exact: true }).click()
  await expect(article).toContainText('覆盖率')
  await expect(article).toContainText('没测到')
  await article.getByText('任务与路线', { exact: true }).click()
  await expect(article).toContainText('run_demo')
  expect(await page.evaluate(() => document.documentElement.scrollWidth)).toBeLessThanOrEqual(390)
})

test('workshop distinguishes API failure from an empty catalog and supports refresh', async ({ page }) => {
  const empty = { ...catalog, counts: { boxes: 0, failed: 0, unknown: 0, passed: 0 }, boxes: [] }
  await page.route('**/api/workshop', route => route.fulfill({ json: empty }))
  await page.route('**/api/workshop', route =>
    route.fulfill({ status: 503, json: { error: '体检服务暂不可用' } }), { times: 1 })
  await page.goto('/workshop')
  await expect(page.getByText('体检服务暂不可用')).toBeVisible()
  await page.getByRole('button', { name: '刷新数据' }).click()
  await expect(page.getByText('目录里一只盒子都没有。')).toBeVisible()
  await expect(page.locator('article')).toHaveCount(0)
})
