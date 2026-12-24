import { expect, test, type Page } from '@playwright/test'
import { box, dashboard, order } from './fixtures'

async function submitToken(page: Page, token: string) {
  await page.getByLabel('访问令牌').fill(token)
  await page.getByRole('button', { name: '继续' }).click()
}

test('a protected console requests a token, sends it on reports and clears it on reload', async ({ page }) => {
  const data = dashboard([box('demo_box', '演示盒', { last_order_id: 'order-1' })])
  const auth: (string | undefined)[] = []
  await page.route('**/api/data', route => {
    const header = route.request().headers().authorization
    auth.push(header)
    return header === 'Bearer fixture-token' ? route.fulfill({ json: data })
      : route.fulfill({ status: 401, json: { error: '需要认证' } })
  })
  await page.route('**/api/v1/orders/order-1/report', route => {
    auth.push(route.request().headers().authorization)
    return route.fulfill({ json: order() })
  })
  await page.goto('/')
  await submitToken(page, 'invalid')
  await expect(page.getByRole('alert')).toContainText('令牌无效')
  await submitToken(page, 'fixture-token')
  await expect(page.locator('.order-header')).toContainText('已通过')
  expect(auth).toEqual([undefined, 'Bearer invalid', 'Bearer fixture-token', 'Bearer fixture-token'])
  expect(await page.evaluate(() => JSON.stringify([localStorage, sessionStorage, document.cookie, location.href])))
    .not.toContain('fixture-token')
  await page.reload()
  await expect(page.getByLabel('访问令牌')).toBeVisible()
  expect(auth.at(-1)).toBe(undefined)
  await submitToken(page, 'fixture-token')
  await page.getByRole('button', { name: '清除令牌' }).click()
  await expect(page.getByLabel('访问令牌')).toBeVisible()
  await expect(page.locator('.order-header')).toHaveCount(0)
})

test('workshop uses the same authentication and refuses redirected API responses', async ({ page }) => {
  let redirected = false
  await page.route('https://external.invalid/**', route => {
    redirected = true
    return route.abort()
  })
  await page.route('**/api/workshop', route => route.request().headers().authorization === 'Bearer fixture-token'
    ? route.fulfill({ status: 302, headers: { location: 'https://external.invalid/api/workshop' } })
    : route.fulfill({ status: 401 }))
  await page.goto('/workshop')
  await submitToken(page, 'fixture-token')
  await expect(page.getByRole('banner').getByRole('status')).toContainText('刷新失败')
  expect(redirected).toBe(false)
})

test('permission revocation clears the previous dashboard instead of displaying cached data', async ({ page }) => {
  const data = dashboard([box('demo_box', '演示盒')])
  let allowed = true
  await page.route('**/api/data', route => allowed ? route.fulfill({ json: data })
    : route.fulfill({ status: 403, json: { error: '访问被拒绝' } }))
  await page.goto('/')
  await expect(page.locator('.topo-box')).toHaveCount(1)
  allowed = false
  await page.getByRole('button', { name: '刷新数据' }).click()
  await expect(page.getByRole('alert')).toContainText('访问被拒绝')
  await expect(page.locator('.topo-box')).toHaveCount(0)
})
