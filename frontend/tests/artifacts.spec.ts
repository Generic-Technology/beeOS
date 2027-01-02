import { expect, test, type Page } from '@playwright/test'
import type { Dashboard, Rule } from '../src/types'
import { box, dashboard, entry } from './fixtures'

// 合成夹具盒：不依赖已删除的产品盒子。
async function preview(page: Page, artifact_view: string, artifact: Record<string, unknown>, acceptance_detail: Rule[] = []) {
  const data = dashboard([box('demo_box', '示例盒')])
  await page.route('**/api/data', route => route.fulfill({ json: data }))
  await page.route('**/api/v1/orders/fixture/report', route => route.fulfill({ json: {
    order_id: 'fixture', box_id: 'demo_box', created_at: '2026-11-01T16:30:00Z', status: 'completed',
    acceptance_status: 'accepted', artifact_view, artifact, acceptance_detail,
    acceptance_summary: acceptance_detail.length ? { passed: 1, applicable: 1 } : null,
  }}))
  await page.route('**/api/v1/assets**', route => route.fulfill({ json: {
    items: [{ asset_type: 'document', name: '示例资产', status: 'completed', acceptance_status: 'accepted',
      source: { order_id: 'fixture', box_id: 'demo_box' }, created_at: '2026-11-01T16:30:00Z' }],
  }}))
  await page.goto('/?box=demo_box&order=fixture')
  await page.getByRole('button', { name: '企业资产' }).click()
  await page.getByRole('tab', { name: '文档资产' }).click()
  await page.getByRole('button', { name: /示例资产/ }).click()
  return page.getByRole('dialog')
}

test('receipt distinguishes a missing value, zero, printed discounts and unjudged rules', async ({ page }) => {
  const dialog = await preview(page, 'receipt', {
    items: [
      { name: '外套', qty: 1, unit_price: 498, discount_rate: 5.83, amount: 290 },
      { name: '手套', qty: 1, unit_price: 10, discount_rate: null, amount: 10 },
    ],
    subtotal: 300, tax: null, discount: 0, included_discount: null, total: 300,
  }, [
    { metric: 'field_completeness', op: 'eq', expected: true, actual: true, passed: true },
    { metric: 'skipped', op: 'eq', expected: true, actual: 'n/a', passed: false, outcome: 'not_applicable' },
  ])
  await expect(dialog.getByRole('columnheader', { name: '折扣' })).toBeVisible()
  await expect(dialog.getByRole('row', { name: /外套/ })).toContainText('5.83折')
  await expect(dialog.getByRole('row', { name: /手套/ }).getByRole('cell').nth(4)).toBeEmpty()
  await expect(dialog.locator('dd')).toHaveText(['300.00', '未识别', '0.00', '300.00'])
  await expect(dialog).not.toContainText('已包含')
  await dialog.getByRole('button', { name: '关闭' }).click()
  await expect(page.getByText('1 / 1 项通过')).toBeVisible()
  await expect(page.getByTitle('skipped')).toContainText('不适用')
  await expect(page.getByTitle('skipped')).toContainText('—')
})

test('receipt shows discounts already in the subtotal without an empty discount column', async ({ page }) => {
  const dialog = await preview(page, 'receipt', {
    items: [{ name: '面包', amount: 39.7 }], subtotal: 39.7, discount: 2.6, included_discount: 2.6, total: 39.7,
  })
  await expect(dialog.getByRole('columnheader', { name: '折扣' })).toHaveCount(0)
  await expect(dialog.getByText('优惠（已包含）')).toBeVisible()
  await expect(dialog.locator('dd').last()).toHaveText('39.70')
})

test('requirement preview connects the document to the original source', async ({ page }) => {
  const dialog = await preview(page, 'flow_graph', {
    document: {
      title: '出库规则',
      items: [{ doc_id: 'D1', description: '先进先出', source_quote: '出库要按先进先出' }],
      trace_matrix: [{ sentence_id: 'S1', text: '出库要按先进先出', claimed_by: ['D1'] }],
    },
  })
  await expect(dialog.getByRole('heading', { name: '出库规则' })).toBeVisible()
  await expect(dialog.locator('blockquote')).toHaveText('出库要按先进先出')
  await dialog.getByText(/原文追溯矩阵/).click()
  await expect(dialog.getByRole('row', { name: /S1/ })).toContainText('D1')
})

