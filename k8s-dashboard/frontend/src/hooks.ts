import { useQuery } from '@tanstack/react-query'
import api from './services/api'

export interface AppConfig {
  demo_mode: boolean
  allow_signup: boolean
  write_actions: boolean
}

/** Server features the UI adapts to (demo mode, sign-up, write actions). */
export function useAppConfig(): AppConfig | undefined {
  return useQuery({
    queryKey: ['app-config'],
    queryFn: () => api.get('/auth/config').then((res) => res.data as AppConfig),
    staleTime: Infinity,
  }).data
}

/** "3d", "5h" or "12m" since an ISO timestamp. */
export function age(created?: string | null): string {
  if (!created) return 'N/A'
  const minutes = Math.max(0, Math.floor((Date.now() - new Date(created).getTime()) / 60000))
  if (minutes < 60) return `${minutes}m`
  if (minutes < 1440) return `${Math.floor(minutes / 60)}h`
  return `${Math.floor(minutes / 1440)}d`
}
