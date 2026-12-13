import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { AuthGate } from './AuthGate'

const account = { id: 'account-1', email: 'alice@example.com' }
const jwt = { mode: 'jwt', user: null, email_enabled: true, google_enabled: true }
const password = 'a fixture password long enough'

function navigate(hash: string) {
  act(() => {
    window.history.replaceState(null, '', '/' + hash)
    window.dispatchEvent(new Event('hashchange'))
  })
}

function mount() {
  return render(
    <AuthGate>
      {(user) => (
        <main>
          <h1>Task monitor</h1>
          {user && <button onClick={user.signOut}>Sign out {user.email}</button>}
        </main>
      )}
    </AuthGate>,
  )
}

function setPassword(label: string, value = password) {
  fireEvent.change(screen.getByLabelText(label, { exact: true }), { target: { value } })
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
  window.history.replaceState(null, '', '/')
})

describe('AuthGate', () => {
  it('opens legacy mode without a sign-in form', async () => {
    vi.stubGlobal('fetch', vi.fn(async () => Response.json({ mode: 'legacy', user: null })))
    mount()
    expect(await screen.findByRole('heading', { name: 'Task monitor' })).toBeTruthy()
    expect(screen.queryByRole('heading', { name: 'Sign in' })).toBeNull()
  })

  it('gates the workspace, signs in and signs out with same-origin requests', async () => {
    const fetchMock = vi.fn(async (path: string) => {
      if (path === '/auth/session') return Response.json(jwt)
      if (path === '/auth/login') return Response.json(account)
      return new Response(null, { status: 204 })
    })
    vi.stubGlobal('fetch', fetchMock)
    navigate('?task=example#monitor')
    mount()

    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeTruthy()
    expect(screen.queryByRole('heading', { name: 'Task monitor' })).toBeNull()
    expect(screen.getByRole('link', { name: 'Continue with Google' }).getAttribute('href')).toBe('/auth/google/start')
    fireEvent.change(screen.getByLabelText('Email address'), { target: { value: account.email } })
    setPassword('Password')
    fireEvent.click(screen.getByRole('button', { name: 'Sign in' }))
    expect(await screen.findByRole('heading', { name: 'Task monitor' })).toBeTruthy()
    expect(fetchMock).toHaveBeenCalledWith('/auth/login', expect.objectContaining({
      method: 'POST', body: JSON.stringify({ email: account.email, password }),
    }))

    fireEvent.click(screen.getByRole('button', { name: 'Sign out alice@example.com' }))
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeTruthy()
    expect(fetchMock).toHaveBeenCalledWith('/auth/logout', expect.objectContaining({ method: 'POST' }))
    expect(window.location.search).toBe('')
  })

  it('requests verification and recovery links and shows generic confirmation', async () => {
    const fetchMock = vi.fn(async (path: string) => path === '/auth/session'
      ? Response.json(jwt)
      : Response.json({ message: 'Request accepted.' }, { status: 202 }))
    vi.stubGlobal('fetch', fetchMock)
    navigate('#register')
    mount()

    for (const [hash, button, endpoint] of [
      ['#register', 'Send verification link', '/auth/register'],
      ['#forgot-password', 'Send reset link', '/auth/forgot-password'],
    ]) {
      navigate(hash)
      const email = await screen.findByLabelText('Email address')
      expect(screen.queryByLabelText('Password')).toBeNull()
      fireEvent.change(email, { target: { value: account.email } })
      fireEvent.click(screen.getByRole('button', { name: button }))
      expect((await screen.findByRole('status')).textContent).toMatch(/If this email address is eligible/)
      expect(fetchMock).toHaveBeenCalledWith(endpoint, expect.objectContaining({
        body: JSON.stringify({ email: account.email }),
      }))
    }
  })

  it('applies the reset link from the fragment and clears it after saving', async () => {
    const token = 'a'.repeat(43)
    const fetchMock = vi.fn(async (path: string) => path === '/auth/session'
      ? Response.json(jwt)
      : new Response(null, { status: 204 }))
    vi.stubGlobal('fetch', fetchMock)
    navigate('#reset-password?token=' + token)
    mount()
    expect(await screen.findByRole('heading', { name: 'Reset your password' })).toBeTruthy()
    setPassword('New password')
    setPassword('Confirm password', 'a different fixture password')
    fireEvent.click(screen.getByRole('button', { name: 'Save new password' }))
    expect(screen.getByRole('alert').textContent).toBe('The passwords must match.')
    expect(fetchMock).toHaveBeenCalledTimes(1)

    setPassword('Confirm password')
    fireEvent.click(screen.getByRole('button', { name: 'Save new password' }))
    expect(await screen.findByRole('heading', { name: 'Sign in' })).toBeTruthy()
    expect(screen.getByRole('status').textContent).toMatch(/Your password was reset/)
    expect(fetchMock).toHaveBeenCalledWith('/auth/reset-password', expect.objectContaining({
      body: JSON.stringify({ token, password }),
    }))
    expect(window.location.hash).toBe('#sign-in')
  })

  it('hides an open workspace when a session check detects revocation', async () => {
    const fetchMock = vi.fn()
      .mockResolvedValueOnce(Response.json({ ...jwt, user: account }))
      .mockResolvedValueOnce(Response.json(jwt))
    vi.stubGlobal('fetch', fetchMock)
    mount()

    expect(await screen.findByRole('heading', { name: 'Task monitor' })).toBeTruthy()
    act(() => window.dispatchEvent(new Event('focus')))
    await waitFor(() => expect(screen.queryByRole('heading', { name: 'Task monitor' })).toBeNull())
    expect(screen.getByRole('heading', { name: 'Sign in' })).toBeTruthy()
  })
})
