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
import { Network, Waypoints, Workflow } from 'lucide-react'
import { motion, useReducedMotion } from 'motion/react'
import { useEffect, useMemo, useReducer, useRef, useState } from 'react'
import { initialGraphState, isActive, reduceGraph } from './agent-graph-state'
import type { AgentStatus } from './agent-graph-state'
import { connectionLabel, normalizeTaskId, useTaskEvents } from './task-events'
import type { Theme } from './theme-preference'
import '@xyflow/react/dist/style.css'
import './agent-graph.css'

export type AgentGraphProps = {
  taskId: string | null
  className?: string
  theme?: Theme
}

type AgentData = { name: string; status: AgentStatus; horizontal: boolean; supervisor?: boolean; tool?: string; placeholder?: boolean }
type FlowAgent = Node<AgentData, 'agent'>

const CARD_WIDTH = 208
const CARD_HEIGHT = 76
const ROW_GAP = 18
const STEP = CARD_HEIGHT + ROW_GAP
const COLUMN_GAP = 116
const VERTICAL_GAP = 48
const FIT_OPTIONS = { maxZoom: 1, padding: '16%' } as const
const SUPERVISOR_HANDLES: NodeHandle[] = [
  { id: 'horizontal', type: 'source', position: Position.Right, x: CARD_WIDTH, y: CARD_HEIGHT / 2 },
  { id: 'compact', type: 'source', position: Position.Left, x: 0, y: CARD_HEIGHT / 2 },
]
const WORKER_HANDLES: NodeHandle[] = [
  { id: 'horizontal', type: 'target', position: Position.Left, x: 0, y: CARD_HEIGHT / 2 },
  { id: 'compact', type: 'target', position: Position.Left, x: 0, y: CARD_HEIGHT / 2 },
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

function AgentNode({ data }: NodeProps<FlowAgent>) {
  const reducedMotion = useReducedMotion()
  const handles = data.supervisor ? SUPERVISOR_HANDLES : WORKER_HANDLES
  const handle = handles[data.horizontal ? 0 : 1]
  const port = <Handle id={handle.id} position={handle.position} type={handle.type} isConnectable={false} />

  if (data.placeholder) {
    return (
      <div className="agent-node agent-node--placeholder">
        {port}
        <Network size={18} aria-hidden="true" />
        <span>{data.name}</span>
      </div>
    )
  }

  const Icon = data.supervisor ? Waypoints : Network
  return (
    <motion.div
      className="agent-node"
      data-supervisor={Boolean(data.supervisor)}
      data-status={data.status}
      data-active={isActive(data.status)}
      role="group"
      aria-label={`${data.name}, ${statusLabel[data.status]}`}
      initial={reducedMotion ? false : { opacity: 0, y: 7, scale: 0.97 }}
      animate={{ opacity: 1, y: 0, scale: 1 }}
      transition={{ duration: reducedMotion ? 0 : 0.3, ease: [0.2, 0.75, 0.2, 1] }}
    >
      {port}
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

function FitGraph({ viewport, workerCount }: { viewport: Viewport | null; workerCount: number }) {
  const { setViewport, viewportInitialized } = useReactFlow()
  const reducedMotion = useReducedMotion()
  const applied = useRef<{ viewport: Viewport; workerCount: number } | null>(null)

  useEffect(() => {
    if (!viewportInitialized || !viewport || applied.current?.viewport === viewport) return
    const rosterChanged = applied.current !== null && applied.current.workerCount !== workerCount
    applied.current = { viewport, workerCount }
    void setViewport(viewport, { duration: rosterChanged && !reducedMotion ? 270 : 0 })
  }, [viewportInitialized, setViewport, viewport, workerCount, reducedMotion])

  return null
}

export function AgentGraph({ taskId, className, theme }: AgentGraphProps) {
  const id = normalizeTaskId(taskId)
  return <TaskGraph key={id} taskId={id} className={className} theme={theme} />
}

function TaskGraph({ taskId, className, theme = 'light' }: AgentGraphProps) {
  const [state, dispatch] = useReducer(reduceGraph, taskId, initialGraphState)
  const [size, setSize] = useState({ width: 0, height: 0 })
  const viewport = useRef<HTMLDivElement>(null)

  useTaskEvents(taskId, dispatch)
  useEffect(() => {
    if (!viewport.current || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(([entry]) => {
      const { width, height } = entry.contentRect
      setSize((previous) => previous.width === width && previous.height === height ? previous : { width, height })
    })
    observer.observe(viewport.current)
    return () => observer.disconnect()
  }, [])

  const horizontal = size.width === 0 || size.width >= 518
  const workerCount = state.workers.length
  const specialistHeight = CARD_HEIGHT + (Math.max(1, workerCount) - 1) * STEP
  const supervisorY = horizontal ? (specialistHeight - CARD_HEIGHT) / 2 : 0
  const specialistX = horizontal ? CARD_WIDTH + COLUMN_GAP : 0
  const specialistY = horizontal ? 0 : CARD_HEIGHT + VERTICAL_GAP
  const graphWidth = CARD_WIDTH + specialistX
  const graphHeight = specialistHeight + specialistY

  const defaultViewport = useMemo(() => {
    if (!size.width || !size.height) return null
    const zoom = Math.max(0.25, Math.min(1, (size.width - 48) / graphWidth, (size.height - 62) / graphHeight))
    return { x: (size.width - graphWidth * zoom) / 2, y: (size.height - graphHeight * zoom) / 2, zoom }
  }, [size, graphWidth, graphHeight])

  const { nodes, edges } = useMemo(() => {
    const handle = horizontal ? 'horizontal' : 'compact'
    const nodes: FlowAgent[] = [{
      id: 'supervisor',
      type: 'agent',
      width: CARD_WIDTH,
      height: CARD_HEIGHT,
      handles: SUPERVISOR_HANDLES,
      position: { x: 0, y: supervisorY },
      data: { name: 'Supervisor', status: state.supervisor, supervisor: true, horizontal },
    }]
    const edges: Edge[] = []
    const placeholder = state.workers.length === 0
    const specialists = placeholder
      ? [{ name: 'No specialists assigned', status: 'idle' as const, tool: undefined }]
      : state.workers
    for (const [index, worker] of specialists.entries()) {
      const id = placeholder ? 'awaiting-assignment' : `worker:${worker.name}`
      const status = worker.status
      nodes.push({
        id,
        type: 'agent',
        width: CARD_WIDTH,
        height: CARD_HEIGHT,
        handles: WORKER_HANDLES,
        position: { x: specialistX, y: specialistY + index * STEP },
        focusable: !placeholder,
        data: { name: worker.name, status, horizontal, tool: worker.tool?.name, placeholder },
      })
      edges.push({
        id,
        source: 'supervisor',
        target: id,
        sourceHandle: handle,
        targetHandle: handle,
        type: 'smoothstep',
        focusable: !placeholder,
        animated: isActive(status),
        className: `agent-edge agent-edge--${placeholder ? 'placeholder' : status}`,
      })
    }
    return { nodes, edges }
  }, [horizontal, supervisorY, specialistX, specialistY, state.supervisor, state.workers])

  return (
    <section className={['agent-graph', className].filter(Boolean).join(' ')} aria-label="Agent graph">
      <header className="agent-graph__header">
        <h2><span><Workflow size={18} aria-hidden="true" /></span> Agent graph</h2>
        <span className="graph-connection" data-connection={state.connection} role="status">
          <span aria-hidden="true" />{connectionLabel[state.connection]}
        </span>
      </header>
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
          zoomOnScroll={false}
          forceColorMode={theme}
        >
          <Background variant={BackgroundVariant.Dots} color="var(--canvas-grid)" gap={21} size={1.1} />
          <Controls position="bottom-right" orientation="horizontal" showInteractive={false} fitViewOptions={FIT_OPTIONS} />
          <FitGraph viewport={defaultViewport} workerCount={workerCount} />
        </ReactFlow>
        {workerCount > 0 && (
          <p className="agent-graph__count">{workerCount} {workerCount === 1 ? 'specialist' : 'specialists'}</p>
        )}
      </div>
    </section>
  )
}
