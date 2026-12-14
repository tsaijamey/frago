import { defineConfig, Plugin } from 'vite'
import react from '@vitejs/plugin-react'
import path from 'path'

// Fix file:// protocol and script loading order issues
function fixFileProtocol(): Plugin {
  return {
    name: 'fix-file-protocol',
    // 只在 build 阶段生效。dev 下若也剥掉 type="module"，main.tsx 会被当成
    // classic script 加载失败，React 永远挂不上，页面卡在「启动中…」。
    apply: 'build',
    transformIndexHtml(html) {
      // 1. Remove crossorigin and type="module" attributes (causes CORS errors under file:// protocol)
      let result = html
        .replace(/ crossorigin/g, '')
        .replace(/ type="module"/g, '');

      // 2. Move script from head to end of body (ensure DOM is parsed)
      const scriptMatch = result.match(/<script src="[^"]+"><\/script>/);
      if (scriptMatch) {
        const script = scriptMatch[0];
        result = result
          .replace(script, '')  // Remove from head
          .replace('</body>', `  ${script}\n  </body>`);  // Add to end of body
      }

      return result;
    },
  }
}

export default defineConfig({
  plugins: [react(), fixFileProtocol()],
  // Use relative paths, support file:// protocol
  base: './',
  resolve: {
    alias: {
      '@': path.resolve(__dirname, './src'),
    },
  },
  build: {
    outDir: '../server/assets',
    emptyOutDir: true,
    sourcemap: false,
    // 这个包要能在 file:// 下打开，所以 `inlineDynamicImports` 必须开着，主包无法再
    // 按路由拆小。默认 500KB 的提示在这里永远是红的，调成实际主包的量级，让真正
    // 新长出来的大块（比如又打进一整份图表库）仍能触发提示。
    chunkSizeWarningLimit: 2000,
    // Disable module preload to avoid CORS issues under file:// protocol
    modulePreload: false,
    rollupOptions: {
      output: {
        // Simplify output structure
        entryFileNames: 'assets/[name]-[hash].js',
        chunkFileNames: 'assets/[name]-[hash].js',
        assetFileNames: 'assets/[name]-[hash].[ext]',
        // Use IIFE format to avoid ES modules CORS issues under file:// protocol
        format: 'iife',
        inlineDynamicImports: true,
      },
    },
  },
  server: {
    port: 5173,
    strictPort: true,
    // mermaid 图的样式放在包内资源目录，与 frago view、frago apps 共用一份，不在前端根下。
    fs: { allow: ['.', '../resources/viewer/mermaid'] },
    // dev 下前端独立起服务，接口与推送转给本机后端，页面拿到的是真实数据。
    //
    // 8093 上跑的是**装好的那份 frago**，不是仓库这份。改了 Python 之后在 dev 页面上
    // 看不出来——页面拿到的记录仍然由装好的那份翻译。要验 Python 改动，先
    // `uv run frago server restart` 把仓库这份装成系统 frago。
    proxy: {
      '/api': {
        target: 'http://127.0.0.1:8093',
        changeOrigin: true,
        configure: (proxy) => {
          proxy.on('proxyReq', (proxyReq) => {
            if (proxyReq.getHeader('origin')) {
              proxyReq.setHeader('origin', 'http://127.0.0.1:8093')
            }
          })
        },
      },
      '/app': {
        target: 'http://127.0.0.1:8093',
        changeOrigin: true,
        configure: (proxy) => {
          proxy.on('proxyReq', (proxyReq) => {
            if (proxyReq.getHeader('origin')) {
              proxyReq.setHeader('origin', 'http://127.0.0.1:8093')
            }
          })
        },
      },
      '/ws': {
        target: 'ws://127.0.0.1:8093',
        changeOrigin: true,
        ws: true,
        configure: (proxy) => {
          proxy.on('proxyReqWs', (proxyReq) => {
            if (proxyReq.getHeader('origin')) {
              proxyReq.setHeader('origin', 'http://127.0.0.1:8093')
            }
          })
        },
      },
    },
  },
})