function composerData(): Dashboard {
  const plain = box('plain_box', '结构化盒')
  const text = box('text_box', '文字盒', {
    task_entries: [entry({
      task_type: 'handle_text',
      accepts_free_text: true,
      sample_payload: { request: '示例描述' },
      fields: [{ name: 'request', type: 'string', required: true, description: '' }],
    })],
  })
  const media = box('media_box', '图片盒', {
    task_entries: [entry({
      task_type: 'upload_photo',
      payload_kind: 'media',
      media_fields: [{ name: 'photo', accept: ['image/jpeg', 'image/heic'] }],
      fields: [{ name: 'photo', type: 'string', required: true, description: '', media: 'image' }],
    })],
  })
  return dashboard([plain, text, media, box('read_only_box', '只读盒', { task_entries: [] })])
}

async function composer(page: Page, data = composerData()) {
  await page.route('**/api/data', route => route.fulfill({ json: data }))
  // The form must not trigger a live model call, even if it picks the wrong API.
  await page.route('**/api/v1/tasks', route =>
    route.fulfill({ status: 400, json: { error: '请核对输入' } }))
  await page.goto('/')
  await page.getByRole('region', { name: '业务需求管理' }).getByRole('button', { name: '提交需求' }).click()
  return page.getByRole('dialog')
}

test('the declared text capability determines the default destination', async ({ page }) => {
  const dialog = await composer(page)
  const target = dialog.getByRole('combobox', { name: '需求交付流程' })
  await expect(target).toHaveValue('text_box')
  await expect(target.getByRole('option')).toHaveText(['结构化盒', '文字盒', '图片盒'])
  await dialog.getByLabel('需求描述').fill('  处理这段描述  ')
  const posted = page.waitForRequest('**/api/v1/tasks')
  await dialog.getByRole('button', { name: '提交需求' }).click()
  expect((await posted).postDataJSON()).toEqual({
    execute: true,
    biz_type: 'handle_text',
    biz_id: expect.any(String),
    task_type: 'handle_text',
    task_name: '测试投料',
    task_content: '处理这段描述',
    box_id: 'text_box',
    box_task: 'handle_text',
    payload: { request: '处理这段描述' },
  })
  await expect(dialog.getByRole('alert')).toHaveText('请核对输入')
  await expect(dialog.getByLabel('需求描述')).toHaveValue('  处理这段描述  ')
})

test('media upload uses the declared formats and keeps HEIC bytes for server decoding', async ({ page }) => {
  const dialog = await composer(page)
  await dialog.getByRole('combobox', { name: '需求交付流程' }).selectOption('media_box')
  const input = dialog.locator('input[type=file]:not([capture])')
  await expect(input).toHaveAttribute('accept', 'image/jpeg,image/heic')
  const buffer = Buffer.from('fake-heic-bytes')
  await input.setInputFiles({ name: 'sample.heic', mimeType: 'image/heic', buffer })
  await expect(dialog.getByText('sample.heic')).toBeVisible()
  await expect(dialog.locator('img')).toHaveCount(0)
  const posted = page.waitForRequest('**/api/v1/tasks')
  await dialog.getByRole('button', { name: '提交需求' }).click()
  const body = (await posted).postDataJSON()
  expect(body.box_id).toBe('media_box')
  expect(body.box_task).toBe('upload_photo')
  expect(body.payload).toEqual({ photo: 'data:image/heic;base64,' + buffer.toString('base64') })
})

test('a read-only flow falls back to a valid submission target', async ({ page }) => {
  await page.route('**/api/data', route => route.fulfill({ json: composerData() }))
  await page.goto('/?box=read_only_box')
  await expect(page.locator('[data-box=read_only_box]')).toHaveAttribute('aria-pressed', 'true')
  await expect(page.getByRole('region', { name: '业务需求验收' }).getByRole('button')).toHaveCount(0)
  await page.getByRole('button', { name: '提交需求' }).click()
  await expect(page.getByRole('dialog').getByRole('combobox', { name: '需求交付流程' })).toHaveValue('text_box')
})

