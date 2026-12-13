import { ArrowUpRight, LoaderCircle, SquarePen } from 'lucide-react'
import { MotionConfig } from 'motion/react'
import { lazy, StrictMode, Suspense, useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { createRoot } from 'react-dom/client'
import '@fontsource-variable/manrope'
import '@fontsource/ibm-plex-mono/latin-400.css'
import { AgentGraph } from './AgentGraph'
import { AuthGate } from './AuthGate'
import type { WorkspaceAccount } from './AuthGate'
import { ApprovalModal } from './ApprovalModal'
import { EventTimeline } from './EventTimeline'
import { MemoryExplorer } from './MemoryExplorer'
import { WatchTaskDialog, taskIdFrom } from './WatchTaskDialog'
import { WorkspaceShell } from './WorkspaceShell'
import { useThemePreference } from './theme-preference'
import type { Theme } from './theme-preference'
import { MAX_PROMPT_LENGTH, useTaskSubmission } from './task-submission'
import './site.css'

const TaskOutput = lazy(() => import('./TaskOutput').then(({ TaskOutput }) => ({ default: TaskOutput })))

const submissionMessages = {
  idle: '',
  reserving: 'Preparing task…',
  connecting: 'Connecting to live updates…',
  submitting: 'Sending to the queue…',
  submitted: 'Task submitted',
}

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

function App({
  account, theme, changeTheme,
}: {
  account?: WorkspaceAccount
  theme: Theme
  changeTheme: (theme: Theme) => void
}) {
  const showMemory = useSyncExternalStore(subscribeToView, isMemoryView)
  const [taskId, setTaskId] = useState(() => taskIdFrom(new URLSearchParams(window.location.search).get('task')))
  const [prompt, setPrompt] = useState('')
  const [watchAttempt, setWatchAttempt] = useState(0)
  const [watchOpen, setWatchOpen] = useState(false)
  const [focusComposer, setFocusComposer] = useState(false)
  const composer = useRef<HTMLTextAreaElement>(null)

  function watch(id: string, reconnect = true) {
    if (reconnect) setWatchAttempt((attempt) => attempt + 1)
    setTaskId(id)
    setTaskUrl(id)
  }

  const submission = useTaskSubmission(watch)
  const state = submission.state
  const failed = state.phase === 'failed'
  const retry = failed && state.task?.prompt === prompt.trim()
  const feedback = failed ? state.message : submissionMessages[state.phase]

  useEffect(() => {
    if (focusComposer && !showMemory && !submission.busy) {
      composer.current?.focus()
      setFocusComposer(false)
    }
  }, [focusComposer, showMemory, submission.busy])

  function newTask() {
    if (state.phase === 'submitted' && prompt.trim() === state.task.prompt) {
      setPrompt('')
      submission.clearFeedback()
    }
    if (showMemory) window.location.hash = '#monitor'
    setFocusComposer(true)
  }

  return (
    <WorkspaceShell
      showMemory={showMemory}
      theme={theme}
      onThemeChange={changeTheme}
      onNewTask={newTask}
      onWatchTask={() => setWatchOpen(true)}
      watchDisabled={submission.busy}
      account={account}
    >
      <div className="workspace-notices"><ApprovalModal key={watchAttempt} taskId={taskId} /></div>
      <section className="monitor-view" aria-labelledby="monitor-title" hidden={showMemory}>
        <header className="workspace-heading workspace-enter">
          <div>
            <h1 id="monitor-title">Task monitor</h1>
            <p>Assign work to your specialists and follow the run through to its final answer.</p>
          </div>
          {taskId && (
            <div className="watched-task" title={taskId}>
              <span aria-hidden="true" />
              <span>Watching</span>
              <code>{taskId.slice(0, 8)}…</code>
            </div>
          )}
        </header>
        <form
          className="prompt-form workspace-enter"
          onSubmit={(event) => {
            event.preventDefault()
            submission.submit(prompt)
          }}
        >
          <div className="prompt-form__intro">
            <span className="prompt-form__mark"><SquarePen size={21} aria-hidden="true" /></span>
            <div>
              <label htmlFor="task-prompt">Task prompt</label>
              <p id="prompt-guidance">Describe the outcome you want and any constraints.</p>
            </div>
          </div>
          <div className="prompt-form__editor">
            <textarea
              ref={composer}
              id="task-prompt"
              placeholder="What should Foreman work on?"
              aria-describedby="prompt-guidance"
              rows={2}
              required
              maxLength={MAX_PROMPT_LENGTH}
              disabled={submission.busy}
              value={prompt}
              onChange={(event) => setPrompt(event.target.value)}
              onKeyDown={(event) => {
                if (event.key === 'Enter' && (event.ctrlKey || event.metaKey) && !event.nativeEvent.isComposing) {
                  event.preventDefault()
                  submission.submit(prompt)
                }
              }}
            />
            <div className="prompt-form__footer">
              <div className="prompt-form__status" role={failed ? 'alert' : 'status'}>{feedback}</div>
              <div className="prompt-form__actions">
                <span className="prompt-form__shortcut" aria-hidden="true"><kbd>Ctrl</kbd><kbd>↵</kbd></span>
                <button
                  className="button button--primary run-button"
                  type="submit"
                  disabled={submission.busy || !prompt.trim()}
                  aria-keyshortcuts="Control+Enter Meta+Enter"
                >
                  {retry ? 'Retry task' : 'Run task'}
                  {submission.busy
                    ? <LoaderCircle className="run-button__spinner" size={17} aria-hidden="true" />
                    : <ArrowUpRight size={17} aria-hidden="true" />}
                </button>
              </div>
            </div>
          </div>
        </form>

        {!showMemory && taskId && (
          <Suspense fallback={null}>
            <TaskOutput key={`output-${watchAttempt}`} taskId={taskId} />
          </Suspense>
        )}

        <div className="task-monitor workspace-enter" key={watchAttempt}>
          <AgentGraph taskId={taskId} theme={theme} />
          <EventTimeline taskId={taskId} preferEventCount />
        </div>
      </section>
      {showMemory && <MemoryExplorer taskId={taskId} className="workspace-enter" />}
      {watchOpen && (
        <WatchTaskDialog
          taskId={taskId}
          onDismiss={() => setWatchOpen(false)}
          onWatch={(id) => {
            submission.clearFeedback()
            watch(id)
            setWatchOpen(false)
            if (showMemory) window.location.hash = '#monitor'
          }}
          onStop={() => {
            submission.clearFeedback()
            setTaskId(null)
            setTaskUrl(null)
            setWatchOpen(false)
          }}
        />
      )}
    </WorkspaceShell>
  )
}

function Foreman() {
  const { theme, changeTheme } = useThemePreference()
  return (
    <AuthGate>
      {(account) => <App key={account?.id} account={account} theme={theme} changeTheme={changeTheme} />}
    </AuthGate>
  )
}

createRoot(document.getElementById('root')!).render(
  <StrictMode><MotionConfig reducedMotion="user"><Foreman /></MotionConfig></StrictMode>,
)
