import type { Connection, TaskEvent, TaskStreamAction } from './task-events'

export const TIMELINE_LIMIT = 100

type EntryContent = {
  actor: string
  title: string
  kind: 'task' | 'agent' | 'tool' | 'result' | 'approval'
  tone?: 'success' | 'warning' | 'error'
  detail?: string
  tool?: { name: string; callId: string }
  output?: string
}

export type TimelineEntry = EntryContent & { id: number; timestamp: string }
type TimelineState = { connection: Connection; entries: TimelineEntry[]; received: number }

const taskUpdates = new Map<unknown, Pick<EntryContent, 'title' | 'tone'>>([
  ['running', { title: 'Task running' }],
  ['awaiting_approval', { title: 'Task waiting for approval', tone: 'warning' }],
  ['approval_required', { title: 'Task waiting for approval', tone: 'warning' }],
  ['escalation_required', { title: 'Task needs human input', tone: 'warning' }],
  ['completed', { title: 'Task completed', tone: 'success' }],
  ['failed', { title: 'Task failed', tone: 'error' }],
])

const workerResults = new Map<unknown, Pick<EntryContent, 'title' | 'tone'>>([
  ['completed', { title: 'Worker completed', tone: 'success' }],
  ['approval_required', { title: 'Worker paused for approval', tone: 'warning' }],
  ['blocked', { title: 'Worker blocked', tone: 'error' }],
  ['failed', { title: 'Worker failed', tone: 'error' }],
])

function describeEvent({ type, worker, data }: TaskEvent): EntryContent | null {
  switch (type) {
    case 'task.status': {
      const status = taskUpdates.get(data.status)
      return status ? { actor: 'Task', kind: 'task', ...status } : null
    }
    case 'supervisor.routing':
      return { actor: 'Supervisor', kind: 'agent', title: 'Planning work' }
    case 'supervisor.planned': {
      const { workers } = data
      if (!Array.isArray(workers) || !workers.every((name) => typeof name === 'string' && name)) return null
      return { actor: 'Supervisor', kind: 'agent', title: 'Plan ready', detail: [...new Set(workers)].join(', ') }
    }
    case 'worker.started':
      return worker ? { actor: worker, kind: 'agent', title: 'Worker started' } : null
    case 'worker.finished': {
      const result = workerResults.get(data.status)
      if (!worker || !result) return null
      const output = typeof data.output === 'string' && data.output.trim() ? data.output : undefined
      return { actor: worker, kind: 'result', ...result, output }
    }
    case 'tool.started':
    case 'tool.finished': {
      const { tool: name, call_id: callId, status } = data
      if (!worker || typeof name !== 'string' || !name || typeof callId !== 'string' || !callId) return null
      const tool = { name, callId }
      if (type === 'tool.started') return { actor: worker, kind: 'tool', title: 'Tool called', tool }
      if (status === 'success') return { actor: worker, kind: 'result', title: 'Tool succeeded', tone: 'success', tool }
      if (status === 'error') return { actor: worker, kind: 'result', title: 'Tool failed', tone: 'error', tool }
      return null
    }
    case 'approval.requested':
      return { actor: 'Approval', kind: 'approval', title: 'Approval requested', tone: 'warning' }
    case 'approval.decided':
      if (data.decision === 'approved') return { actor: 'Approval', kind: 'approval', title: 'Approved', tone: 'success' }
      if (data.decision === 'rejected') return { actor: 'Approval', kind: 'approval', title: 'Rejected', tone: 'error' }
      return null
    default:
      return null
  }
}

export function initialTimeline(taskId: string | null): TimelineState {
  return { connection: taskId ? 'connecting' : 'idle', entries: [], received: 0 }
}

export function reduceTimeline(state: TimelineState, action: TaskStreamAction): TimelineState {
  if (action.type === 'connection') return { ...state, connection: action.connection }
  const content = describeEvent(action.event)
  if (!content) return state
  const entry: TimelineEntry = { ...content, id: state.received + 1, timestamp: action.event.timestamp }
  return {
    ...state,
    entries: [...state.entries.slice(1 - TIMELINE_LIMIT), entry],
    received: entry.id,
  }
}