test('a submitted requirement opens its report and keeps all eligible flows available from the left panel', async ({ page }) => {
  const data = composerData()
  await page.route('**/api/data', route => route.fulfill({ json: data }))
  await page.route('**/api/v1/tasks', route => {
    const at = '2026-12-01T10:00:00Z'
    data.tasks.push({
      task_id: 'task-1', label: '测试投料', ref: 'biz-1', kind: 'handle_request',
      state: 'done', at, order_count: 1, items: [],
      boxes: [{ order_id: 'order-1', box_id: 'plain_box', display_name: '结构化盒', order_count: 1,
        status: 'completed', acceptance_status: 'accepted', at }],
    })
    return route.fulfill({ json: {
      created: true, task_id: 'task-1', orders: [{ order_id: 'order-1', order_status: 'completed' }],
    } })
  })
  await page.route('**/api/v1/orders/order-1/report', route => route.fulfill({ json: {
    task_id: 'task-1', order_id: 'order-1', box_id: 'plain_box', created_at: '2026-12-01T10:00:00Z',
    status: 'completed', acceptance_status: 'accepted',
    subject_ref: 'biz-1', subject_kind: 'handle_request',
    intent: 'handle_request', artifact_view: 'generic', op_trace: [],
    artifact: { note: 'done' },
  } }))
  await page.goto('/')
  await page.getByRole('region', { name: '业务需求管理' }).getByRole('button', { name: '提交需求' }).click()
  const dialog = page.getByRole('dialog')
  await dialog.getByRole('combobox', { name: '需求交付流程' }).selectOption('plain_box')
  await dialog.getByLabel('需求参数 · JSON').fill('{"sample_id":"A1"}')
  await dialog.getByRole('button', { name: '提交需求' }).click()
  await expect(page).toHaveURL('/?task_id=task-1&box=plain_box&order=order-1')
  await expect(page.getByRole('dialog')).toHaveCount(0)
  const report = page.getByRole('region', { name: '业务需求验收' })
  await expect(report.locator('.order-header')).toContainText('已通过')
  await expect(report.getByRole('heading', { name: /验收判据/ })).toBeVisible()
  await expect(report.locator('summary').filter({ hasText: '异常记录' })).toHaveCount(0)
  await expect(report.getByRole('button', { name: /提交/ })).toHaveCount(0)
  await expect(report.locator('.report-actions')).toHaveCount(0)
  await page.getByRole('region', { name: '业务需求管理' }).getByRole('button', { name: '提交需求' }).click()
  const target = dialog.getByRole('combobox', { name: '需求交付流程' })
  await expect(target).toHaveValue('plain_box')
  await expect(target.getByRole('option')).toHaveText(['结构化盒', '文字盒', '图片盒'])
  await target.selectOption('text_box')
  await expect(dialog.getByLabel('需求描述')).toBeVisible()
})

test('a retry reuses the submission key while edits or another task get a new key', async ({ page }) => {
  const dialog = await composer(page)
  await page.route('**/api/v1/tasks', route => route.fulfill({ status: 503, json: { error: '服务暂不可用' } }))
  async function attempt(text: string) {
    await dialog.getByLabel('需求描述').fill(text)
    const posted = page.waitForRequest('**/api/v1/tasks')
    await dialog.getByRole('button', { name: '提交需求' }).click()
    const request = await posted
    await expect(dialog.getByRole('alert')).toHaveText('服务暂不可用')
    const key = request.headers()['idempotency-key']
    expect(key).toBeTruthy()
    return { key, body: request.postDataJSON() }
  }
  const first = await attempt('检查任务')
  expect(await attempt('检查任务')).toEqual(first)
  const edited = await attempt('检查改过的任务')
  expect(edited.key).not.toBe(first.key)
  await page.keyboard.press('Escape')
  await page.getByRole('region', { name: '业务需求管理' }).getByRole('button', { name: '提交需求' }).click()
  expect((await attempt('检查改过的任务')).key).not.toBe(edited.key)
})

test('submit permission alone creates a pending order without asking for execution', async ({ page }) => {
  const dialog = await composer(page, { ...composerData(), allowed_actions: ['submit_task'] })
  await expect(dialog.getByText(/履约单将等待执行/)).toBeVisible()
  await dialog.getByLabel('需求描述').fill('等待执行')
  const posted = page.waitForRequest('**/api/v1/tasks')
  await dialog.getByRole('button', { name: '提交需求' }).click()
  expect((await posted).postDataJSON().execute).toBe(false)
})
