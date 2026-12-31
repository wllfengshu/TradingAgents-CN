import { useCallback, useEffect, useState, type ReactNode } from 'react'
import { Spin } from 'antd'
import { api } from './api'
import LoginPage from './pages/LoginPage'

export default function AuthGate({ children }: { children: ReactNode }) {
  const [ready, setReady] = useState(false)
  const [loginRequired, setLoginRequired] = useState(false)
  const [authenticated, setAuthenticated] = useState(false)
  const [error, setError] = useState('')

  const refresh = useCallback(async () => {
    try {
      const status = await api.authStatus()
      setLoginRequired(status.login_required)
      setAuthenticated(status.authenticated)
      setError('')
    } catch (err) {
      setError(err instanceof Error ? err.message : '无法确认登录状态')
    } finally {
      setReady(true)
    }
  }, [])

  useEffect(() => {
    void refresh()
    const onExpired = () => {
      void refresh()
    }
    window.addEventListener('zstock-auth-required', onExpired)
    return () => window.removeEventListener('zstock-auth-required', onExpired)
  }, [refresh])

  if (!ready) {
    return (
      <div className="zs-login">
        <Spin />
      </div>
    )
  }
  if (error) {
    return (
      <div className="zs-login">
        <div>{error}</div>
      </div>
    )
  }
  if (loginRequired && !authenticated) {
    return <LoginPage onLoggedIn={() => void refresh()} />
  }
  return <>{children}</>
}
