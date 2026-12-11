import type { Connection, TaskStreamAction } from './task-events'

export type AgentStatus =
  | 'idle'
  | 'queued'
  | 'running'
  | 'routing'
  | 'delegating'
  | 'awaiting_approval'
  | 'completed'
  | 'blocked'
  | 'failed'
  | 'unconfirmed'

type ToolActivity = { id: string; name: string }
type WorkerState = { name: string; status: AgentStatus; tool?: ToolActivity }

type GraphState = {
  connection: Connection
  supervisor: AgentStatus
  workers: WorkerState[]
}

const taskStatuses = new Map<unknown, AgentStatus>([
  ['running', 'running'],
  ['approval_required', 'awaiting_approval'],
  ['escalation_required', 'awaiting_approval'],
  ['awaiting_approval', 'awaiting_approval'],
  ['completed', 'completed'],
  ['failed', 'failed'],
])

const workerStatuses = new Map<unknown, AgentStatus>([
  ['completed', 'completed'],
  ['approval_required', 'awaiting_approval'],
  ['blocked', 'blocked'],
  ['failed', 'failed'],
])

export function initialGraphState(taskId: string | null): GraphState {
  return { connection: taskId ? 'connecting' : 'idle', supervisor: 'idle', workers: [] }
}

export function isActive(status: AgentStatus): boolean {
  return status === 'running' || status === 'routing' || status === 'delegating'
}

function clearActiveWorkers(workers: WorkerState[]): WorkerState[] {
  return workers.map((worker) =>
    isActive(worker.status) ? { name: worker.name, status: 'unconfirmed' } : worker,
  )
}

function updateWorker(
  state: GraphState,
  name: string | null,
  update: (worker: WorkerState) => WorkerState,
): GraphState {
  if (!name) return state
  const existing = state.workers.find((worker) => worker.name === name)
  const worker: WorkerState = existing ?? { name, status: 'queued' }
  const next = update(worker)
  if (next === worker) return state
  const workers = existing
    ? state.workers.map((item) => (item.name === name ? next : item))
    : [...state.workers, next]
  return { ...state, workers }
}

function startWorker(state: GraphState, worker: string | null, tool?: ToolActivity): GraphState {
  if (!worker) return state
  const next = updateWorker(state, worker, ({ name }) => ({ name, status: 'running', tool }))
  return isActive(state.supervisor) ? next : { ...next, supervisor: 'delegating' }
}

export function reduceGraph(state: GraphState, action: TaskStreamAction): GraphState {
  if (action.type === 'connection') {
    if (action.connection === 'live') return { ...state, connection: 'live' }
    return {
      ...state,
      connection: action.connection,
      supervisor: isActive(state.supervisor) ? 'unconfirmed' : state.supervisor,
      workers: clearActiveWorkers(state.workers),
    }
  }

  const { type, worker, data } = action.event
  switch (type) {
    case 'supervisor.routing':
      return { ...state, supervisor: 'routing' }
    case 'supervisor.planned': {
      const names = data.workers
      if (!Array.isArray(names) || names.some((name) => typeof name !== 'string' || !name)) return state
      const workers = [...new Set<string>(names)].map(
        (name): WorkerState => state.workers.find((item) => item.name === name) ?? { name, status: 'queued' },
      )
      return { ...state, supervisor: 'delegating', workers }
    }
    case 'task.status':
    case 'approval.requested': {
      const status = type === 'approval.requested' ? 'awaiting_approval' : taskStatuses.get(data.status)
      if (!status) return state
      return {
        ...state,
        supervisor: status,
        workers: isActive(status) ? state.workers : clearActiveWorkers(state.workers),
      }
    }
    case 'worker.started':
      return startWorker(state, worker)
    case 'worker.finished': {
      const status = workerStatuses.get(data.status)
      return status ? updateWorker(state, worker, ({ name }) => ({ name, status })) : state
    }
    case 'tool.started': {
      const { tool, call_id: id } = data
      if (typeof tool !== 'string' || typeof id !== 'string') return state
      return startWorker(state, worker, { id, name: tool })
    }
    case 'tool.finished': {
      const { call_id: id } = data
      if (typeof id !== 'string') return state
      return updateWorker(state, worker, (item) =>
        item.tool?.id === id ? { name: item.name, status: item.status } : item,
      )
    }
    default:
      return state
  }
}
