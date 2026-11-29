import { defineConfig } from 'vitest/config';
import react from '@vitejs/plugin-react';

export default defineConfig({
  plugins: [react()],
  server: { host: '127.0.0.1', port: 5173 },
  test: {
    environment: 'jsdom',
    setupFiles: './src/test-setup.ts',
    css: true,
    restoreMocks: true,
    // 流式用例走真实定时器 + 进程内 mock，不监听任何端口（无端口冲突面）。
    testTimeout: 15000,
  },
});
