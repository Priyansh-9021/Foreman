import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ThemeToggle } from './ThemeToggle'
import { useThemePreference } from './theme-preference'

const KEY = 'foreman.theme'

function WorkspaceTheme() {
  const { theme, changeTheme } = useThemePreference()
  return <ThemeToggle theme={theme} onThemeChange={changeTheme} />
}

function toggle() {
  return screen.getByRole('button', { name: 'Dark olive mode' })
}

function syncStorage(key: string | null, storageArea: Storage = window.localStorage) {
  act(() => window.dispatchEvent(new StorageEvent('storage', { key, storageArea })))
}

describe('ThemeToggle', () => {
  let themeColor: HTMLMetaElement

  beforeEach(() => {
    window.localStorage.clear()
    themeColor = document.createElement('meta')
    themeColor.name = 'theme-color'
    document.head.append(themeColor)
  })

  afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    window.localStorage.clear()
    themeColor.remove()
    delete document.documentElement.dataset.theme
  })

  it('reports the selected state and asks its parent to switch modes', () => {
    const onThemeChange = vi.fn()
    const { rerender } = render(<ThemeToggle theme="light" onThemeChange={onThemeChange} className="workspace-theme" />)
    expect(toggle().classList.contains('workspace-theme')).toBe(true)
    expect(toggle().getAttribute('aria-pressed')).toBe('false')
    fireEvent.click(toggle())
    expect(onThemeChange).toHaveBeenLastCalledWith('dark')

    rerender(<ThemeToggle theme="dark" onThemeChange={onThemeChange} />)
    expect(toggle().getAttribute('aria-pressed')).toBe('true')
    fireEvent.click(toggle())
    expect(onThemeChange).toHaveBeenLastCalledWith('light')
  })

  it.each([null, 'unrecognized'])('defaults to light for stored preference %s', (saved) => {
    if (saved !== null) window.localStorage.setItem(KEY, saved)
    render(<WorkspaceTheme />)

    expect(toggle().getAttribute('aria-pressed')).toBe('false')
    expect(document.documentElement.dataset.theme).toBe('light')
    expect(themeColor.content).toBe('#f5f0e6')
  })

  it('saves both modes and restores the last choice after remounting', () => {
    const { unmount } = render(<WorkspaceTheme />)
    fireEvent.click(toggle())
    expect(window.localStorage.getItem(KEY)).toBe('dark')
    expect(document.documentElement.dataset.theme).toBe('dark')
    expect(themeColor.content).toBe('#1b2114')

    unmount()
    render(<WorkspaceTheme />)
    expect(toggle().getAttribute('aria-pressed')).toBe('true')
    fireEvent.click(toggle())
    expect(window.localStorage.getItem(KEY)).toBe('light')
    expect(document.documentElement.dataset.theme).toBe('light')
  })

  it('updates when another tab changes or clears the theme preference', () => {
    render(<WorkspaceTheme />)
    window.localStorage.setItem(KEY, 'dark')
    syncStorage('other-setting')
    syncStorage(KEY, window.sessionStorage)
    expect(toggle().getAttribute('aria-pressed')).toBe('false')

    syncStorage(KEY)
    expect(toggle().getAttribute('aria-pressed')).toBe('true')
    window.localStorage.clear()
    syncStorage(null)
    expect(toggle().getAttribute('aria-pressed')).toBe('false')
  })

  it('switches for the current page even when storage is unavailable', () => {
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(() => { throw new DOMException('Blocked', 'SecurityError') })
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(() => { throw new DOMException('Blocked', 'SecurityError') })
    render(<WorkspaceTheme />)

    expect(document.documentElement.dataset.theme).toBe('light')
    fireEvent.click(toggle())
    expect(toggle().getAttribute('aria-pressed')).toBe('true')
    expect(document.documentElement.dataset.theme).toBe('dark')
  })
})
