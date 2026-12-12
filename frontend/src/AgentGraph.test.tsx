import { act, cleanup, render, screen, waitFor } from '@testing-library/react'
import type { ComponentType, ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AgentGraph } from './AgentGraph'
import { EventTimeline } from './EventTimeline'
import { FIRST_TASK, OTHER_TASK, TestEventSource } from './test-event-source'

const { setViewport } = vi.hoisted(() => ({ setViewport: vi.fn() }))

vi.mock('@xyflow/react', () => ({
  Background: () => null,
  BackgroundVariant: { Dots: 'dots' },
  Controls: () => null,
  Handle: () => null,
  Position: { Top: 'top', Bottom: 'bottom', Left: 'left' },
  useReactFlow: () => ({ setViewport: () => setViewport(), viewportInitialized: true }),
  ReactFlow: ({ nodes, edges, nodeTypes, children, forceColorMode }: {
    nodes: Array<{ id: string; type: string; data: unknown }>
    edges: Array<{ id: string; animated: boolean }>
    nodeTypes: Record<string, ComponentType<{ data: unknown }>>
    children: ReactNode
    forceColorMode: string
  }) => (
    <div data-testid="flow" data-color-mode={forceColorMode}>
      {nodes.map(({ id, type, data }) => {
        const Node = nodeTypes[type]
        return <Node key={id} data={data} />
      })}
      {edges.map(({ id, animated }) => <span key={id} data-testid={id} data-animated={animated} />)}
      {children}
    </div>
  ),
}))

function agent(name: string, status: string) {
  return screen.getByRole('group', { name: `${name}, ${status}` })
}

