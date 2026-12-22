import React from 'react'
import ReactDOM from 'react-dom/client'
import App from './App'
import './index.css'

// Attach CSRF defense-in-depth header on all same-origin /api/* requests.
const origFetch = window.fetch.bind(window)
window.fetch = (input: RequestInfo | URL, init?: RequestInit): Promise<Response> => {
  const url = typeof input === 'string' ? input : input instanceof URL ? input.pathname : input.url
  if (url.startsWith('/api/')) {
    const headers = new Headers(init?.headers)
    if (!headers.has('X-Requested-With')) {
      headers.set('X-Requested-With', 'fetch')
    }
    return origFetch(input, { ...init, headers })
  }
  return origFetch(input, init)
}

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
)
