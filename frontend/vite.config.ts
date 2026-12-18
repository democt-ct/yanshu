import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'
import tailwindcss from '@tailwindcss/vite'

export default defineConfig({
  base: '/static/studio/',
  plugins: [react(), tailwindcss()],
  build: {
    outDir: '../app/static/studio',
    emptyOutDir: true,
    sourcemap: false,
  },
  server: {
    port: 5173,
    proxy: {
      '/api': 'http://127.0.0.1:8000',
      '/chat': 'http://127.0.0.1:8000',
      '/documents': 'http://127.0.0.1:8000',
      '/agent': 'http://127.0.0.1:8000',
      '/auth': 'http://127.0.0.1:8000',
    },
  },
})