describe('AgentGraph', () => {
  beforeEach(() => {
    TestEventSource.connections = []
    setViewport.mockClear()
    vi.stubGlobal('EventSource', TestEventSource)
    vi.stubGlobal('ResizeObserver', class {
      constructor(private readonly callback: (entries: Array<{ contentRect: { width: number; height: number } }>) => void) {}

      observe() {
        this.callback([{ contentRect: { width: 1100, height: 500 } }])
      }

      disconnect() {}
    })
  })

  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
  })

  it('shows the idle supervisor without opening a stream when no task is selected', () => {
    render(<AgentGraph taskId={null} className="workspace-graph" />)

    expect(agent('Supervisor', 'Idle')).toBeTruthy()
    expect(screen.getByRole('status').textContent).toBe('No task')
    expect(screen.getByRole('region', { name: 'Agent graph' }).classList.contains('workspace-graph')).toBe(true)
    expect(TestEventSource.connections).toHaveLength(0)
  })

  it('creates one node per planned specialist and lights up the working node and edge', () => {
    render(<AgentGraph taskId={FIRST_TASK} />)
    const [source] = TestEventSource.connections

    expect(source.url).toBe(`/tasks/${FIRST_TASK}/events`)
    expect(screen.getByRole('status').textContent).toBe('Connecting')
    source.send('stream.ready')
    source.send('supervisor.routing')
    expect(agent('Supervisor', 'Routing').getAttribute('data-active')).toBe('true')
    source.send('supervisor.planned', { data: { workers: ['editor', 'reviewer', 'editor'] } })
    source.send('worker.started', { worker: 'editor' })
    source.send('tool.started', { worker: 'editor', data: { tool: 'read_draft', call_id: 'read-2' } })

    expect(screen.getByRole('status').textContent).toBe('Live')
    expect(agent('reviewer', 'Queued').getAttribute('data-active')).toBe('false')
    expect(agent('editor', 'Working').getAttribute('data-active')).toBe('true')
    expect(screen.getByTestId('worker:editor').getAttribute('data-animated')).toBe('true')
    expect(screen.getByText('read_draft')).toBeTruthy()

    source.send('tool.finished', { worker: 'editor', data: { call_id: 'read-1' } })
    expect(screen.getByText('read_draft')).toBeTruthy()
    source.send('tool.finished', { worker: 'editor', data: { call_id: 'read-2' } })
    expect(screen.queryByText('read_draft')).toBeNull()
  })

  it('pauses a worker for approval and lights the same node when it resumes', () => {
    render(<AgentGraph taskId={FIRST_TASK} />)
    const [source] = TestEventSource.connections
    source.send('stream.ready')
    source.send('worker.started', { worker: 'editor' })
    expect(agent('Supervisor', 'Delegating')).toBeTruthy()
    source.send('worker.finished', { worker: 'editor', data: { status: 'approval_required' } })
    source.send('approval.requested', { data: { approval_id: 'approval-1' } })

    expect(agent('Supervisor', 'Needs approval')).toBeTruthy()
    expect(agent('editor', 'Needs approval').getAttribute('data-active')).toBe('false')
    expect(screen.getByTestId('worker:editor').getAttribute('data-animated')).toBe('false')

    source.send('task.status', { data: { status: 'running' } })
    source.send('worker.started', { worker: 'editor' })
    expect(agent('editor', 'Working').getAttribute('data-active')).toBe('true')
    source.send('worker.finished', { worker: 'editor', data: { status: 'completed' } })
    source.send('task.status', { data: { status: 'completed' } })

    expect(agent('editor', 'Completed')).toBeTruthy()
    expect(agent('Supervisor', 'Completed')).toBeTruthy()
  })

  it('clears stale activity on disconnect and waits for new events after reconnecting', () => {
    render(<AgentGraph taskId={FIRST_TASK} />)
    const [source] = TestEventSource.connections
    source.send('stream.ready')
    source.send('tool.started', { worker: 'editor', data: { tool: 'read_draft', call_id: 'read-1' } })

    act(() => source.onerror?.())
    expect(screen.getByRole('status').textContent).toBe('Reconnecting')
    expect(agent('editor', 'Awaiting update').getAttribute('data-active')).toBe('false')
    expect(screen.queryByText('read_draft')).toBeNull()

    source.send('stream.ready')
    expect(screen.getByRole('status').textContent).toBe('Live')
    expect(agent('editor', 'Awaiting update')).toBeTruthy()
    source.send('worker.finished', { worker: 'editor', data: { status: 'failed' } })
    expect(agent('editor', 'Failed')).toBeTruthy()
  })

  it('fits the graph when the roster changes and preserves the viewport on status updates', async () => {
    render(<AgentGraph taskId={FIRST_TASK} />)
    const [source] = TestEventSource.connections
    await waitFor(() => expect(setViewport).toHaveBeenCalledTimes(1))

    source.send('supervisor.planned', { data: { workers: ['editor', 'reviewer'] } })
    await waitFor(() => expect(setViewport).toHaveBeenCalledTimes(2))
    source.send('worker.started', { worker: 'editor' })
    source.send('worker.finished', { worker: 'editor', data: { status: 'completed' } })
    expect(setViewport).toHaveBeenCalledTimes(2)
  })

  it('reports a closed transport and ignores malformed or foreign events', () => {
    render(<AgentGraph taskId={FIRST_TASK} />)
    const [source] = TestEventSource.connections
    source.send('worker.started', { taskId: OTHER_TASK, worker: 'other' })
    source.send('worker.started', { worker: 'malformed', data: [] })
    source.send('tool.finished', { worker: 'missing_call_id' })
    expect(screen.getAllByRole('group')).toHaveLength(1)

    source.readyState = TestEventSource.CLOSED
    act(() => source.onerror?.())
    expect(screen.getByRole('status').textContent).toBe('Offline')
  })

  it('closes the old source and starts a clean graph when the task changes', () => {
    const { rerender, unmount } = render(<AgentGraph taskId={FIRST_TASK} />)
    const [first] = TestEventSource.connections
    first.send('worker.started', { worker: 'editor' })

    rerender(<AgentGraph taskId={OTHER_TASK} />)
    const second = TestEventSource.connections[1]
    expect(first.close).toHaveBeenCalledOnce()
    expect(second.url).toBe(`/tasks/${OTHER_TASK}/events`)
    expect(screen.queryByText('editor')).toBeNull()
    first.send('worker.started', { worker: 'old agent' })
    second.send('worker.started', { taskId: OTHER_TASK, worker: 'reviewer' })
    expect(screen.queryByText('old agent')).toBeNull()
    expect(agent('reviewer', 'Working')).toBeTruthy()

    unmount()
    expect(second.close).toHaveBeenCalledOnce()
  })

  it('shares the stream with a timeline and closes it when the last panel leaves', () => {
    function Panels({ showGraph }: { showGraph: boolean }) {
      return (
        <>
          {showGraph && <AgentGraph taskId={FIRST_TASK} />}
          <EventTimeline taskId={FIRST_TASK} />
        </>
      )
    }

    const { rerender, unmount } = render(<Panels showGraph />)
    const [source] = TestEventSource.connections
    expect(TestEventSource.connections).toHaveLength(1)

    source.send('stream.ready')
    source.send('worker.started', { worker: 'editor' })
    expect(agent('editor', 'Working')).toBeTruthy()
    expect(screen.getByText('Worker started')).toBeTruthy()

    rerender(<Panels showGraph={false} />)
    expect(source.close).not.toHaveBeenCalled()
    source.send('worker.finished', { worker: 'editor', data: { status: 'completed' } })
    expect(screen.getByText('Worker completed')).toBeTruthy()

    unmount()
    expect(source.close).toHaveBeenCalledOnce()
  })

  it('switches React Flow to dark mode without reconnecting or clearing the active worker', () => {
    const { rerender } = render(<AgentGraph taskId={FIRST_TASK} />)
    const [source] = TestEventSource.connections
    source.send('worker.started', { worker: 'editor' })
    expect(screen.getByTestId('flow').getAttribute('data-color-mode')).toBe('light')

    rerender(<AgentGraph taskId={FIRST_TASK} theme="dark" />)
    expect(screen.getByTestId('flow').getAttribute('data-color-mode')).toBe('dark')
    expect(agent('editor', 'Working')).toBeTruthy()
    expect(source.close).not.toHaveBeenCalled()
    expect(TestEventSource.connections).toHaveLength(1)
  })
})
