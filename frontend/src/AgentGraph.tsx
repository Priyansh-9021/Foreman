import {
  Background,
  BackgroundVariant,
  Controls,
  Handle,
  Position,
  ReactFlow,
  useReactFlow,
} from '@xyflow/react'
import type { Edge, Node, NodeHandle, NodeProps, NodeTypes, Viewport } from '@xyflow/react'
import { Network, Workflow } from 'lucide-react'
import { motion, useReducedMotion } from 'motion/react'
import { useEffect, useMemo, useReducer, useRef, useState } from 'react'
import {
  graphEventTypes,
  initialGraphState,
  isActive,
  readGraphEvent,
  reduceGraph,
} from './agent-graph-state'
import type { AgentStatus } from './agent-graph-state'
import '@xyflow/react/dist/style.css'
import './agent-graph.css'

export type AgentGraphProps = {
  taskId: string | null
  className?: string
}

type AgentData = { name: string; status: AgentStatus; compact: boolean; supervisor?: boolean; tool?: string }
type FlowAgent = Node<AgentData, 'agent'>

const CARD_WIDTH = 228
const CARD_HEIGHT = 82
const COLUMN_GAP = 38
const FIT_OPTIONS = { maxZoom: 1, padding: '16%' } as const
const SUPERVISOR_HANDLES: NodeHandle[] = [
  { id: 'vertical', type: 'source', position: Position.Bottom, x: CARD_WIDTH / 2, y: CARD_HEIGHT },
  { id: 'side', type: 'source', position: Position.Left, x: 0, y: CARD_HEIGHT / 2 },
]
const WORKER_HANDLES: NodeHandle[] = [
  { id: 'vertical', type: 'target', position: Position.Top, x: CARD_WIDTH / 2, y: 0 },
  { id: 'side', type: 'target', position: Position.Left, x: 0, y: CARD_HEIGHT / 2 },
]
const statusLabel: Record<AgentStatus, string> = {
  idle: 'Idle',
  queued: 'Queued',
  running: 'Working',
  routing: 'Routing',
  delegating: 'Delegating',
  awaiting_approval: 'Needs approval',
  completed: 'Completed',
  blocked: 'Blocked',
  failed: 'Failed',
  unconfirmed: 'Awaiting update',
}

const connectionLabel = {
  idle: 'No task',
  connecting: 'Connecting',
  live: 'Live',
  reconnecting: 'Reconnecting',
  offline: 'Offline',
}

function AgentNode({ data }: NodeProps<FlowAgent>) {
  const reducedMotion = useReducedMotion()
  const Icon = data.supervisor ? Workflow : Network
  return (
    <motion.div
      className="agent-node"
      data-compact={data.compact}
      data-status={data.status}
      data-active={isActive(data.status)}
      role="group"
      aria-label={`${data.name}, ${statusLabel[data.status]}`}
      initial={reducedMotion ? false : { opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: reducedMotion ? 0 : 0.22 }}
    >
      {(data.supervisor ? SUPERVISOR_HANDLES : WORKER_HANDLES).map(({ id, position, type }) => (
        <Handle key={id} id={id} position={position} type={type} isConnectable={false} />
      ))}
      <span className="agent-node__icon"><Icon size={21} aria-hidden="true" /></span>
      <div className="agent-node__body">
        <div className="agent-node__name" title={data.name}>{data.name}</div>
        <div className="agent-node__meta">
          <span className="agent-node__status"><span aria-hidden="true" />{statusLabel[data.status]}</span>
          {data.tool && <span className="agent-node__tool" title={data.tool}>{data.tool}</span>}
        </div>
      </div>
    </motion.div>
  )
}

const nodeTypes = { agent: AgentNode } satisfies NodeTypes

function FitGraph({ viewport }: { viewport: Viewport | null }) {
  const { setViewport, viewportInitialized } = useReactFlow()
  const reducedMotion = useReducedMotion()
  const applied = useRef<Viewport | null>(null)

  useEffect(() => {
    if (!viewportInitialized || !viewport || applied.current === viewport) return
    const duration = applied.current && !reducedMotion ? 220 : 0
    applied.current = viewport
    void setViewport(viewport, { duration })
  }, [viewportInitialized, setViewport, viewport, reducedMotion])

  return null
}

export function AgentGraph({ taskId, className }: AgentGraphProps) {
  const id = taskId?.trim().toLowerCase() || null
  return <TaskGraph key={id} taskId={id} className={className} />
}

