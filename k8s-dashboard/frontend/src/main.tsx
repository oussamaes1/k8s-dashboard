import React from 'react'
import ReactDOM from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { BrowserRouter } from 'react-router-dom'
import App from './App'
import ErrorBoundary from './components/ErrorBoundary'
import ToastContainer from './components/Toast'
import { useAuthStore, useClusterStore } from './store'
import './index.css'

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      refetchOnWindowFocus: false,
      retry: 3,
      retryDelay: (attemptIndex) => Math.min(1000 * 2 ** attemptIndex, 30000),
      staleTime: 30000,
      gcTime: 300000,
    },
  },
})

// Never show one cluster's or one user's data after switching to another.
useClusterStore.subscribe((state, previous) => {
  if (state.currentCluster?.id !== previous.currentCluster?.id) queryClient.resetQueries()
})
useAuthStore.subscribe((state, previous) => {
  if (state.token !== previous.token) queryClient.resetQueries()
})

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <ErrorBoundary>
      <QueryClientProvider client={queryClient}>
        <BrowserRouter>
          <App />
          <ToastContainer />
        </BrowserRouter>
      </QueryClientProvider>
    </ErrorBoundary>
  </React.StrictMode>,
)
