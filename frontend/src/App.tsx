import { type ReactNode } from 'react'
import { Navigate, Routes, Route, useParams } from 'react-router'
import { useAuth } from './contexts/useAuth'
import ErrorBoundary from './components/ErrorBoundary'
import DashboardPage from './pages/DashboardPage'
import AccountsPage from './pages/AccountsPage'
import LedgerPage from './pages/LedgerPage'
import StatementsPage from './pages/StatementsPage'
import PeriodsListPage from './pages/PeriodsListPage'
import PeriodDetailPage from './pages/PeriodDetailPage'
import CloseWizardPage from './pages/CloseWizardPage'
import LoginPage from './pages/LoginPage'
import Assistant from './components/assistant/Assistant'

function ProtectedRoute({ children }: { children: ReactNode }) {
  const { token, isLoading } = useAuth()
  if (isLoading) return <div style={{ padding: 24, color: 'var(--text-3)' }}>Loading…</div>
  if (!token) return <Navigate to="/login" replace />
  return <>{children}</>
}

function ToClose() {
  const { periodId } = useParams()
  return <Navigate to={`/periods/${periodId}/close`} replace />
}

export default function App() {
  const { token } = useAuth()
  return (
    <ErrorBoundary>
      <Routes>
        <Route path="/login" element={<LoginPage />} />
        <Route path="/" element={<ProtectedRoute><DashboardPage /></ProtectedRoute>} />
        <Route path="/accounts" element={<ProtectedRoute><AccountsPage /></ProtectedRoute>} />
        <Route path="/statements" element={<ProtectedRoute><StatementsPage /></ProtectedRoute>} />
        {/* Legacy redirect */}
        <Route path="/ledger/statements" element={<Navigate to="/statements" replace />} />
        <Route path="/ledger" element={<ProtectedRoute><LedgerPage /></ProtectedRoute>} />
        <Route path="/periods" element={<ProtectedRoute><PeriodsListPage /></ProtectedRoute>} />
        <Route path="/periods/:periodId" element={<ProtectedRoute><PeriodDetailPage /></ProtectedRoute>} />
        <Route path="/periods/:periodId/close" element={<ProtectedRoute><CloseWizardPage /></ProtectedRoute>} />
        {/* Journal and Reconcile are steps of the close now */}
        <Route path="/periods/:periodId/journal" element={<ToClose />} />
        <Route path="/periods/:periodId/reconcile" element={<ToClose />} />
        <Route path="*" element={<Navigate to="/" replace />} />
      </Routes>
      {token && <Assistant />}
    </ErrorBoundary>
  )
}
