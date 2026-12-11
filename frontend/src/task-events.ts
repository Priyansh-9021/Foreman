import { useEffect } from 'react'

const eventTypes = [
  'stream.ready',
  'stream.error',
  'task.status',
  'supervisor.routing',
  'supervisor.planned',
  'worker.started',
  'worker.finished',
  'tool.started',
  'tool.finished',
  'approval.requested',
  'approval.decided',
]

export const connectionLabel = {
  idle: 'No task',
  connecting: 'Connecting',
  live: 'Live',
  reconnecting: 'Reconnecting',
  offline: 'Offline',
}

export type Connection = keyof typeof connectionLabel

export type TaskEvent = {
  type: string
  timestamp: string
  worker: string | null
  data: Record<string, unknown>
}

type ConnectionAction = { type: 'connection'; connection: 'live' | 'reconnecting' | 'offline' }
export type TaskStreamAction = ConnectionAction | { type: 'event'; event: TaskEvent }

type Listener = (action: TaskStreamAction) => void
type TaskStream = { subscribe: (listener: Listener) => () => void }

const streams = new Map<string, TaskStream>()

export function normalizeTaskId(taskId: string | null) {
  return taskId?.trim().toLowerCase() || null
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function readTaskEvent(message: MessageEvent<string>, taskId: string): TaskEvent | null {
  try {
    const value: unknown = JSON.parse(message.data)
    if (!isRecord(value) || value.task_id !== taskId || value.type !== message.type || !isRecord(value.data)) {
      return null
    }
    if (typeof value.timestamp !== 'string' || !Number.isFinite(Date.parse(value.timestamp))) return null
    return {
      type: message.type,
      timestamp: value.timestamp,
      worker: typeof value.worker === 'string' && value.worker.length > 0 ? value.worker : null,
      data: value.data,
    }
  } catch {
    return null
  }
}

function openTaskStream(taskId: string): TaskStream {
  const source = new EventSource(`/tasks/${encodeURIComponent(taskId)}/events`)
  const listeners = new Set<Listener>()
  let latestConnection: ConnectionAction | undefined

  function publish(action: TaskStreamAction) {
    if (action.type === 'connection') latestConnection = action
    for (const listener of listeners) listener(action)
  }

  function receive(message: MessageEvent<string>) {
    const event = readTaskEvent(message, taskId)
    if (!event) return
    if (event.type === 'stream.ready') publish({ type: 'connection', connection: 'live' })
    else if (event.type === 'stream.error') publish({ type: 'connection', connection: 'reconnecting' })
    else publish({ type: 'event', event })
  }

  source.onerror = () => publish({
    type: 'connection',
    connection: source.readyState === EventSource.CLOSED ? 'offline' : 'reconnecting',
  })
  for (const type of eventTypes) source.addEventListener(type, receive)

  return {
    subscribe(listener) {
      listeners.add(listener)
      if (latestConnection) listener(latestConnection)
      return () => {
        listeners.delete(listener)
        if (listeners.size > 0) return
        source.onerror = null
        for (const type of eventTypes) source.removeEventListener(type, receive)
        source.close()
        streams.delete(taskId)
      }
    },
  }
}

export function useTaskEvents(taskId: string | null, listener: Listener) {
  useEffect(() => {
    if (!taskId) return
    let stream = streams.get(taskId)
    if (!stream) {
      stream = openTaskStream(taskId)
      streams.set(taskId, stream)
    }
    return stream.subscribe(listener)
  }, [taskId, listener])
}
