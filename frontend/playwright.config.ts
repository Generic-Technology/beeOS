import { defineConfig } from '@playwright/test'

// 看板与体检台的只读接口读 PostgreSQL 五张表（BEEOS_DATABASE_URL）。
// 本地跑浏览器测试时可用 BEEOS_TEST_DATABASE_URL 提供测试库。
const databaseUrl =
  process.env.BEEOS_TEST_DATABASE_URL || ''

export default defineConfig({
  testDir: './tests',
  timeout: 45000,
  workers: 1,
  use: {
    baseURL: 'http://127.0.0.1:18765',
    channel: process.env.BEEOS_TEST_BROWSER,
    launchOptions: { args: ['--enable-unsafe-swiftshader'] },
  },
  webServer: {
    cwd: '..',
    command: 'python3 -m kanban.web --port 18765',
    url: 'http://127.0.0.1:18765/',
    reuseExistingServer: false,
    env: {
      BEEOS_DATABASE_URL: databaseUrl,
      BEEOS_TRUSTED_LOCAL: '1',
      BEEOS_ACCESS_PRINCIPALS: '',
      PYTHON_DOTENV_DISABLED: '1',
    },
  },
})
