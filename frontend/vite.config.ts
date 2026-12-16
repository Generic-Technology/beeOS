import { defineConfig, type Connect } from 'vite'
import react from '@vitejs/plugin-react'

const backend = process.env.BEEOS_BACKEND || 'http://127.0.0.1:8765'

// Match both public Workshop URLs served by kanban.web, including deep links.
function workshopRoute({ middlewares }: { middlewares: Connect.Server }) {
  middlewares.use((req, _res, next) => {
    req.url = req.url?.replace(/^\/workshop\/?(?=\?|$)/, '/workshop.html')
    next()
  })
}

export default defineConfig({
  plugins: [react(), {
    name: 'workshop-route',
    configureServer: workshopRoute,
    configurePreviewServer: workshopRoute,
  }],
  server: {
    proxy: { '/api': backend, '/vendor': backend },
  },
  build: {
    rollupOptions: { input: ['index.html', 'workshop.html'] },
    outDir: '../kanban/dist',
    emptyOutDir: true,
    assetsDir: 'console-assets',
  },
})
