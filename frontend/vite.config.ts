import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

const backend = process.env.BEEOS_BACKEND || 'http://127.0.0.1:8765'

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: { '/api': backend, '/workshop': backend, '/vendor': backend },
  },
  build: {
    outDir: '../kanban/dist',
    emptyOutDir: true,
    assetsDir: 'console-assets',
  },
})
