import { Check, ShieldAlert, X } from 'lucide-react'
import { useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react'
import { normalizeTaskId, useTaskEvents } from './task-events'
import type { TaskStreamAction } from './task-events'
import './approval-modal.css'

export type ApprovalModalProps = {
  taskId: string | null
}

type Decision = 'approved' | 'rejected'
type ReviewCall = {
  id: string
  name: string
  args: Record<string, unknown>
  requires_approval: boolean
}
type PendingApproval = {
  id: string
  reason: string
  prompt: string
  worker: string | null
  calls: ReviewCall[]
}
type Receipt = { status: string; pending_approval_id: string | null }
type Notice = { kind: 'status' | 'alert'; message: string; approvalId: string }

async function readResponse<T>(response: Response, fallback: string): Promise<T> {
  if (response.ok) return response.json() as Promise<T>
  const error: { detail?: unknown } | null = await response.json().catch(() => null)
  throw new Error(typeof error?.detail === 'string' ? error.detail : fallback)
}

function receiptMessage(decision: Decision, receipt: Receipt) {
  if (decision === 'rejected') return 'Request rejected. The task ended.'
  if (receipt.pending_approval_id) return 'Approval recorded. Another review is pending.'
  if (receipt.status === 'failed') return 'Approval recorded. The task failed.'
  if (receipt.status === 'completed') return 'Approval recorded. The task completed.'
  return 'Approval recorded. The task is continuing.'
}

export function ApprovalModal({ taskId }: ApprovalModalProps) {
  const id = normalizeTaskId(taskId)
  return id ? <TaskApproval key={id} taskId={id} /> : null
}

function TaskApproval({ taskId }: { taskId: string }) {
  const baseUrl = `/tasks/${encodeURIComponent(taskId)}/approvals`
  const [approval, setApproval] = useState<PendingApproval | null>(null)
  const [dismissedId, setDismissedId] = useState<string | null>(null)
  const [revision, setRevision] = useState(0)
  const [loadError, setLoadError] = useState('')
  const [notice, setNotice] = useState<Notice | null>(null)
  const [submitting, setSubmitting] = useState<Decision | null>(null)
  const read = useRef<AbortController | null>(null)
  const write = useRef<AbortController | null>(null)

  const reload = useCallback(() => {
    read.current?.abort()
    setRevision((previous) => previous + 1)
  }, [])

  const onEvent = useCallback((action: TaskStreamAction) => {
    if (action.type === 'connection') {
      if (action.connection === 'live') reload()
      return
    }
    const { type, data } = action.event
    if (typeof data.approval_id !== 'string') return
    if (type === 'approval.decided') {
      setApproval((previous) => previous?.id === data.approval_id ? null : previous)
      reload()
    }
    if (type === 'approval.requested') reload()
  }, [reload])

  useTaskEvents(taskId, onEvent)

  useEffect(() => {
    const controller = new AbortController()
    read.current = controller
    fetch(`${baseUrl}/pending`, { signal: controller.signal, cache: 'no-store' })
      .then((response) => readResponse<PendingApproval | null>(response, 'Could not check for approvals.'))
      .then((pending) => {
        if (controller.signal.aborted) return
        setApproval(pending)
        setLoadError('')
      })
      .catch((error: unknown) => {
        if (!controller.signal.aborted) {
          setLoadError(error instanceof Error ? error.message : 'Could not check for approvals.')
        }
      })
    return () => controller.abort()
  }, [baseUrl, revision])

  useEffect(() => () => write.current?.abort(), [])

  async function decide(request: PendingApproval, decision: Decision, resolution: string) {
    if (write.current) return
    const controller = new AbortController()
    write.current = controller
    setSubmitting(decision)
    setNotice(null)
    const fallback = 'Could not confirm the decision. Check task activity or retry if the request is still pending.'
    try {
      const response = await fetch(`${baseUrl}/${encodeURIComponent(request.id)}/decision`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        signal: controller.signal,
        body: JSON.stringify({
          decision,
          human_resolution: decision === 'approved' && request.calls.length === 0 ? resolution.trim() : undefined,
        }),
      })
      const receipt = await readResponse<Receipt>(response, fallback)
      if (controller.signal.aborted) return
      setApproval((previous) => previous?.id === request.id ? null : previous)
      setNotice({ kind: 'status', approvalId: request.id, message: receiptMessage(decision, receipt) })
    } catch (error) {
      if (!controller.signal.aborted) {
        const message = error instanceof Error && !(error instanceof TypeError) ? error.message : fallback
        setNotice({ kind: 'alert', approvalId: request.id, message })
      }
    } finally {
      write.current = null
      if (!controller.signal.aborted) {
        setSubmitting(null)
        reload()
      }
    }
  }

  const isOpen = approval !== null && dismissedId !== approval.id
  const dialogError = notice?.kind === 'alert' && notice.approvalId === approval?.id ? notice.message : ''

  return (
    <>
      {approval && (
        <button className="approval-trigger" type="button" onClick={() => setDismissedId(null)}>
          <ShieldAlert size={16} aria-hidden="true" /> Review pending approval
        </button>
      )}
      {loadError && (
        <div className="approval-notice" data-error="true">
          <span role="status">{loadError}</span>
          <button type="button" onClick={reload}>Retry approval check</button>
        </div>
      )}
      {notice && !(isOpen && dialogError) && (
        <p className="approval-notice" data-error={notice.kind === 'alert'} role={notice.kind}>{notice.message}</p>
      )}
      {isOpen && (
        <ApprovalDialog
          key={approval.id}
          approval={approval}
          submitting={submitting}
          error={dialogError}
          onDismiss={() => setDismissedId(approval.id)}
          onDecide={(decision, resolution) => void decide(approval, decision, resolution)}
        />
      )}
    </>
  )
}

