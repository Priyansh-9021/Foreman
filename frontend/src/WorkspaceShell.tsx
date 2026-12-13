import { Archive, LogOut, ScanSearch, SquarePen, Waypoints, Workflow } from 'lucide-react'
import { motion } from 'motion/react'
import { useEffect, useId, useRef, useState, useSyncExternalStore } from 'react'
import type { ReactNode } from 'react'
import type { WorkspaceAccount } from './AuthGate'
import { ThemeToggle } from './ThemeToggle'
import type { Theme } from './theme-preference'

type WorkspaceShellProps = {
  showMemory: boolean
  theme: Theme
  onThemeChange: (theme: Theme) => void
  onNewTask: () => void
  onWatchTask: () => void
  watchDisabled: boolean
  account?: WorkspaceAccount
  children: ReactNode
}

const NARROW_VIEW = '(max-width: 900px)'
const destinations = [
  { href: '#monitor', label: 'Task monitor', icon: Workflow },
  { href: '#memories', label: 'Memories', icon: Archive },
] as const

function isNarrow() {
  return window.matchMedia(NARROW_VIEW).matches
}

function subscribeToWidth(notify: () => void) {
  const media = window.matchMedia(NARROW_VIEW)
  media.addEventListener('change', notify)
  return () => media.removeEventListener('change', notify)
}

export function WorkspaceShell({
  showMemory, theme, onThemeChange, onNewTask, onWatchTask, watchDisabled, account, children,
}: WorkspaceShellProps) {
  const narrow = useSyncExternalStore(subscribeToWidth, isNarrow)
  const [desktopOpen, setDesktopOpen] = useState(true)
  const [drawerOpen, setDrawerOpen] = useState(false)
  const toggle = useRef<HTMLButtonElement>(null)
  const sidebar = useRef<HTMLElement>(null)
  const navigationId = useId()
  const open = narrow ? drawerOpen : desktopOpen
  const overlay = narrow && open

  useEffect(() => {
    if (!narrow) setDrawerOpen(false)
  }, [narrow])

  function setNavigation(next: boolean) {
    if (narrow) setDrawerOpen(next)
    else setDesktopOpen(next)
  }

  function dismiss() {
    setNavigation(false)
    toggle.current?.focus()
  }

  return (
    <div
      className="site-shell"
      data-sidebar-open={open}
      data-overlay={overlay}
      onKeyDown={(event) => {
        if (event.key === 'Escape' && open && (
          event.target === toggle.current || sidebar.current?.contains(event.target as Node)
        )) {
          event.preventDefault()
          dismiss()
        }
      }}
    >
      <a className="skip-link" href="#workspace" inert={overlay} onClick={(event) => {
        event.preventDefault()
        document.getElementById('workspace')?.focus()
      }}>Skip to workspace</a>
      <header className="workspace-bar">
        <button
          ref={toggle}
          type="button"
          className="sidebar-toggle"
          aria-label={open ? 'Close sidebar' : 'Open sidebar'}
          title={open ? 'Close sidebar' : 'Open sidebar'}
          aria-controls={navigationId}
          aria-expanded={open}
          onClick={() => setNavigation(!open)}
        >
          <span className="sidebar-toggle__glyph" aria-hidden="true"><i /><i /><i /></span>
        </button>
        <div className="workspace-bar__path">
          <span className="workspace-bar__brand">Foreman</span>
          <span className="workspace-bar__view">{showMemory ? 'Memories' : 'Task monitor'}</span>
        </div>
        <div className="workspace-bar__actions">
          <button
            className="button button--quiet watch-trigger"
            type="button"
            aria-haspopup="dialog"
            disabled={watchDisabled}
            onClick={() => {
              if (overlay) setDrawerOpen(false)
              onWatchTask()
            }}
          >
            <ScanSearch size={17} aria-hidden="true" /> Watch task
          </button>
        </div>
      </header>
      <div className="sidebar-frame">
        <aside className="sidebar" id={navigationId} ref={sidebar} inert={!open} aria-hidden={!open}>
          <a className="sidebar__brand" href="#monitor" onClick={() => {
            if (narrow) dismiss()
          }}>
            <span className="site-mark" aria-hidden="true"><Waypoints size={23} strokeWidth={2.2} /></span>
            <span>Foreman</span>
          </a>
          <button className="sidebar__compose" type="button" onClick={() => {
            if (narrow) setDrawerOpen(false)
            onNewTask()
          }}>
            <SquarePen size={18} aria-hidden="true" /> New task
          </button>
          <nav className="workspace-nav" aria-label="Workspace">
            {destinations.map(({ href, label, icon: Icon }) => {
              const active = (href === '#memories') === showMemory
              return (
                <a key={href} href={href} aria-current={active ? 'page' : undefined} onClick={() => {
                  if (narrow) dismiss()
                }}>
                  {active && <motion.span className="workspace-nav__selection" layoutId="current-view" aria-hidden="true"
                    transition={{ type: 'spring', stiffness: 500, damping: 40 }} />}
                  <Icon size={19} aria-hidden="true" />
                  <span>{label}</span>
                </a>
              )
            })}
          </nav>
          <div className="sidebar__footer">
            {account && (
              <div className="sidebar-account">
                <span className="sidebar-account__email">{account.email}</span>
                <button type="button" disabled={account.signingOut} onClick={account.signOut}>
                  <LogOut size={16} aria-hidden="true" /> {account.signingOut ? 'Signing out…' : 'Sign out'}
                </button>
                {account.error && <p role="alert">{account.error}</p>}
              </div>
            )}
            <ThemeToggle theme={theme} onThemeChange={onThemeChange} />
          </div>
        </aside>
      </div>
      <button
        className="sidebar-scrim"
        type="button"
        aria-label="Dismiss sidebar"
        aria-hidden={!overlay}
        inert={!overlay}
        tabIndex={-1}
        onClick={dismiss}
      />
      <main className="workspace" id="workspace" tabIndex={-1} inert={overlay}>
        {children}
      </main>
    </div>
  )
}
