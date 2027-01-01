import path from 'node:path'
import { fileURLToPath } from 'node:url'
import react from '@vitejs/plugin-react'
import { defineConfig } from 'vite'

const rootDir = path.dirname(fileURLToPath(import.meta.url))

export default defineConfig({
  plugins: [react()],
  resolve: {
    dedupe: ['react', 'react-dom'],
    alias: {
      react: path.resolve(rootDir, 'node_modules/react'),
      'react-dom': path.resolve(rootDir, 'node_modules/react-dom'),
    },
  },
  optimizeDeps: {
    include: ['react', 'react-dom', 'antd', '@ant-design/icons', 'dayjs'],
  },
  server: {
    // 只监听本机回环：0.0.0.0 会把 dev server 暴露到局域网；
    // 需要手机/其它机器访问请显式改 host 并在后端配置 WEB_API_TOKEN。
    host: '127.0.0.1',
    port: 5173,
    proxy: {
      '/api': {
        target: process.env.ZSTOCK_API_PROXY || 'http://127.0.0.1:18081',
        changeOrigin: true,
      },
    },
  },
})