function ApprovalDialog({ approval, submitting, error, onDismiss, onDecide }: {
  approval: PendingApproval
  submitting: Decision | null
  error: string
  onDismiss: () => void
  onDecide: (decision: Decision, resolution: string) => void
}) {
  const dialog = useRef<HTMLDialogElement>(null)
  const heading = useRef<HTMLHeadingElement>(null)
  const titleId = useId()
  const reasonId = useId()
  const resolutionId = useId()
  const [resolution, setResolution] = useState('')
  const isToolBatch = approval.calls.length > 0

  useLayoutEffect(() => {
    const element = dialog.current
    if (!element) return
    element.showModal()
    heading.current?.focus()
    return () => element.close()
  }, [])

  return (
    <dialog
      className="approval-dialog surface-dialog"
      ref={dialog}
      aria-labelledby={titleId}
      aria-describedby={reasonId}
      onCancel={(event) => {
        event.preventDefault()
        onDismiss()
      }}
    >
      <form onSubmit={(event) => {
        event.preventDefault()
        if (!submitting && (isToolBatch || resolution.trim())) onDecide('approved', resolution)
      }}>
        <div className="approval-dialog__content">
          <header className="approval-dialog__header">
            <span className="approval-dialog__icon"><ShieldAlert size={22} aria-hidden="true" /></span>
            <div>
              <h2 id={titleId} ref={heading} tabIndex={-1}>Approval required</h2>
              <p className="approval-dialog__reason" id={reasonId}>{approval.reason}</p>
            </div>
            <button className="approval-dialog__close" type="button" onClick={onDismiss} aria-label="Close approval review">
              <X size={19} aria-hidden="true" />
            </button>
          </header>
          <details className="approval-dialog__prompt">
            <summary>Original task</summary>
            <p>{approval.prompt}</p>
          </details>
          {isToolBatch ? (
            <>
              <h3>Tool calls from {approval.worker}</h3>
              <ol className="approval-dialog__calls">
                {approval.calls.map((call) => (
                  <li key={call.id}>
                    <div className="approval-dialog__call-label">
                      <code>{call.name}</code>
                      <span data-gated={call.requires_approval}>{call.requires_approval ? 'Requires approval' : 'Runs with batch'}</span>
                    </div>
                    <pre aria-label={`Arguments for ${call.name}`}>{JSON.stringify(call.args, null, 2)}</pre>
                  </li>
                ))}
              </ol>
            </>
          ) : (
            <div className="approval-dialog__resolution">
              <label htmlFor={resolutionId}>Human resolution</label>
              <textarea
                id={resolutionId}
                rows={3}
                disabled={Boolean(submitting)}
                value={resolution}
                placeholder="Describe how you resolved this handoff"
                onChange={(event) => setResolution(event.target.value)}
              />
            </div>
          )}
          {error && <p className="approval-dialog__error" role="alert">{error}</p>}
        </div>
        <footer className="approval-dialog__footer">
          <span className="approval-dialog__hint" role="status">
            {submitting ? 'Saving decision…' : 'Rejecting ends this task.'}
          </span>
          <div className="approval-dialog__actions">
            <button type="button" className="approval-dialog__reject" disabled={Boolean(submitting)} onClick={() => onDecide('rejected', '')}>
              Reject
            </button>
            <button type="submit" className="approval-dialog__approve" disabled={Boolean(submitting) || (!isToolBatch && !resolution.trim())}>
              <Check size={16} aria-hidden="true" /> {isToolBatch ? 'Approve & resume' : 'Approve & complete'}
            </button>
          </div>
        </footer>
      </form>
    </dialog>
  )
}
