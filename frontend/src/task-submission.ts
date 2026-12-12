import { useCallback, useEffect, useRef, useState } from 'react'
import type { TaskStreamAction } from './task-events'
import { useTaskEvents } from './task-events'

export const MAX_PROMPT_LENGTH = 10_000
const STREAM_TIMEOUT = 10_000
const QUEUE_TIMEOUT = 20_000
const streamError = 'Could not connect to live task updates. Retry to start the task.'
const queueError = 'Could not confirm the queue request. Retry to submit the same task.'

type Submission = { id: string; prompt: string }
type State =
  | { phase: 'idle' }
  | { phase: 'connecting' | 'submitting' | 'submitted'; task: Submission }
  | { phase: 'failed'; task?: Submission; message: string; reconnect?: boolean }
type Attempt = { task: Submission; controller: AbortController; timer: number; posting: boolean }

async function queueTask(task: Submission, signal: AbortSignal) {
  try {
    const response = await fetch('/tasks', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ task_id: task.id, prompt: task.prompt }),
      signal,
    })
    const body = await response.json()
    if (response.ok && body?.task_id === task.id) return null
    return typeof body?.detail === 'string' ? body.detail : queueError
  } catch {
    return queueError
  }
}

export function useTaskSubmission(watch: (id: string, reconnect: boolean) => void) {
  const [state, setState] = useState<State>({ phase: 'idle' })
  const active = useRef<Attempt | null>(null)
  const busy = state.phase === 'connecting' || state.phase === 'submitting'
  const awaitingId = busy ? state.task.id : null

  const receive = useCallback((action: TaskStreamAction) => {
    const attempt = active.current
    if (!attempt || attempt.task.id !== awaitingId || attempt.posting || action.type !== 'connection') return
    if (action.connection === 'reconnecting') return
    window.clearTimeout(attempt.timer)
    if (action.connection === 'offline') {
      active.current = null
      setState({ phase: 'failed', task: attempt.task, message: streamError, reconnect: true })
      return
    }

    attempt.posting = true
    attempt.timer = window.setTimeout(() => {
      if (active.current !== attempt) return
      active.current = null
      attempt.controller.abort()
      setState({ phase: 'failed', task: attempt.task, message: queueError })
    }, QUEUE_TIMEOUT)
    setState({ phase: 'submitting', task: attempt.task })
    void queueTask(attempt.task, attempt.controller.signal).then((error) => {
      if (active.current !== attempt) return
      window.clearTimeout(attempt.timer)
      active.current = null
      setState(error
        ? { phase: 'failed', task: attempt.task, message: error }
        : { phase: 'submitted', task: attempt.task })
    })
  }, [awaitingId])

  useTaskEvents(awaitingId, receive)

  useEffect(() => () => {
    if (!active.current) return
    window.clearTimeout(active.current.timer)
    active.current.controller.abort()
    active.current = null
  }, [])

  function submit(prompt: string) {
    prompt = prompt.trim()
    if (active.current || !prompt || prompt.length > MAX_PROMPT_LENGTH) return
    const retry = state.phase === 'failed' && state.task?.prompt === prompt ? state : null
    if (!retry && !globalThis.crypto?.randomUUID) {
      setState({ phase: 'failed', message: 'Open Foreman on localhost or over HTTPS to start a task.' })
      return
    }

    const task = retry?.task ?? { id: globalThis.crypto.randomUUID(), prompt }
    const attempt = { task, controller: new AbortController(), timer: 0, posting: false }
    attempt.timer = window.setTimeout(() => {
      if (active.current !== attempt) return
      active.current = null
      setState({ phase: 'failed', task, message: streamError, reconnect: true })
    }, STREAM_TIMEOUT)
    active.current = attempt
    setState({ phase: 'connecting', task })
    watch(task.id, retry === null || retry.reconnect === true)
  }

  return {
    state,
    busy,
    submit,
    clearFeedback: () => setState({ phase: 'idle' }),
  }
}
