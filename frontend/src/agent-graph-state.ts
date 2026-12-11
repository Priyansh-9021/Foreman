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

export type GraphEvent = {
  type: string
  worker: string | null
  data: Record<string, unknown>
}

type GraphState = {
  connection: 'idle' | 'connecting' | 'live' | 'reconnecting' | 'offline'
  supervisor: AgentStatus
  workers: WorkerState[]
}

type GraphAction = { type: 'event'; event: GraphEvent } | { type: 'disconnect'; closed: boolean }

export const graphEventTypes = [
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
]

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

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

export function readGraphEvent(message: MessageEvent<string>, taskId: string): GraphEvent | null {
  try {
    const value: unknown = JSON.parse(message.data)
    if (!isRecord(value) || value.task_id !== taskId || value.type !== message.type || !isRecord(value.data)) {
      return null
    }
    return {
      type: message.type,
      worker: typeof value.worker === 'string' && value.worker.length > 0 ? value.worker : null,
      data: value.data,
    }
  } catch {
    return null
  }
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

export function reduceGraph(state: GraphState, action: GraphAction): GraphState {
  if (action.type === 'disconnect' || action.event.type === 'stream.error') {
    return {
      ...state,
      connection: action.type === 'disconnect' && action.closed ? 'offline' : 'reconnecting',
      supervisor: isActive(state.supervisor) ? 'unconfirmed' : state.supervisor,
      workers: clearActiveWorkers(state.workers),
    }
  }

  const { type, worker, data } = action.event
  switch (type) {
    case 'stream.ready':
      return { ...state, connection: 'live' }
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
