import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { WorkspaceShell } from './WorkspaceShell'

function renderWorkspace(narrow: boolean) {
  vi.stubGlobal('matchMedia', (query: string) => ({
    matches: narrow && query === '(max-width: 900px)',
    addEventListener: vi.fn(), removeEventListener: vi.fn(),
    addListener: vi.fn(), removeListener: vi.fn(),
  }))
  const onNewTask = vi.fn()
  render(
    <WorkspaceShell
      showMemory={false}
      theme="light"
      onThemeChange={vi.fn()}
      onNewTask={onNewTask}
      onWatchTask={vi.fn()}
      watchDisabled={false}
    >
      <h1>Task monitor</h1>
    </WorkspaceShell>,
  )
  return onNewTask
}

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('WorkspaceShell navigation', () => {
  it('lets the same control close and reopen desktop navigation', () => {
    renderWorkspace(false)
    const close = screen.getByRole('button', { name: 'Close sidebar' })
    const panel = document.getElementById(close.getAttribute('aria-controls')!)
    expect(close.getAttribute('aria-expanded')).toBe('true')
    expect(screen.getByRole('link', { name: 'Task monitor' }).getAttribute('aria-current')).toBe('page')

    fireEvent.click(close)
    expect(screen.queryByRole('navigation', { name: 'Workspace' })).toBeNull()
    expect(panel?.hasAttribute('inert')).toBe(true)
    expect(screen.getByRole('main').hasAttribute('inert')).toBe(false)

    fireEvent.click(screen.getByRole('button', { name: 'Open sidebar' }))
    expect(panel?.hasAttribute('inert')).toBe(false)
    expect(screen.getByRole('navigation', { name: 'Workspace' })).toBeTruthy()
  })

  it('dismisses the mobile drawer with Escape and returns focus to the menu', () => {
    renderWorkspace(true)
    const toggle = screen.getByRole('button', { name: 'Open sidebar' })
    fireEvent.click(toggle)
    expect(document.getElementById('workspace')?.hasAttribute('inert')).toBe(true)

    const item = screen.getByRole('link', { name: 'Memories' })
    item.focus()
    fireEvent.keyDown(item, { key: 'Escape' })
    expect(document.activeElement).toBe(toggle)
    expect(toggle.getAttribute('aria-expanded')).toBe('false')
    expect(screen.getByRole('main').hasAttribute('inert')).toBe(false)
  })

  it('closes the mobile drawer when opening the composer', () => {
    const newTask = renderWorkspace(true)
    const toggle = screen.getByRole('button', { name: 'Open sidebar' })
    fireEvent.click(toggle)
    fireEvent.click(screen.getByRole('button', { name: 'New task' }))

    expect(toggle.getAttribute('aria-expanded')).toBe('false')
    expect(newTask).toHaveBeenCalledOnce()
  })
})
