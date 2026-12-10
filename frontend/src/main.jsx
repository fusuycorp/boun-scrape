import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.jsx'

// Automatically recover from version skew / stale cached asset hashes across rolling deployments
window.addEventListener(
  'error',
  (e) => {
    const el = e.target;
    if (el && (el.tagName === 'LINK' || el.tagName === 'SCRIPT')) {
      const src = el.href || el.src;
      if (src && src.includes('/assets/')) {
        const key = `asset_retry_${src}`;
        if (!sessionStorage.getItem(key)) {
          sessionStorage.setItem(key, '1');
          window.location.reload();
        }
      }
    }
  },
  true
);

// Recover from stale dynamic chunk imports on deployment updates
window.addEventListener('vite:preloadError', (event) => {
  event.preventDefault();
  window.location.reload();
});

createRoot(document.getElementById('root')).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
