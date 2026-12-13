import { ArrowRight, ScanSearch, X } from 'lucide-react'
import { useId, useLayoutEffect, useRef, useState } from 'react'

const UUID = /^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$/i

export function taskIdFrom(value: string | null) {
  const id = value?.trim().toLowerCase()
  return id && UUID.test(id) ? id : null
}

type WatchTaskDialogProps = {
  taskId: string | null
  onWatch: (taskId: string) => void
  onStop: () => void
  onDismiss: () => void
}

export function WatchTaskDialog({ taskId, onWatch, onStop, onDismiss }: WatchTaskDialogProps) {
  const dialog = useRef<HTMLDialogElement>(null)
  const input = useRef<HTMLInputElement>(null)
  const [draft, setDraft] = useState(taskId ?? '')
  const [invalid, setInvalid] = useState(false)
  const titleId = useId()
  const inputId = useId()
  const errorId = useId()

  useLayoutEffect(() => {
    const element = dialog.current
    if (!element) return
    element.showModal()
    input.current?.focus()
    input.current?.select()
    return () => element.close()
  }, [])

  return (
    <dialog ref={dialog} className="watch-dialog surface-dialog" aria-labelledby={titleId} onCancel={(event) => {
      event.preventDefault()
      onDismiss()
    }}>
      <form onSubmit={(event) => {
        event.preventDefault()
        const id = taskIdFrom(draft)
        if (!id) {
          setInvalid(true)
          input.current?.focus()
          return
        }
        onWatch(id)
      }}>
        <div className="watch-dialog__heading">
          <span className="watch-dialog__mark"><ScanSearch size={20} aria-hidden="true" /></span>
          <h2 id={titleId}>Watch a task</h2>
          <button type="button" className="icon-button" onClick={onDismiss} aria-label="Close task lookup">
            <X size={19} aria-hidden="true" />
          </button>
        </div>
        <p>Enter a task ID to follow its live events and approvals.</p>
        <label htmlFor={inputId}>Task ID</label>
        <input
          id={inputId}
          ref={input}
          placeholder="Paste a task UUID"
          value={draft}
          aria-invalid={invalid}
          aria-describedby={invalid ? errorId : undefined}
          autoComplete="off"
          spellCheck={false}
          onChange={(event) => {
            setDraft(event.target.value)
            setInvalid(false)
          }}
        />
        {invalid && <p className="watch-dialog__error" id={errorId} role="alert">Enter a valid task UUID.</p>}
        <div className="watch-dialog__actions">
          {taskId && <button className="button button--quiet" type="button" onClick={onStop}>Stop watching</button>}
          <button className="button button--primary" type="submit">
            Watch task <ArrowRight size={17} aria-hidden="true" />
          </button>
        </div>
      </form>
    </dialog>
  )
}
