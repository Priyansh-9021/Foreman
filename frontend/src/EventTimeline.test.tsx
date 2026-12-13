import { act, cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { EventTimeline } from './EventTimeline'
import { EVENT_TIME, FIRST_TASK, OTHER_TASK, TestEventSource } from './test-event-source'

describe('EventTimeline', () => {
  beforeEach(() => {
    TestEventSource.connections = []
    vi.stubGlobal('EventSource', TestEventSource)
  })

  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
  })

  it('shows the idle state and accepts a container class without connecting', () => {
    render(<EventTimeline taskId={null} className="workspace-timeline" />)

    const panel = screen.getByRole('region', { name: 'Event timeline' })
    expect(panel.classList.contains('workspace-timeline')).toBe(true)
    expect(screen.getByRole('log').textContent).toBe('Run a task or watch an existing one to see its events.')
    expect(TestEventSource.connections).toHaveLength(0)
  })

  it('streams agent updates, tool calls and results, and worker output in arrival order', () => {
    render(<EventTimeline taskId={FIRST_TASK} />)
    const [source] = TestEventSource.connections
    expect(screen.getByRole('status').textContent).toBe('Connecting')
    expect(source.url).toBe(`/tasks/${FIRST_TASK}/events`)

    source.send('stream.ready')
    expect(screen.getByRole('status').textContent).toBe('Live')
    expect(screen.getByText('Waiting for the first task update.')).toBeTruthy()

    source.send('task.status', { data: { status: 'running' } })
    source.send('supervisor.routing')
    source.send('supervisor.planned', { data: { workers: ['editor', 'reviewer', 'editor'] } })
    source.send('worker.started', { worker: 'editor' })
    source.send('tool.started', { worker: 'editor', data: { tool: 'read_draft', call_id: 'read-1' } })
    source.send('tool.finished', { worker: 'editor', data: { tool: 'read_draft', call_id: 'read-1', status: 'success' } })
    source.send('tool.finished', {
      worker: 'editor',
      timestamp: '2026-12-11T12:29:59Z',
      data: { tool: 'save_draft', call_id: 'save-1', status: 'error' },
    })
    source.send('worker.finished', {
      worker: 'editor',
      data: { status: 'completed', output: 'Draft ready.\n<em>Literal markup.</em>' },
    })
    source.send('task.status', { data: { status: 'completed' } })

    const rows = within(screen.getByRole('log')).getAllByRole('listitem')
    expect(rows.map((row) => row.querySelector('.event-timeline__title')?.textContent)).toEqual([
      'Task running', 'Planning work', 'Plan ready', 'Worker started', 'Tool called',
      'Tool succeeded', 'Tool failed', 'Worker completed', 'Task completed',
    ])
    expect(within(rows[2]).getByText('editor, reviewer')).toBeTruthy()
    expect(within(rows[4]).getByText('read_draft').getAttribute('title')).toBe('Call ID read-1')
    expect(rows[0].querySelector('time')?.dateTime).toBe(EVENT_TIME)

    const details = rows[7].querySelector('details')
    expect(details?.open).toBe(false)
    fireEvent.click(within(rows[7]).getByText('View worker output'))
    expect(details?.open).toBe(true)
    expect(details?.querySelector('p')?.textContent).toBe('Draft ready.\n<em>Literal markup.</em>')
    expect(details?.querySelector('em')).toBeNull()
  })

  it('shows approval status updates and keeps earlier rows while reconnecting', () => {
    render(<EventTimeline taskId={FIRST_TASK} />)
    const [source] = TestEventSource.connections
    source.send('stream.ready')
    source.send('worker.finished', { worker: 'editor', data: { status: 'approval_required' } })
    source.send('approval.requested', { data: { approval_id: 'approval-1' } })
    source.send('stream.error', { data: { message: 'Backend unavailable' } })

    expect(screen.getByRole('status').textContent).toBe('Reconnecting')
    expect(screen.getByText('Worker paused for approval')).toBeTruthy()
    expect(screen.getByText('Approval requested')).toBeTruthy()
    expect(screen.queryByText('Backend unavailable')).toBeNull()

    source.send('stream.ready')
    source.send('approval.decided', { data: { approval_id: 'approval-1', decision: 'approved' } })
    expect(screen.getByRole('status').textContent).toBe('Live')
    expect(screen.getByText('Approved')).toBeTruthy()

    act(() => source.onerror?.())
    expect(screen.getByRole('status').textContent).toBe('Reconnecting')
    source.readyState = TestEventSource.CLOSED
    act(() => source.onerror?.())
    expect(screen.getByRole('status').textContent).toBe('Offline')
    expect(within(screen.getByRole('log')).getAllByRole('listitem')).toHaveLength(3)
  })

  it('ignores heartbeats, invalid payloads and events for a different task', () => {
    render(<EventTimeline taskId={FIRST_TASK} />)
    const [source] = TestEventSource.connections
    source.send('stream.ready')
    source.send('stream.heartbeat')
    source.emit('worker.started', '}')
    source.send('worker.started', { worker: 'other', taskId: OTHER_TASK })
    source.send('worker.started', { worker: 'wrong-event', envelopeType: 'tool.started' })
    source.send('worker.started', { worker: 'wrong-timestamp', timestamp: 'yesterday' })
    source.send('worker.started', { worker: 'invalid-data', data: [] })
    source.send('tool.finished', { worker: 'missing-call-id', data: { tool: 'read_draft', status: 'success' } })

    expect(within(screen.getByRole('log')).queryAllByRole('listitem')).toHaveLength(0)
    expect(screen.getByText('Waiting for the first task update.')).toBeTruthy()
  })

  it('retains at most the latest 100 updates and keeps repeated events distinct', () => {
    render(<EventTimeline taskId={FIRST_TASK} />)
    const [source] = TestEventSource.connections
    act(() => {
      for (let i = 0; i < 100; i++) source.send('worker.started', { worker: `worker-${i}` })
      source.send('worker.started', { worker: 'worker-99' })
    })

    expect(within(screen.getByRole('log')).getAllByRole('listitem')).toHaveLength(100)
    expect(screen.queryByText('worker-0')).toBeNull()
    expect(screen.getAllByText('worker-99')).toHaveLength(2)
  })

  it('follows new events until the reader scrolls away and can jump back to the end', () => {
    render(<EventTimeline taskId={FIRST_TASK} />)
    const [source] = TestEventSource.connections
    const log = screen.getByRole('log')
    let height = 500
    Object.defineProperties(log, {
      scrollHeight: { get: () => height },
      clientHeight: { value: 100 },
    })

    source.send('worker.started', { worker: 'editor' })
    expect(log.scrollTop).toBe(500)

    log.scrollTop = 30
    fireEvent.scroll(log)
    height = 650
    source.send('worker.started', { worker: 'reviewer' })
    expect(log.scrollTop).toBe(30)

    fireEvent.click(screen.getByRole('button', { name: 'Jump to latest' }))
    expect(log.scrollTop).toBe(650)
    expect(screen.queryByRole('button', { name: 'Jump to latest' })).toBeNull()
  })

  it('clears the prior task on switch and releases both subscriptions', () => {
    const { rerender, unmount } = render(<EventTimeline taskId={FIRST_TASK} />)
    const [first] = TestEventSource.connections
    first.send('worker.started', { worker: 'old-worker' })

    rerender(<EventTimeline taskId={OTHER_TASK} />)
    const second = TestEventSource.connections[1]
    expect(first.close).toHaveBeenCalledOnce()
    expect(screen.queryByText('old-worker')).toBeNull()
    first.send('worker.started', { worker: 'late-event' })
    second.send('worker.started', { taskId: OTHER_TASK, worker: 'new-worker' })
    expect(screen.queryByText('late-event')).toBeNull()
    expect(screen.getByText('new-worker')).toBeTruthy()

    unmount()
    expect(second.close).toHaveBeenCalledOnce()
  })
})
