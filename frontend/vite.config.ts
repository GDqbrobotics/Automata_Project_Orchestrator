import { defineConfig } from 'vite';

// Dev-server port. Must track backend/config/global.yaml `frontend.dev_port`
// (launch_gui.py reads that value to detect an already-running dev server);
// keep the two in sync when either changes. The UI itself connects directly
// to the backend WebSocket (VITE_WS_URL, injected by launch_gui.py from
// global.yaml `frontend.port`) — no proxying is involved for it.
//
// The ONE exception: HTTP requests the browser makes to the dev server that
// only the backend can answer — the vision capture images
// (/api/vision-image/<object_id>, served by the backend's frontend server
// from the real vision system's captures directory). The browser cannot
// reach that server directly (CORS + a second origin), so the dev server
// proxies it. The target port follows the same precedence as the WS URL:
// VITE_BACKEND_PORT (injected by launch_gui.py) else global.yaml's default.
const backendHttpPort = process.env.VITE_BACKEND_PORT || '8080';

export default defineConfig({
  server: {
    port: 3000,
    proxy: {
      '/api/vision-image': {
        target: `http://localhost:${backendHttpPort}`,
        changeOrigin: true,
      },
    },
  },
});
