import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// 默认连本机后端；同时跑多套时用 BITAGENT_API 指到另一个
const API = process.env.BITAGENT_API ?? 'http://127.0.0.1:18200';

export default defineConfig({
  plugins: [react()],
  resolve: {
    preserveSymlinks: true,
  },
  server: {
    host: '127.0.0.1',
    port: 5174,
    proxy: {
      '/api': {
        target: API,
        changeOrigin: true,
      },
      '/mcp': {
        target: API,
        changeOrigin: true,
      },
    },
  },
  test: {
    environment: 'jsdom',
    globals: true,
    setupFiles: ['./src/test-setup.ts'],
    testTimeout: 15_000,
  },
});
