import { get, post, streamPost } from './client'
import type { CloseState, OrchestrationEvent, StatedBalanceItem } from '../types'

export function fetchCloseState(periodId: string): Promise<CloseState> {
  return get<CloseState>(`/periods/${periodId}/close`)
}

export function ingestStream(periodId: string, documentId?: string): AsyncGenerator<OrchestrationEvent> {
  return streamPost<OrchestrationEvent>(
    `/periods/${periodId}/close/ingest`,
    documentId ? { document_id: documentId } : {},
  )
}

export function closePost(periodId: string): Promise<CloseState> {
  return post<CloseState>(`/periods/${periodId}/close/post`)
}

/** Move a posted row to another account: its entry is posted again with the change. */
export function closeRecategorize(periodId: string, rawTxnId: string, accountCode: number): Promise<CloseState> {
  return post<CloseState>(`/periods/${periodId}/close/recategorize`, { raw_txn_id: rawTxnId, account_code: accountCode })
}

export function closeSaveBalances(periodId: string, items: StatedBalanceItem[]): Promise<CloseState> {
  return post<CloseState>(`/periods/${periodId}/close/balances`, items)
}

export function closeReconcile(periodId: string): Promise<CloseState> {
  return post<CloseState>(`/periods/${periodId}/close/reconcile`)
}

/** Post the market adjustments the user approved. */
export function closeMarketAdjustments(periodId: string, accountCodes: number[]): Promise<CloseState> {
  return post<CloseState>(`/periods/${periodId}/close/market-adjustments`, { account_codes: accountCodes })
}

export function closeFinish(periodId: string): Promise<CloseState> {
  return post<CloseState>(`/periods/${periodId}/close/finish`)
}
