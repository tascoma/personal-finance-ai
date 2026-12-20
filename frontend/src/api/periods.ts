import { del, get, post } from './client'
import type {
  Period,
  PeriodCreate,
  PeriodDetailResponse,
} from '../types'

export function fetchPeriods(): Promise<Period[]> {
  return get<Period[]>('/periods')
}

export function fetchPeriodDetail(periodId: string): Promise<PeriodDetailResponse> {
  return get<PeriodDetailResponse>(`/periods/${periodId}`)
}

export function createPeriod(body: PeriodCreate): Promise<Period> {
  return post<Period>('/periods', body)
}

export function reopenPeriod(periodId: string): Promise<Period> {
  return post<Period>(`/periods/${periodId}/reopen`)
}

export function deletePeriod(periodId: string): Promise<{ ok: boolean }> {
  return del<{ ok: boolean }>(`/periods/${periodId}`)
}
