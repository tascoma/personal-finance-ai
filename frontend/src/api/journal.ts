import { del, get, post } from './client'
import type { JournalEntryWithLines, JournalPageResponse, ManualJournalEntryCreate } from '../types'

export function fetchJournalPage(periodId: string): Promise<JournalPageResponse> {
  return get<JournalPageResponse>(`/periods/${periodId}/journal`)
}

export function classifyTransactions(periodId: string): Promise<{ count: number }> {
  return post<{ count: number }>(`/periods/${periodId}/classify`)
}

export function createManualJournalEntry(
  periodId: string,
  body: ManualJournalEntryCreate,
): Promise<JournalEntryWithLines> {
  return post<JournalEntryWithLines>(`/periods/${periodId}/journal/entries`, body)
}

export function deleteJournalEntry(periodId: string, entryId: string): Promise<{ ok: boolean }> {
  return del<{ ok: boolean }>(`/periods/${periodId}/journal/entries/${entryId}`)
}