function TaskGraph({ taskId, className }: AgentGraphProps) {
  const [state, dispatch] = useReducer(reduceGraph, taskId, initialGraphState)
  const [size, setSize] = useState({ width: 0, height: 0 })
  const viewport = useRef<HTMLDivElement>(null)

  useEffect(() => {
    if (!taskId) return
    const source = new EventSource(`/tasks/${encodeURIComponent(taskId)}/events`)
    const receive = (message: MessageEvent<string>) => {
      const event = readGraphEvent(message, taskId)
      if (event) dispatch({ type: 'event', event })
    }
    source.onerror = () => dispatch({ type: 'disconnect', closed: source.readyState === EventSource.CLOSED })
    for (const type of graphEventTypes) source.addEventListener(type, receive)

    return () => {
      source.onerror = null
      for (const type of graphEventTypes) source.removeEventListener(type, receive)
      source.close()
    }
  }, [taskId])

  useEffect(() => {
    if (!viewport.current || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(([entry]) => {
      const { width, height } = entry.contentRect
      setSize((previous) => previous.width === width && previous.height === height ? previous : { width, height })
    })
    observer.observe(viewport.current)
    return () => observer.disconnect()
  }, [])

  const columns = size.width === 0 || size.width >= 820 ? 3 : size.width >= 480 ? 2 : 1
  const compact = columns === 1
  const firstRow = compact ? 120 : 152
  const rowStep = compact ? 104 : 112
  const workerCount = state.workers.length
  const defaultViewport = useMemo(() => {
    if (!size.width || !size.height) return null
    const rows = Math.ceil(workerCount / columns)
    const graphWidth = CARD_WIDTH + Math.max(0, Math.min(columns, workerCount) - 1) * (CARD_WIDTH + COLUMN_GAP)
    const graphHeight = CARD_HEIGHT + (rows ? firstRow + (rows - 1) * rowStep : 0)
    const padding = 32
    const zoom = Math.max(0.25, Math.min(1, (size.width - padding * 2) / graphWidth, (size.height - padding * 2) / graphHeight))
    return { x: size.width / 2, y: (size.height - graphHeight * zoom) / 2, zoom }
  }, [size, workerCount, columns, firstRow, rowStep])

  const { nodes, edges } = useMemo(() => {
    const handle = compact ? 'side' : 'vertical'
    const nodes: FlowAgent[] = [{
      id: 'supervisor',
      type: 'agent',
      width: CARD_WIDTH,
      height: CARD_HEIGHT,
      handles: SUPERVISOR_HANDLES,
      position: { x: -CARD_WIDTH / 2, y: 0 },
      data: { name: 'Supervisor', status: state.supervisor, supervisor: true, compact },
    }]
    const edges: Edge[] = []
    for (const [index, worker] of state.workers.entries()) {
      const row = Math.floor(index / columns)
      const column = index % columns
      const rowCount = Math.min(columns, state.workers.length - row * columns)
      const id = `worker:${worker.name}`
      const status = worker.status
      nodes.push({
        id,
        type: 'agent',
        width: CARD_WIDTH,
        height: CARD_HEIGHT,
        handles: WORKER_HANDLES,
        position: {
          x: (column - (rowCount - 1) / 2) * (CARD_WIDTH + COLUMN_GAP) - CARD_WIDTH / 2,
          y: firstRow + row * rowStep,
        },
        data: { name: worker.name, status, compact, tool: worker.tool?.name },
      })
      edges.push({
        id,
        source: 'supervisor',
        target: id,
        sourceHandle: handle,
        targetHandle: handle,
        type: compact ? 'smoothstep' : 'default',
        animated: isActive(status),
        className: `agent-edge agent-edge--${status}`,
      })
    }
    return { nodes, edges }
  }, [columns, compact, firstRow, rowStep, state.supervisor, state.workers])

  return (
    <section className={['agent-graph', className].filter(Boolean).join(' ')} aria-label="Agent graph">
      <div className="agent-graph__header">
        <h2>Task activity</h2>
        <span className="graph-connection" data-connection={state.connection} role="status">
          <span aria-hidden="true" />{connectionLabel[state.connection]}
        </span>
      </div>
      <div className="agent-graph__viewport" ref={viewport}>
        <ReactFlow
          nodes={nodes}
          edges={edges}
          nodeTypes={nodeTypes}
          nodesDraggable={false}
          nodesConnectable={false}
          elementsSelectable={false}
          minZoom={0.25}
          maxZoom={1.8}
          zoomOnDoubleClick={false}
          forceColorMode="light"
        >
          <Background variant={BackgroundVariant.Dots} color="var(--graph-grid)" gap={22} size={1} />
          <Controls position="bottom-right" showInteractive={false} fitViewOptions={FIT_OPTIONS} />
          <FitGraph viewport={defaultViewport} />
        </ReactFlow>
        {state.workers.length === 0 && (
          <p className="agent-graph__empty">
            {taskId ? 'Specialists appear when the supervisor assigns work.' : 'Enter a task ID to watch its agents.'}
          </p>
        )}
      </div>
    </section>
  )
}
