import { Check, Copy, FileText, LoaderCircle } from 'lucide-react'
import { useEffect, useId, useState } from 'react'
import Markdown from 'react-markdown'
import remarkGfm from 'remark-gfm'
import './task-output.css'

export type TaskOutputProps = { taskId: string }

const taskStatuses = {
  queued: { label: 'Queued', detail: 'Waiting for the agents to start.' },
  running: { label: 'Running', detail: 'The finished answer will appear here.' },
  awaiting_approval: { label: 'Needs review', detail: 'Open the approval request to continue this task.' },
  completed: { label: 'Completed', detail: 'This run completed without a text result.' },
  failed: { label: 'Failed', detail: 'The task ended before producing a final answer.' },
}

type TaskStatus = keyof typeof taskStatuses
type TaskResult = { task_id: string; status: TaskStatus; output: string | null }
type OutputState = { taskId: string; result?: TaskResult; notice?: string }
const refreshInterval = 3_000

export function TaskOutput({ taskId }: TaskOutputProps) {
  const titleId = useId()
  const [state, setState] = useState<OutputState | null>(null)
  const [copyState, setCopyState] = useState<{ taskId: string; status: 'copied' | 'failed' } | null>(null)
  const view = state?.taskId === taskId ? state : null
  const result = view?.result
  const output = typeof result?.output === "string" && result.output.trim() ? result.output : null
  const status = result ? taskStatuses[result.status] : null
  const copied = copyState?.taskId === taskId ? copyState.status : null

  useEffect(() => {
    const controller = new AbortController()
    let timer: number | undefined

    async function refresh() {
      try {
        const response = await fetch(`/tasks/${encodeURIComponent(taskId)}/result`, {
          cache: 'no-store', signal: controller.signal,
        })
        if (controller.signal.aborted) return
        if (response.status === 401 || response.status === 403 || response.status === 404) {
          setState({ taskId, notice: 'This task is unavailable to your account.' })
          return
        }
        if (!response.ok) throw new Error('Task result request failed.')
        const saved = await response.json() as TaskResult
        if (controller.signal.aborted) return
        if (saved.task_id !== taskId || !Object.hasOwn(taskStatuses, saved.status)) {
          throw new Error('Unexpected task result.')
        }
        setState({ taskId, result: saved })
        if (saved.status === 'completed' || saved.status === 'failed') return
      } catch {
        if (controller.signal.aborted) return
        setState((previous) => ({
          taskId,
          result: previous?.taskId === taskId ? previous.result : undefined,
          notice: 'Could not load the result. Retrying…',
        }))
      }
      timer = window.setTimeout(() => void refresh(), refreshInterval)
    }

    void refresh()
    return () => {
      controller.abort()
      window.clearTimeout(timer)
    }
  }, [taskId])

  async function copyOutput() {
    if (!output) return
    try {
      await navigator.clipboard.writeText(output)
      setCopyState({ taskId, status: 'copied' })
    } catch {
      setCopyState({ taskId, status: 'failed' })
    }
  }

  return (
    <section className="task-output workspace-enter" aria-labelledby={titleId}>
      <header className="task-output__header">
        <div className="task-output__heading">
          <FileText size={19} aria-hidden="true" />
          <h2 id={titleId}>Output</h2>
        </div>
        <div className="task-output__actions">
          {status && <span className="task-output__status" data-status={result?.status} role="status">{status.label}</span>}
          {output && (
            <button className="task-output__copy" type="button" onClick={() => void copyOutput()}>
              {copied === 'copied' ? <Check size={16} aria-hidden="true" /> : <Copy size={16} aria-hidden="true" />}
              {copied === 'copied' ? 'Copied' : 'Copy'}
            </button>
          )}
        </div>
      </header>
      {output ? (
        <div className="task-output__body" role="region" aria-label="Final answer" tabIndex={0}>
          <div className="task-output__document">
            <Markdown remarkPlugins={[remarkGfm]} disallowedElements={['img']}>{output}</Markdown>
          </div>
          {copied === 'failed' && <p className="task-output__notice" role="status">Select the output text to copy it.</p>}
        </div>
      ) : (
        <p className="task-output__notice" role="status">
          {!view && <LoaderCircle className="run-button__spinner" size={16} aria-hidden="true" />}
          {view?.notice ?? status?.detail ?? 'Loading task status…'}
        </p>
      )}
    </section>
  )
}
