import { act, cleanup, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { useTaskSubmission } from './task-submission'
import { FIRST_TASK, OTHER_TASK, TestEventSource } from './test-event-source'

const accepted = () => Response.json({ task_id: FIRST_TASK }, { status: 202 })

describe('useTaskSubmission', () => {
  const send = vi.fn<typeof fetch>()
  const watch = vi.fn()

  beforeEach(() => {
    TestEventSource.connections = []
    vi.stubGlobal('EventSource', TestEventSource)
    vi.stubGlobal('fetch', send)
    vi.spyOn(crypto, 'randomUUID').mockReturnValue(FIRST_TASK)
    send.mockImplementation(async () => accepted())
    watch.mockClear()
  })

  afterEach(() => {
    cleanup()
    vi.useRealTimers()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
    send.mockReset()
  })

  it('watches the generated ID and waits for the matching stream before sending', async () => {
    const { result } = renderHook(() => useTaskSubmission(watch))
    act(() => result.current.submit('  Draft a summary. '))
    const [source] = TestEventSource.connections

    expect(watch).toHaveBeenCalledWith(FIRST_TASK, true)
    expect(source.url).toBe(`/tasks/${FIRST_TASK}/events`)
    expect(result.current.state.phase).toBe('connecting')
    source.send('stream.ready', { taskId: OTHER_TASK })
    source.send('stream.error')
    expect(send).not.toHaveBeenCalled()

    source.send('stream.ready')
    source.send('stream.ready')
    await waitFor(() => expect(result.current.state.phase).toBe('submitted'))
    expect(send).toHaveBeenCalledOnce()
    const [url, options] = send.mock.calls[0]
    expect(url).toBe('/tasks')
    expect(options?.method).toBe('POST')
    expect(JSON.parse(options?.body as string)).toEqual({ task_id: FIRST_TASK, prompt: 'Draft a summary.' })
  })

  it('retries a failed request with the same prompt and UUID', async () => {
    send.mockResolvedValueOnce(Response.json({ detail: 'Queue unavailable.' }, { status: 503 }))
    const { result } = renderHook(() => useTaskSubmission(watch))
    act(() => result.current.submit('Draft a summary.'))
    TestEventSource.connections[0].send('stream.ready')
    await waitFor(() => expect(result.current.state).toMatchObject({ phase: 'failed', message: 'Queue unavailable.' }))

    act(() => result.current.submit('Draft a summary.'))
    TestEventSource.connections[1].send('stream.ready')
    await waitFor(() => expect(result.current.state.phase).toBe('submitted'))
    expect(send.mock.calls[1][1]?.body).toBe(send.mock.calls[0][1]?.body)
    expect(crypto.randomUUID).toHaveBeenCalledOnce()
    expect(watch).toHaveBeenLastCalledWith(FIRST_TASK, false)
  })

  it('does not start a second task while waiting for the stream or POST', async () => {
    const { result } = renderHook(() => useTaskSubmission(watch))
    act(() => {
      result.current.submit('First task')
      result.current.submit('Second task')
    })
    TestEventSource.connections[0].send('stream.ready')
    act(() => result.current.submit('Third task'))
    await waitFor(() => expect(result.current.state.phase).toBe('submitted'))
    expect(watch).toHaveBeenCalledOnce()
    expect(send).toHaveBeenCalledOnce()
  })

  it('reports a stream timeout without queuing a task', () => {
    vi.useFakeTimers()
    const { result } = renderHook(() => useTaskSubmission(watch))
    act(() => result.current.submit('Draft a summary.'))
    const [source] = TestEventSource.connections
    act(() => vi.advanceTimersByTime(10_000))
    expect(result.current.state.phase).toBe('failed')
    source.send('stream.ready')
    expect(send).not.toHaveBeenCalled()
  })

  it('aborts an unconfirmed queue response at the deadline', () => {
    vi.useFakeTimers()
    send.mockImplementationOnce(() => new Promise(() => {}))
    const { result } = renderHook(() => useTaskSubmission(watch))
    act(() => result.current.submit('Draft a summary.'))
    TestEventSource.connections[0].send('stream.ready')
    act(() => vi.advanceTimersByTime(20_000))
    expect(result.current.state.phase).toBe('failed')
    expect(send.mock.calls[0][1]?.signal?.aborted).toBe(true)
  })

  it('does not open a stream for a blank prompt', () => {
    const { result } = renderHook(() => useTaskSubmission(watch))
    act(() => result.current.submit('    '))
    expect(result.current.state.phase).toBe('idle')
    expect(watch).not.toHaveBeenCalled()
    expect(TestEventSource.connections).toHaveLength(0)
  })
})
