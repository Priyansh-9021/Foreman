import { act, cleanup, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useTaskSubmission } from './task-submission'
import { FIRST_TASK, OTHER_TASK, TestEventSource } from './test-event-source'

const accepted = () => Response.json({ task_id: FIRST_TASK }, { status: 202 })

describe('useTaskSubmission', () => {
  const send = vi.fn<typeof fetch>()
  const queue = vi.fn<typeof fetch>()
  const watch = vi.fn()

  beforeEach(() => {
    TestEventSource.connections = []
    vi.stubGlobal('EventSource', TestEventSource)
    vi.stubGlobal('fetch', send)
    vi.spyOn(crypto, 'randomUUID').mockReturnValue(FIRST_TASK)
    queue.mockImplementation(async () => accepted())
    send.mockImplementation(async (path, options) => path === '/tasks/reservations' ? accepted() : queue(path, options))
    watch.mockClear()
  })

  afterEach(() => {
    cleanup()
    vi.useRealTimers()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    send.mockReset()
    queue.mockReset()
  })

  it('watches the generated ID and waits for the matching stream before sending', async () => {
    const { result } = renderHook(() => useTaskSubmission(watch))
    await act(async () => result.current.submit('  Draft a summary. '))
    const [source] = TestEventSource.connections

    expect(watch).toHaveBeenCalledWith(FIRST_TASK, true)
    expect(send.mock.calls[0][0]).toBe('/tasks/reservations')
    expect(source.url).toBe(`/tasks/${FIRST_TASK}/events`)
    expect(result.current.state.phase).toBe('connecting')
    source.send('stream.ready', { taskId: OTHER_TASK })
    source.send('stream.error')
    expect(queue).not.toHaveBeenCalled()

    source.send('stream.ready')
    source.send('stream.ready')
    await waitFor(() => expect(result.current.state.phase).toBe('submitted'))
    expect(queue).toHaveBeenCalledOnce()
    const [url, options] = queue.mock.calls[0]
    expect(url).toBe('/tasks')
    expect(options?.method).toBe('POST')
    expect(JSON.parse(options?.body as string)).toEqual({ task_id: FIRST_TASK, prompt: 'Draft a summary.' })
  })

  it('does not connect or queue if the reservation is rejected', async () => {
    send.mockResolvedValueOnce(Response.json({ detail: 'Task not found.' }, { status: 404 }))
    const { result } = renderHook(() => useTaskSubmission(watch))
    await act(async () => result.current.submit('Draft a summary.'))

    expect(result.current.state).toMatchObject({ phase: 'failed', message: 'Task not found.' })
    expect(watch).not.toHaveBeenCalled()
    expect(queue).not.toHaveBeenCalled()
    expect(TestEventSource.connections).toHaveLength(0)
  })

  it('retries a failed request with the same prompt and UUID', async () => {
    queue.mockResolvedValueOnce(Response.json({ detail: 'Queue unavailable.' }, { status: 503 }))
    const { result } = renderHook(() => useTaskSubmission(watch))
    await act(async () => result.current.submit('Draft a summary.'))
    TestEventSource.connections[0].send('stream.ready')
    await waitFor(() => expect(result.current.state).toMatchObject({ phase: 'failed', message: 'Queue unavailable.' }))

    await act(async () => result.current.submit('Draft a summary.'))
    TestEventSource.connections[1].send('stream.ready')
    await waitFor(() => expect(result.current.state.phase).toBe('submitted'))
    expect(queue.mock.calls[1][1]?.body).toBe(queue.mock.calls[0][1]?.body)
    expect(crypto.randomUUID).toHaveBeenCalledOnce()
    expect(watch).toHaveBeenLastCalledWith(FIRST_TASK, false)
  })

  it('does not start a second task while waiting for the stream or POST', async () => {
    const { result } = renderHook(() => useTaskSubmission(watch))
    await act(async () => {
      result.current.submit('First task')
      result.current.submit('Second task')
    })
    TestEventSource.connections[0].send('stream.ready')
    act(() => result.current.submit('Third task'))
    await waitFor(() => expect(result.current.state.phase).toBe('submitted'))
    expect(watch).toHaveBeenCalledOnce()
    expect(queue).toHaveBeenCalledOnce()
  })

  it('reports a stream timeout without queuing a task', async () => {
    vi.useFakeTimers()
    const { result } = renderHook(() => useTaskSubmission(watch))
    await act(async () => result.current.submit('Draft a summary.'))
    const [source] = TestEventSource.connections
    act(() => vi.advanceTimersByTime(10_000))
    expect(result.current.state.phase).toBe('failed')
    source.send('stream.ready')
    expect(queue).not.toHaveBeenCalled()
  })

  it('aborts an unconfirmed queue response at the deadline', async () => {
    vi.useFakeTimers()
    queue.mockImplementationOnce(() => new Promise(() => {}))
    const { result } = renderHook(() => useTaskSubmission(watch))
    await act(async () => result.current.submit('Draft a summary.'))
    TestEventSource.connections[0].send('stream.ready')
    act(() => vi.advanceTimersByTime(20_000))
    expect(result.current.state.phase).toBe('failed')
    expect(queue.mock.calls[0][1]?.signal?.aborted).toBe(true)
  })

  it('does not open a stream for a blank prompt', () => {
    const { result } = renderHook(() => useTaskSubmission(watch))
    act(() => result.current.submit('    '))
    expect(result.current.state.phase).toBe('idle')
    expect(watch).not.toHaveBeenCalled()
    expect(TestEventSource.connections).toHaveLength(0)
  })
})
