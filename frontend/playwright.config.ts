import { defineConfig } from '@playwright/test'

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
    command: 'python3 -m kanban.web --port 18765 --store frontend/test-results/console.jsonl',
    url: 'http://127.0.0.1:18765/',
    reuseExistingServer: false,
  },
})
