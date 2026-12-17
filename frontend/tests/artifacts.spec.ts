import { expect, test, type Page } from '@playwright/test'
import { readFileSync } from 'node:fs'
import type { Dashboard, Rule } from '../src/types'

// Only mock the individual run. The dashboard and view names come from live declarations.
async function preview(page: Page, box_id: string, artifact: Record<string, unknown>, acceptance_detail: Rule[] = []) {
  const manifest = await page.request.get('/api/boxes/' + box_id)
  const artifact_view = (await manifest.json()).produces.view
  await page.route('**/api/runs/fixture', route => route.fulfill({ json: {
    task_run_id: 'fixture', box_id, created_at: '2026-11-01T16:30:00Z', status: 'completed',
    acceptance_status: 'accepted', artifact_view, artifact, acceptance_detail,
  }}))
  await page.goto('/?view=grid&scope=__all__&box=' + box_id + '&run=fixture')
  await page.getByRole('button', { name: '查看履约资产' }).click()
  return page.getByRole('dialog')
}

test('receipt distinguishes a missing value, zero, printed discounts and unjudged rules', async ({ page }) => {
  const dialog = await preview(page, 'receipt_capture_box', {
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
  const dialog = await preview(page, 'receipt_capture_box', {
    items: [{ name: '面包', amount: 39.7 }], subtotal: 39.7, discount: 2.6, included_discount: 2.6, total: 39.7,
  })
  await expect(dialog.getByRole('columnheader', { name: '折扣' })).toHaveCount(0)
  await expect(dialog.getByText('优惠（已包含）')).toBeVisible()
  await expect(dialog.locator('dd').last()).toHaveText('39.70')
})

test('math review keeps missing scores distinct from zero and renders model output as text', async ({ page }) => {
  const dialog = await preview(page, 'learning_math_box', {
    activity: '数学作业', mastery: 'n/a', missing_fields: ['score', 'total'],
    wrong_questions: [{ no: '3', question: '<em>38+27=?</em>', student_answer: '55',
      correct_answer: '65', answer_source: '模型推算', error_type: '计算失误' }],
    training_plan: [{ focus: '两位数加法的进位', drills: ['46+38'], minutes: 10 }],
  })
  await expect(dialog).toContainText('没有得分率')
  await expect(dialog).not.toContainText('得分率 0%')
  await expect(dialog).toContainText('score、total')
  await expect(dialog.getByRole('table')).toContainText('<em>38+27=?</em>')
  await expect(dialog.locator('em')).toHaveCount(0)
  await expect(dialog.getByRole('table')).toContainText('计算失误')
  await expect(dialog).toContainText('两位数加法的进位')
  await expect(dialog.getByRole('listitem')).toHaveText('46+38')
})

test('requirement preview connects the document to the original source', async ({ page }) => {
  const dialog = await preview(page, 'wms_requirement_box', {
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

async function composer(page: Page, scope: string) {
  // Neither path should trigger a live model call, even if the form picks the wrong API.
  await page.route(/\/api\/(trigger|structure)$/, route =>
    route.fulfill({ status: 400, json: { error: '请核对输入' } }))
  await page.goto('/?view=grid&scope=' + scope)
  await page.getByRole('region', { name: '任务管理' }).getByRole('button', { name: '提交任务' }).click()
  return page.getByRole('dialog')
}

test('the current scope and declared text capability determine the destination', async ({ page }) => {
  await page.route('**/api/data', async route => {
    const data: Dashboard = await (await route.fetch()).json()
    // Move this capability to a different box to catch hardcoded destinations.
    for (const box of data.box_stats) {
      for (const entry of box.task_entries) entry.accepts_free_text = box.box_id === 'wms_design_box'
    }
    await route.fulfill({ json: data })
  })
  const dialog = await composer(page, 'WMS')
  const target = dialog.getByRole('combobox', { name: 'BeeBox' })
  await expect(target).toHaveValue('wms_design_box')
  await expect(target.locator('option[value="learning_math_box"]')).toHaveCount(0)
  await dialog.getByLabel('任务描述').fill('  新增出库规则  ')
  const posted = page.waitForRequest('**/api/structure')
  await dialog.getByRole('button', { name: '提交任务' }).click()
  expect((await posted).postDataJSON()).toEqual({
    box_id: 'wms_design_box', task_type: 'handle_design_request', text: '新增出库规则',
  })
  await expect(dialog.getByRole('alert')).toHaveText('请核对输入')
  await expect(dialog.getByLabel('任务描述')).toHaveValue('  新增出库规则  ')
})

test('learning inputs keep numeric and array types and omit blank fields', async ({ page }) => {
  const dialog = await composer(page, 'Learning')
  const target = dialog.getByRole('combobox', { name: 'BeeBox' })
  await expect(target.locator('option[value="wms_requirement_box"]')).toHaveCount(0)
  await target.selectOption('learning_math_box')
  await dialog.getByText('补充信息').click()
  await dialog.locator('[name=activity]').fill(' 数学作业 ')
  await dialog.locator('[name=source_kind]').selectOption('observed')
  await dialog.locator('[name=score]').fill('0')
  await dialog.locator('[name=total]').fill('100')
  await dialog.locator('[name=notes]').fill('  ')
  await dialog.locator('[name=errors]').fill('除法算错\n\n 忘记进位')
  const posted = page.waitForRequest('**/api/trigger')
  await dialog.getByRole('button', { name: '提交任务' }).click()
  expect((await posted).postDataJSON()).toEqual({
    box_id: 'learning_math_box', task_type: 'run_math',
    payload: { activity: '数学作业', source_kind: 'observed', score: 0, total: 100, errors: ['除法算错', '忘记进位'] },
  })
})

test('receipt upload uses the declared formats and keeps HEIC bytes for server decoding', async ({ page }) => {
  const dialog = await composer(page, '__all__')
  await dialog.getByRole('combobox', { name: 'BeeBox' }).selectOption('receipt_capture_box')
  const manifest = await page.request.get('/api/boxes/receipt_capture_box')
  const media = (await manifest.json()).tasks[0].media_fields[0]
  const input = dialog.locator('input[type=file]:not([capture])')
  await expect(input).toHaveAttribute('accept', media.accept.join(','))
  const buffer = readFileSync(new URL('../../tests/fixtures/receipt_sample.heic', import.meta.url))
  await input.setInputFiles({ name: 'sample.heic', mimeType: 'image/heic', buffer })
  await expect(dialog.getByText('sample.heic')).toBeVisible()
  await expect(dialog.locator('img')).toHaveCount(0)
  const posted = page.waitForRequest('**/api/trigger')
  await dialog.getByRole('button', { name: '提交任务' }).click()
  expect((await posted).postDataJSON().payload).toEqual({ photo: 'data:image/heic;base64,' + buffer.toString('base64') })
})
