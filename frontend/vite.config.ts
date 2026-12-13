import react from '@vitejs/plugin-react'
import { defineConfig } from 'vitest/config'

const apiUrl = process.env.FOREMAN_API_URL ?? 'http://127.0.0.1:8000'

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      '/auth': apiUrl,
      '/tasks': apiUrl,
      '/memories': apiUrl,
    },
  },
  test: {
    environment: 'jsdom',
  },
})
