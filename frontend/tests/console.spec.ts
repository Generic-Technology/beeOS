import { test, expect } from '@playwright/test'

for (const [width,height] of [[1440,900],[390,844]]) {
  test('topology, navigation and access at '+width, async ({page})=>{
    await page.setViewportSize({ width, height })
    await page.goto('/?scope=WMS&view=topology')
    const canvas = page.locator('.topo-stage canvas')
    await expect(page.locator('.topo-box')).toHaveCount(7)
    await expect(canvas).toBeVisible()
    const snapshot = await canvas.screenshot()
    const colored = await page.evaluate(async url=>{
      const image = new Image()
      image.src = url
      await image.decode()
      const copy = document.createElement('canvas')
      copy.width=image.width
      copy.height=image.height
      const ctx=copy.getContext('2d')!
      ctx.drawImage(image,0,0)
      const rgba=ctx.getImageData(0,0,copy.width,copy.height).data
      let count=0
      for(let n=0;n<rgba.length;n+=4) if (rgba[n+1]-rgba[n]>65) count++
      return count
    },'data:image/png;base64,'+snapshot.toString('base64'))
    expect(colored).toBeGreaterThan(1000)
    expect(await page.evaluate(()=> document.documentElement.scrollWidth)).toBeLessThanOrEqual(width)
    const access = page.locator('.access-log')
    await expect(access).toBeVisible()
    await page.getByRole('button',{name:'折叠接入区'}).click()
    await expect(access).toBeHidden()
    await page.getByRole('button',{name:'展开接入区'}).click()
    await expect(access).toBeVisible()
    await page.locator('[data-box="wms_design_box"]').click()
    await expect(page).toHaveURL(/box=wms_design_box/)
    await page.getByRole('button',{name:'放大',exact:true}).click()
    await expect(page.locator('.topo-zoom')).toContainText('125%')
    await page.getByRole('button',{name:'适应画布'}).click()
    await page.getByRole('button',{name:'平铺视图'}).click()
    await expect(page.locator('.topo-viewport.flat')).toBeVisible()
    if(width<980) await page.getByRole('button',{name:'履约评测',exact:true}).click()
    await expect(page.locator('.run-header')).toContainText('仓储设计')
    await page.getByRole('tab',{name:'操作记录'}).click()
    await expect(page.getByRole('tab',{name:'操作记录'})).toHaveAttribute('aria-selected','true')
  })
}

test('manual math task, evaluation, activity and artifact', async ({page})=>{
  await page.goto('/?scope=Learning')
  await page.getByRole('button',{name:'提交任务',exact:true}).click()
  const dialog=page.getByRole('dialog')
  await dialog.locator('select').first().selectOption('learning_math_box')
  await dialog.getByRole('button',{name:'填入示例'}).click()
  await dialog.getByRole('button',{name:'提交任务'}).click()
  await expect(dialog).toHaveCount(0)
  await expect(page.locator('.run-header')).toContainText('已通过')
  await expect(page.locator('.access-log')).toContainText('kanban.web')
  await page.getByRole('tab',{name:'操作记录'}).click()
  await expect(page.locator('.step').first()).toBeVisible()
  await page.getByRole('button',{name:'查看履约资产'}).click()
  await expect(page.locator('.bee-artifact')).toBeVisible()
  await page.keyboard.press('Escape')
  await page.locator('.choice-bar').getByRole('button',{name:'资产'}).click()
  await page.locator('.asset-row').first().click()
  await expect(page.locator('.bee-artifact')).toBeVisible()
  await page.keyboard.press('Escape')
  await page.getByRole('tab',{name:'履约单'}).click()
  await page.locator('.order-row').first().click()
  await expect(page.locator('.run-header')).toContainText('数学盒')
})
