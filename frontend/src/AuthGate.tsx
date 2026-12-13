import { ArrowRight, LoaderCircle, Waypoints } from 'lucide-react'
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from 'react'
import type { FormEvent, ReactNode } from 'react'
import './auth.css'

type User = { id: string; email: string }
type Session = {
  mode: 'jwt' | 'legacy'
  user: User | null
  email_enabled: boolean
  google_enabled: boolean
}

export type WorkspaceAccount = User & {
  signingOut: boolean
  error: string
  signOut: () => void
}

const MIN_PASSWORD_LENGTH = 15
const MAX_PASSWORD_LENGTH = 128

const pages = {
  'sign-in': { title: 'Sign in', description: 'Open your Foreman workspace.', button: 'Sign in', endpoint: 'login' },
  'register': { title: 'Create an account', description: 'We’ll send a link to verify your email and choose a password.', button: 'Send verification link', endpoint: 'register' },
  'forgot-password': { title: 'Forgot password', description: 'Enter your email to request a reset link.', button: 'Send reset link', endpoint: 'forgot-password' },
  'verify-email': { title: 'Verify your email', description: 'Choose a password to activate your Foreman account.', button: 'Verify and save password', endpoint: 'verify-email' },
  'reset-password': { title: 'Reset your password', description: 'Choose a new password for your Foreman account.', button: 'Save new password', endpoint: 'reset-password' },
} as const

type Page = keyof typeof pages
type FormResult = { user?: User; message?: string; proofApplied?: boolean }

function subscribeToHash(notify: () => void) {
  window.addEventListener('hashchange', notify)
  return () => window.removeEventListener('hashchange', notify)
}

function readHash() {
  return window.location.hash.slice(1)
}

function showPage(page: string, { replace = false, clearTask = false } = {}) {
  const url = new URL(window.location.href)
  url.hash = page
  if (clearTask) url.searchParams.delete('task')
  if (replace) {
    window.history.replaceState(null, '', url)
    window.dispatchEvent(new Event('hashchange'))
  } else {
    window.location.hash = url.hash
  }
}

async function postAccount(endpoint: string, body: object = {}, signal?: AbortSignal) {
  const response = await fetch('/auth/' + endpoint, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal,
  })
  if (!response.ok) {
    const error = await response.json().catch(() => null)
    throw new Error(typeof error?.detail === 'string' ? error.detail : 'Foreman could not complete your request.')
  }
  return response
}

export function AuthGate({ children }: { children: (account?: WorkspaceAccount) => ReactNode }) {
  const hash = useSyncExternalStore(subscribeToHash, readHash)
  const [section, params] = hash.split('?', 2)
  const page = Object.hasOwn(pages, section) ? section as Page : 'sign-in'
  const query = new URLSearchParams(params)
  const proofPage = page === 'verify-email' || page === 'reset-password'
  const [session, setSession] = useState<Session | null>(null)
  const [unavailable, setUnavailable] = useState(false)
  const [notice, setNotice] = useState('')
  const [signingOut, setSigningOut] = useState(false)
  const [signOutError, setSignOutError] = useState('')
  const requestNumber = useRef(0)

  const refresh = useCallback(async (signal?: AbortSignal) => {
    const number = ++requestNumber.current
    try {
      const response = await fetch('/auth/session', { cache: 'no-store', signal })
      if (!response.ok) throw new Error('Session unavailable')
      const status: Session = await response.json()
      if (status.mode !== 'jwt' && status.mode !== 'legacy') throw new Error('Invalid session response')
      if (signal?.aborted || number !== requestNumber.current) return
      setSession(status)
      setUnavailable(false)
    } catch {
      if (!signal?.aborted && number === requestNumber.current) setUnavailable(true)
    }
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    const check = () => {
      if (document.visibilityState !== 'hidden') void refresh(controller.signal)
    }
    void refresh(controller.signal)
    window.addEventListener('focus', check)
    const timer = window.setInterval(check, 60_000)
    return () => {
      controller.abort()
      window.removeEventListener('focus', check)
      window.clearInterval(timer)
    }
  }, [refresh])

  function handleResult({ user, message, proofApplied }: FormResult) {
    setNotice(message ?? '')
    if (user) {
      requestNumber.current += 1
      setSession((previous) => previous ? { ...previous, user } : previous)
      showPage(section === 'memories' ? 'memories' : 'monitor', { replace: true })
    } else if (proofApplied) {
      showPage('sign-in', { replace: true })
      void refresh()
    }
  }

  async function signOut() {
    setSignOutError('')
    setSigningOut(true)
    try {
      await postAccount('logout')
      requestNumber.current += 1
      setSession((previous) => previous ? { ...previous, user: null } : previous)
      setNotice('')
      showPage('sign-in', { replace: true, clearTask: true })
    } catch (error) {
      setSignOutError(error instanceof Error ? error.message : 'Could not sign out.')
    } finally {
      setSigningOut(false)
    }
  }

  if (!session) {
    return (
      <AccountLayout title="Open Foreman">
        {unavailable ? (
          <>
            <p role="alert">Foreman could not check your sign-in status.</p>
            <button type="button" className="button button--primary" onClick={() => void refresh()}>Try again</button>
          </>
        ) : <p role="status" className="account-status"><LoaderCircle size={17} aria-hidden="true" /> Checking sign-in…</p>}
      </AccountLayout>
    )
  }

  if (session.mode === 'legacy') return children()
  if (session.user && !proofPage) {
    return children({ ...session.user, signingOut, error: signOutError, signOut })
  }

  return (
    <AccountForm
      key={hash}
      page={page}
      emailEnabled={session.email_enabled}
      googleEnabled={session.google_enabled}
      token={query.get('token')}
      googleError={page === 'sign-in' && query.get('error') === 'google'}
      notice={page === 'sign-in' ? notice : ''}
      onResult={handleResult}
    />
  )
}

