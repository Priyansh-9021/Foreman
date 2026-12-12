import { ArrowRight, Workflow, X } from 'lucide-react'
import { StrictMode, useState, useSyncExternalStore } from 'react'
import type { FormEvent } from 'react'
import { createRoot } from 'react-dom/client'
import '@fontsource-variable/inter'
import '@fontsource/instrument-serif/latin-400.css'
import { AgentGraph } from './AgentGraph'
import { ApprovalModal } from './ApprovalModal'
import { EventTimeline } from './EventTimeline'
import { MemoryExplorer } from './MemoryExplorer'
import { ThemeToggle } from './ThemeToggle'
import { useThemePreference } from './theme-preference'
import './site.css'

const UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i

function setTaskUrl(taskId: string | null) {
  const url = new URL(window.location.href)
  if (taskId) url.searchParams.set('task', taskId)
  else url.searchParams.delete('task')
  window.history.replaceState(null, '', url)
}

function subscribeToView(listener: () => void) {
  window.addEventListener('hashchange', listener)
  return () => window.removeEventListener('hashchange', listener)
}

function isMemoryView() {
  return window.location.hash === '#memories'
}

function App() {
  const { theme, changeTheme } = useThemePreference()
  const showMemory = useSyncExternalStore(subscribeToView, isMemoryView)
  const [taskId, setTaskId] = useState(() => {
    const id = new URLSearchParams(window.location.search).get('task')
    return id && UUID.test(id) ? id.toLowerCase() : null
  })
  const [draft, setDraft] = useState(taskId ?? '')
  const [watchAttempt, setWatchAttempt] = useState(0)
  const [invalid, setInvalid] = useState(false)

  function watchTask(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const id = draft.trim().toLowerCase()
    const valid = UUID.test(id)
    setInvalid(!valid)
    if (!valid) return
    setDraft(id)
    setWatchAttempt((attempt) => attempt + 1)
    setTaskId(id)
    setTaskUrl(id)
  }

  return (
    <>
      <header className="site-header">
        <div className="site-header__inner">
          <span className="site-header__brand">
            <span className="site-mark" aria-hidden="true"><Workflow size={19} /></span>
            <span>Foreman</span>
          </span>
          <div className="site-header__actions">
            <nav className="site-nav" aria-label="Workspace">
              <a href="#monitor" aria-current={showMemory ? undefined : 'page'}>Task monitor</a>
              <a href="#memories" aria-current={showMemory ? 'page' : undefined}>Memories</a>
            </nav>
            <ThemeToggle theme={theme} onThemeChange={changeTheme} />
          </div>
        </div>
      </header>
      <main className="workspace">
        <div hidden={showMemory}>
          <h1>Task monitor</h1>
          <form className="task-form" onSubmit={watchTask}>
            <label htmlFor="task-id">Task ID</label>
            <div className="task-form__actions">
              <input
                id="task-id"
                name="task"
                placeholder="Paste a task UUID"
                value={draft}
                aria-invalid={invalid}
                aria-describedby={invalid ? 'task-error' : undefined}
                autoComplete="off"
                spellCheck={false}
                onChange={(event) => {
                  setDraft(event.target.value)
                  setInvalid(false)
                }}
              />
              <button className="watch-button" type="submit">
                Watch task <ArrowRight size={16} aria-hidden="true" />
              </button>
              {taskId && (
                <button
                  className="stop-button"
                  type="button"
                  aria-label="Stop watching"
                  title="Stop watching"
                  onClick={() => {
                    setTaskId(null)
                    setTaskUrl(null)
                  }}
                >
                  <X size={17} aria-hidden="true" />
                </button>
              )}
            </div>
            {invalid && <p id="task-error" role="alert">Enter a valid task UUID.</p>}
          </form>
        </div>
        <div key={watchAttempt}>
          <ApprovalModal taskId={taskId} />
          <div hidden={showMemory}>
            <div className="task-monitor">
              <AgentGraph taskId={taskId} theme={theme} />
              <EventTimeline taskId={taskId} />
            </div>
          </div>
        </div>
        {showMemory && <MemoryExplorer taskId={taskId} />}
      </main>
    </>
  )
}

createRoot(document.getElementById('root')!).render(
  <StrictMode><App /></StrictMode>,
)
