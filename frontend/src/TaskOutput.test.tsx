import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { TaskOutput } from './TaskOutput'
import { FIRST_TASK, OTHER_TASK } from './test-event-source'

const taskResult = (taskId: string, status: string, output: string | null = null) =>
  Response.json({ task_id: taskId, status, output })

describe('TaskOutput', () => {
  afterEach(() => {
    cleanup()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('loads previously completed output with Markdown and copies the source text', async () => {
    const output = '## Delivery plan\n\n- Confirm the owners.\n\n<script>alert(1)</script>'
    const fetchResult = vi.fn<typeof fetch>().mockResolvedValueOnce(taskResult(FIRST_TASK, 'completed', output))
    const copy = vi.fn().mockResolvedValue(undefined)
    vi.stubGlobal('fetch', fetchResult)
    vi.stubGlobal('navigator', { clipboard: { writeText: copy } })

    const { container } = render(<TaskOutput taskId={FIRST_TASK} />)

    expect(await screen.findByRole('heading', { name: 'Delivery plan' })).toBeTruthy()
    expect(container.querySelector('script')).toBeNull()
    expect(fetchResult).toHaveBeenCalledWith(`/tasks/${FIRST_TASK}/result`, expect.objectContaining({ cache: 'no-store' }))
    fireEvent.click(screen.getByRole('button', { name: 'Copy' }))
    expect(await screen.findByRole('button', { name: 'Copied' })).toBeTruthy()
    expect(copy).toHaveBeenCalledWith(output)
  })

  it('shows the saved answer even when the live stream misses the completion event', async () => {
    vi.useFakeTimers()
    const fetchResult = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(taskResult(FIRST_TASK, 'running'))
      .mockResolvedValueOnce(taskResult(FIRST_TASK, 'completed', 'The final combined answer.'))
    vi.stubGlobal('fetch', fetchResult)

    await act(async () => { render(<TaskOutput taskId={FIRST_TASK} />) })
    expect(screen.getByText('Running')).toBeTruthy()
    await act(async () => { await vi.runOnlyPendingTimersAsync() })
    expect(screen.getByText('The final combined answer.')).toBeTruthy()
    await act(async () => { await vi.runOnlyPendingTimersAsync() })
    expect(fetchResult).toHaveBeenCalledTimes(2)
  })

  it('ignores a delayed result from a previously watched task', async () => {
    let finishOldRequest: (response: Response) => void = () => {}
    const oldRequest = new Promise<Response>((resolve) => { finishOldRequest = resolve })
    const fetchResult = vi.fn<typeof fetch>()
      .mockReturnValueOnce(oldRequest)
      .mockResolvedValueOnce(taskResult(OTHER_TASK, 'completed', 'Current output.'))
    vi.stubGlobal('fetch', fetchResult)

    const { rerender } = render(<TaskOutput taskId={FIRST_TASK} />)
    rerender(<TaskOutput taskId={OTHER_TASK} />)
    expect(await screen.findByText('Current output.')).toBeTruthy()
    await act(async () => { finishOldRequest(taskResult(FIRST_TASK, 'completed', 'Stale output.')) })
    expect(screen.queryByText('Stale output.')).toBeNull()
    expect(fetchResult.mock.calls[0][1]?.signal?.aborted).toBe(true)
  })
})