function AccountLayout({ title, children }: { title: string; children: ReactNode }) {
  return (
    <main className="account-page">
      <section className="account-card workspace-enter" aria-labelledby="account-title">
        <div className="account-brand"><span className="site-mark"><Waypoints size={22} aria-hidden="true" /></span> Foreman</div>
        <h1 id="account-title">{title}</h1>
        {children}
      </section>
    </main>
  )
}

function AccountForm({
  page, emailEnabled, googleEnabled, token, googleError, notice, onResult,
}: {
  page: Page
  emailEnabled: boolean
  googleEnabled: boolean
  token: string | null
  googleError: boolean
  notice: string
  onResult: (result: FormResult) => void
}) {
  const [error, setError] = useState('')
  const [message, setMessage] = useState('')
  const [pending, setPending] = useState(false)
  const active = useRef<AbortController | null>(null)
  useEffect(() => () => active.current?.abort(), [])

  const content = pages[page]
  const proofPage = page === 'verify-email' || page === 'reset-password'
  const hasPassword = page === 'sign-in' || proofPage
  const hasProof = !!token && /^[A-Za-z0-9_-]{43}$/.test(token)
  const emailUnavailable = (page === 'register' || page === 'forgot-password') && !emailEnabled

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (active.current) return
    setError('')
    setMessage('')
    const fields = new FormData(event.currentTarget)
    const password = String(fields.get('password') ?? '')
    if (proofPage && password !== fields.get('confirmPassword')) {
      setError('The passwords must match.')
      return
    }

    const controller = new AbortController()
    active.current = controller
    setPending(true)
    const email = fields.get('email')
    const body = proofPage ? { token, password } : hasPassword ? { email, password } : { email }
    try {
      const response = await postAccount(content.endpoint, body, controller.signal)
      if (controller.signal.aborted) return
      if (page === 'sign-in') {
        const user: User = await response.json()
        if (!controller.signal.aborted) onResult({ user })
      } else if (proofPage) {
        onResult({
          proofApplied: true,
          message: page === 'verify-email'
            ? 'Your email is verified. You can sign in now.'
            : 'Your password was reset. Sign in with your new password.',
        })
      } else {
        setMessage('If this email address is eligible, check your inbox for a link.')
      }
    } catch (failure) {
      if (!controller.signal.aborted) {
        setError(failure instanceof Error ? failure.message : 'Foreman could not complete your request.')
      }
    } finally {
      active.current = null
      if (!controller.signal.aborted) setPending(false)
    }
  }

  const problem = error || (googleError ? 'Google sign-in didn’t finish. If you already have a password, use it to sign in.' : '')
  return (
    <AccountLayout title={content.title}>
      <p>{content.description}</p>
      {notice && !problem && <p className="account-message" role="status">{notice}</p>}
      {problem && <p className="account-message account-message--error" role="alert">{problem}</p>}
      {message && <p className="account-message" role="status">{message}</p>}

      {emailUnavailable ? (
        <p className="account-message account-message--error" role="alert">Account email is unavailable.</p>
      ) : proofPage && !hasProof ? (
        <p className="account-message account-message--error" role="alert">This link is incomplete. Request a new one.</p>
      ) : (
        <form className="account-form" onSubmit={submit}>
          {!proofPage && (
            <label>Email address
              <input type="email" name="email" autoComplete="username" autoCapitalize="none" required />
            </label>
          )}
          {hasPassword && (
            <label>{proofPage ? 'New password' : 'Password'}
              <input
                type="password"
                name="password"
                autoComplete={proofPage ? 'new-password' : 'current-password'}
                minLength={proofPage ? MIN_PASSWORD_LENGTH : undefined}
                maxLength={MAX_PASSWORD_LENGTH}
                aria-describedby={proofPage ? 'account-password-help' : undefined}
                required
              />
            </label>
          )}
          {proofPage && (
            <>
              <small id="account-password-help">Use at least {MIN_PASSWORD_LENGTH} characters.</small>
              <label>Confirm password
                <input type="password" name="confirmPassword" autoComplete="new-password" maxLength={MAX_PASSWORD_LENGTH} required />
              </label>
            </>
          )}
          <button className="button button--primary" type="submit" disabled={pending}>
            {pending ? <LoaderCircle size={18} aria-hidden="true" /> : <ArrowRight size={18} aria-hidden="true" />}
            {pending ? 'Please wait…' : content.button}
          </button>
        </form>
      )}

      {page === 'sign-in' && googleEnabled && (
        <a className="button button--quiet account-google" href="/auth/google/start">Continue with Google</a>
      )}
      <nav className="account-links" aria-label="Accounts">
        {page !== 'sign-in' && <a href="#sign-in">Back to sign in</a>}
        {emailEnabled && (page === 'sign-in' || page === 'verify-email') && <a href="#register">{page === 'verify-email' ? 'Request a new link' : 'Create an account'}</a>}
        {emailEnabled && (page === 'sign-in' || page === 'reset-password') && <a href="#forgot-password">{page === 'reset-password' ? 'Request a new link' : 'Forgot password?'}</a>}
      </nav>
    </AccountLayout>
  )
}
