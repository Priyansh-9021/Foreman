import { useCallback, useEffect, useRef, useState } from 'react'
import type { TaskStreamAction } from './task-events'
import { useTaskEvents } from './task-events'

export const MAX_PROMPT_LENGTH = 10_000
const STREAM_TIMEOUT = 10_000
const QUEUE_TIMEOUT = 20_000
const reservationError = 'Could not prepare the task. Retry to start the same task.'
const streamError = 'Could not connect to live task updates. Retry to start the task.'
const queueError = 'Could not confirm the queue request. Retry to submit the same task.'

type Submission = { id: string; prompt: string }
type State =
  | { phase: 'idle' }
  | { phase: 'reserving' | 'connecting' | 'submitting' | 'submitted'; task: Submission }
  | { phase: 'failed'; task?: Submission; message: string; reconnect?: boolean }
type Attempt = { task: Submission; controller: AbortController; timer: number; posting: boolean }

async function postTask(path: string, task: Submission, signal: AbortSignal, fallback: string) {
  try {
    const response = await fetch(path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ task_id: task.id, prompt: task.prompt }),
      signal,
    })
    const body = await response.json()
    if (response.ok && body?.task_id === task.id) return null
    return typeof body?.detail === 'string' ? body.detail : fallback
  } catch {
    return fallback
  }
}

export function useTaskSubmission(watch: (id: string, reconnect: boolean) => void) {
  const [state, setState] = useState<State>({ phase: 'idle' })
  const active = useRef<Attempt | null>(null)
  const watching = state.phase === 'connecting' || state.phase === 'submitting'
  const awaitingId = watching ? state.task.id : null
  const busy = watching || state.phase === 'reserving'

  const fail = useCallback((attempt: Attempt, message: string, reconnect = false) => {
    if (active.current !== attempt) return
    window.clearTimeout(attempt.timer)
    active.current = null
    attempt.controller.abort()
    setState({ phase: 'failed', task: attempt.task, message, reconnect })
  }, [])

  const receive = useCallback((action: TaskStreamAction) => {
    const attempt = active.current
    if (!attempt || attempt.task.id !== awaitingId || attempt.posting || action.type !== 'connection') return
    if (action.connection === 'reconnecting') return
    window.clearTimeout(attempt.timer)
    if (action.connection === 'offline') {
      fail(attempt, streamError, true)
      return
    }

    attempt.posting = true
    attempt.timer = window.setTimeout(() => fail(attempt, queueError), QUEUE_TIMEOUT)
    setState({ phase: 'submitting', task: attempt.task })
    void postTask('/tasks', attempt.task, attempt.controller.signal, queueError).then((error) => {
      if (active.current !== attempt) return
      if (error) {
        fail(attempt, error)
        return
      }
      window.clearTimeout(attempt.timer)
      active.current = null
      setState({ phase: 'submitted', task: attempt.task })
    })
  }, [awaitingId, fail])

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
    active.current = attempt
    setState({ phase: 'reserving', task })
    const reconnect = retry === null || retry.reconnect === true
    attempt.timer = window.setTimeout(() => fail(attempt, reservationError, reconnect), QUEUE_TIMEOUT)
    void postTask('/tasks/reservations', task, attempt.controller.signal, reservationError).then((error) => {
      if (active.current !== attempt) return
      if (error) {
        fail(attempt, error, reconnect)
        return
      }
      window.clearTimeout(attempt.timer)
      attempt.timer = window.setTimeout(() => fail(attempt, streamError, true), STREAM_TIMEOUT)
      setState({ phase: 'connecting', task })
      watch(task.id, reconnect)
    })
  }

  return {
    state,
    busy,
    submit,
    clearFeedback: () => setState({ phase: 'idle' }),
  }
}
