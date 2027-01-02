// 在两个独立的临时 iBuild 实例验证新建和增量升级。不会连接开发库或修改已有交付目录。
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { existsSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath, pathToFileURL } from 'node:url';

const root = fileURLToPath(new URL('../', import.meta.url));
const scaffold = resolve(process.env.BEEOS_SCAFFOLD_ROOT || join(root, '..', 'SystemScaffold'));
const { withRuntime, freePort } = await import(pathToFileURL(join(scaffold, 'templates/basic_system/scripts/runtime.mjs')));
const { chromium } = createRequire(join(root, 'frontend/package.json'))('playwright');
const python = existsSync(join(root, '.venv/bin/python')) ? join(root, '.venv/bin/python') : 'python3';
assert.ok(existsSync(join(root, 'kanban/dist/index.html')), '请先运行 npm --prefix frontend run build');
const out = mkdtempSync(join(resolve(process.argv[2] || tmpdir()), 'ibuild-'));
console.log('交付证据目录', out);

async function server({database, launch}, dir) {
  const { db } = await database();
  const pg = new URL(db.SPRING_DATASOURCE_URL.slice(5));
  pg.username = db.SPRING_DATASOURCE_USERNAME;
  pg.password = db.SPRING_DATASOURCE_PASSWORD;
  const env = {
    PYTHON_DOTENV_DISABLED: '1', BEEOS_TRUSTED_LOCAL: '1', BEEOS_DATABASE_URL: pg.href, BEEOS_ARTIFACT_DIR: join(dir, 'artifacts'),
    BEEOS_DELIVERY_ROOT: join(dir, 'deliveries'), BEEOS_SCAFFOLD_ROOT: scaffold,
  };
  const init = spawnSync(python, ['-c', 'from runtime.persistence import Database; Database.from_env().apply_migrations()'],
    { env: {PATH:process.env.PATH, HOME:process.env.HOME, ...env}, cwd:root, stdio:'inherit' });
  assert.equal(init.status, 0);
  const port = String(await freePort());
  const web = launch('iBuild', python, ['-m','kanban.web','--port',port], env, root);
  const url = 'http://127.0.0.1:' + port;
  await web.ready(url);
  return url;
}

async function submit(page, url, profile, baseId) {
  const release = profile === 'factory-ai-system';
  const prefix = baseId ? 'upgrade' : release ? 'create' : 'base';
  const steps = baseId ? 6 : release ? 5 : 2;
  const shot = name => page.screenshot({path: join(out,prefix + '-' + name + '.png'), animations:'disabled', fullPage:true});
  await page.goto(url);
  await page.getByRole('region',{name:'业务需求管理'}).getByRole('button',{name:'提交需求'}).click();
  const dialog = page.getByRole('dialog');
  await dialog.getByLabel('业务项目').selectOption(profile);
  await dialog.getByLabel('交付目标').selectOption(release ? 'release' : 'generate');
  if (baseId) await dialog.getByLabel('已有工程编号').fill(baseId);
  const preview = page.waitForResponse(url + '/api/v1/tasks/check');
  await dialog.getByRole('button',{name:'预览交付计划'}).click();
  const plan = await (await preview).json();
  assert.ok(plan.valid, plan.error);
  assert.equal(plan.items.length, steps);
  const confirm = dialog.getByRole('button',{name:'确认提交'});
  await confirm.waitFor();
  if (baseId) {
    assert.match(plan.changes.preview_sha256, /^[a-f0-9]{64}$/);
    assert.ok(plan.changes.created.includes('frontend/src/FactoryPage.vue'));
    assert.ok(plan.changes.updated.includes('system.manifest.json'));
  }
  await shot('plan');
  const submitted = page.waitForResponse(r => r.url() === url + '/api/v1/tasks' && r.request().method() === 'POST',
    {timeout: 990_000});
  await confirm.click();
  const response = await submitted;
  if (baseId) assert.equal(response.request().postDataJSON().payload.preview_sha256, plan.changes.preview_sha256);
  const result = await response.json();
  const checks = [];
  for (const order of result.orders || []) {
    const report = await (await page.request.get(url + '/api/v1/orders/' + order.order_id + '/report')).json();
    const { stage, summary, scope, archive_sha256, project_id } = report.artifact || {};
    console.log(prefix, report.acceptance_status, stage, summary);
    checks.push({stage, accepted:report.acceptance_status, summary, scope, archive_sha256, project_id});
  }
  assert.equal(result.task_status, 'completed', result.error);
  assert.equal(checks.length, steps);
  assert.ok(checks.every(r => r.accepted === 'accepted'));
  const id = checks.at(-1).project_id;
  assert.match(id, /^[a-f0-9]{32}$/);
  assert.notEqual(id, baseId);
  const proof = { profile, task_id:result.task_id, base_id:baseId, changes:plan.changes, checks };
  if (release) {
    const file = join(out, baseId ? 'factory-upgraded.zip' : 'factory-ai-system.zip');
    const link = page.getByRole('link',{name:'下载源码包'});
    await link.waitFor();
    await shot('delivery');
    const download = page.waitForEvent('download');
    await link.click();
    await (await download).saveAs(file);
    proof.verified_download_sha256 = createHash('sha256').update(readFileSync(file)).digest('hex');
    assert.equal(proof.verified_download_sha256, checks.at(-1).archive_sha256);
    console.log('已核对源码包', file, proof.verified_download_sha256);
  }
  writeFileSync(join(out, prefix + '-verification.json'), JSON.stringify(proof,null,2) + '\n');
  return id;
}

for (const upgrade of [false,true]) {
  const dir = mkdtempSync(join(tmpdir(), 'factory-pilot-'));
  try {
    await withRuntime(async runtime => {
      const url = await server(runtime,dir);
      const browser = await chromium.launch();
      try {
        const page = await browser.newPage({viewport:{width:1752,height:1000},locale:'zh-CN'});
        page.setDefaultTimeout(12_000);
        const base = upgrade ? await submit(page,url,'factory-base') : undefined;
        await submit(page,url,'factory-ai-system',base);
        if (base) {
          const dirs = join(dir, 'deliveries');
          const [tenant] = readdirSync(dirs);
          const original = JSON.parse(readFileSync(join(dirs,tenant,base,'source','system.manifest.json'),'utf8'));
          assert.equal(original.resources.length, 3);
          assert.ok(!original.factory);
        }
      } finally {
        await browser.close();
      }
    }, 1_020_000);
  } finally {
    rmSync(dir,{recursive:true,force:true});
  }
}
