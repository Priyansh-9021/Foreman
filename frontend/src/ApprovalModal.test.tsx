import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ApprovalModal } from './ApprovalModal'
import { FIRST_TASK, OTHER_TASK, TestEventSource } from './test-event-source'

const APPROVAL_ID = '33333333-3333-4333-8333-333333333333'
const NEXT_ID = '44444444-4444-4444-8444-444444444444'
const tools = {
  id: APPROVAL_ID,
  reason: 'Review the change to the draft.',
  prompt: 'Proofread and publish the draft.',
  worker: 'editor',
  calls: [
    { id: 'read-1', name: 'read_draft', args: { draft: 'Example' }, requires_approval: false },
    { id: 'publish-1', name: 'publish_draft', args: { draft: '<example>' }, requires_approval: true },
  ],
}
const handoff = { ...tools, reason: 'Clarify the target audience.', worker: null, calls: [] }
const pendingUrl = `/tasks/${FIRST_TASK}/approvals/pending`
const decisionUrl = `/tasks/${FIRST_TASK}/approvals/${APPROVAL_ID}/decision`
const dialogMethods = Object.getOwnPropertyDescriptors(HTMLDialogElement.prototype)

function deferredResponse() {
  let resolve!: (response: Response) => void
  const promise = new Promise<Response>((finish) => { resolve = finish })
  return { promise, resolve }
}

describe('ApprovalModal', () => {
  let pending: typeof tools | typeof handoff | null
  const fetchMock = vi.fn<(url: string, options?: RequestInit) => Promise<Response>>()

  function requests(method: 'GET' | 'POST') {
    return fetchMock.mock.calls.filter(([, options]) => (options?.method ?? 'GET') === method)
  }

  function dialog() {
    return screen.findByRole('dialog', { name: 'Approval required' })
  }

  beforeEach(() => {
    pending = null
    TestEventSource.connections = []
    vi.stubGlobal('EventSource', TestEventSource)
    vi.stubGlobal('fetch', fetchMock)
    Object.defineProperties(HTMLDialogElement.prototype, {
      showModal: { configurable: true, value(this: HTMLDialogElement) { this.setAttribute('open', '') } },
      close: { configurable: true, value(this: HTMLDialogElement) { this.removeAttribute('open') } },
    })
    fetchMock.mockImplementation(async (_, options) => {
      if (options?.method === 'POST') {
        pending = null
        return Response.json({ status: 'completed', pending_approval_id: null })
      }
      return Response.json(pending)
    })
  })

  afterEach(() => {
    cleanup()
    for (const method of ['showModal', 'close'] as const) {
      const descriptor = dialogMethods[method]
      if (descriptor) Object.defineProperty(HTMLDialogElement.prototype, method, descriptor)
      else Reflect.deleteProperty(HTMLDialogElement.prototype, method)
    }
    vi.unstubAllGlobals()
    fetchMock.mockReset()
  })

  it('does not connect or fetch without a selected task', () => {
    render(<ApprovalModal taskId={null} />)

    expect(TestEventSource.connections).toHaveLength(0)
    expect(fetchMock).not.toHaveBeenCalled()
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('opens on a live request and shows the reason, original task, and entire tool batch', async () => {
    render(<ApprovalModal taskId={FIRST_TASK} />)
    await waitFor(() => expect(requests('GET')).toHaveLength(1))
    expect(screen.queryByRole('dialog')).toBeNull()

    pending = tools
    TestEventSource.connections[0].send('approval.requested', { data: { approval_id: APPROVAL_ID } })

    const review = within(await dialog())
    expect(review.getByText('Review the change to the draft.')).toBeTruthy()
    expect(review.getByText('Original task').parentElement?.textContent).toContain(tools.prompt)
    expect(review.getByText('Tool calls from editor')).toBeTruthy()
    expect(review.getByText('Runs with batch')).toBeTruthy()
    expect(review.getByText('Requires approval')).toBeTruthy()
    expect(review.getByLabelText('Arguments for publish_draft').textContent).toContain('<example>')
    expect(document.activeElement).toBe(review.getByRole('heading', { name: 'Approval required' }))
    expect(requests('GET').at(-1)?.[0]).toBe(pendingUrl)
  })

  it('recovers a saved request and lets the reviewer dismiss and reopen without deciding', async () => {
    pending = tools
    render(<ApprovalModal taskId={FIRST_TASK} />)
    const review = await dialog()

    fireEvent(review, new Event('cancel', { cancelable: true }))
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(requests('POST')).toHaveLength(0)
    fireEvent.click(screen.getByRole('button', { name: 'Review pending approval' }))
    expect(await dialog()).toBeTruthy()
  })

  it('approves once while submitting and opens a subsequent pending request', async () => {
    pending = tools
    render(<ApprovalModal taskId={FIRST_TASK} />)
    const review = within(await dialog())
    const approve = review.getByRole<HTMLButtonElement>('button', { name: 'Approve & resume' })
    const receipt = deferredResponse()
    fetchMock.mockImplementation(async (_, options) => options?.method === 'POST' ? receipt.promise : Response.json(pending))

    fireEvent.click(approve)
    fireEvent.click(approve)
    expect(approve.disabled).toBe(true)
    expect(review.getByRole<HTMLButtonElement>('button', { name: 'Reject' }).disabled).toBe(true)
    expect(requests('POST')).toHaveLength(1)
    const [url, options] = requests('POST')[0]
    expect(url).toBe(decisionUrl)
    expect(JSON.parse(options?.body as string)).toEqual({ decision: 'approved' })

    pending = { ...tools, id: NEXT_ID, reason: 'Review the next action.' }
    receipt.resolve(Response.json({ status: 'awaiting_approval', pending_approval_id: NEXT_ID }))
    expect(await screen.findByText('Review the next action.')).toBeTruthy()
  })

  it('rejects a human-only handoff without requiring a resolution', async () => {
    pending = handoff
    render(<ApprovalModal taskId={FIRST_TASK} />)
    fireEvent.click(within(await dialog()).getByRole('button', { name: 'Reject' }))

    expect(await screen.findByText('Request rejected. The task ended.')).toBeTruthy()
    expect(JSON.parse(requests('POST')[0][1]?.body as string)).toEqual({ decision: 'rejected' })
    expect(screen.queryByRole('dialog')).toBeNull()
  })

  it('requires a written resolution to approve a human-only handoff and trims it', async () => {
    pending = handoff
    render(<ApprovalModal taskId={FIRST_TASK} />)
    const review = within(await dialog())
    const approve = review.getByRole<HTMLButtonElement>('button', { name: 'Approve & complete' })
    const resolution = review.getByLabelText('Human resolution')

    fireEvent.change(resolution, { target: { value: '   ' } })
    expect(approve.disabled).toBe(true)
    fireEvent.change(resolution, { target: { value: '  Use the internal audience.  ' } })
    fireEvent.click(approve)

    expect(await screen.findByText('Approval recorded. The task completed.')).toBeTruthy()
    expect(JSON.parse(requests('POST')[0][1]?.body as string)).toEqual({
      decision: 'approved', human_resolution: 'Use the internal audience.',
    })
  })

  it('keeps a pending request reviewable after a failed decision', async () => {
    pending = tools
    fetchMock.mockImplementation(async (_, options) =>
      options?.method === 'POST'
        ? Response.json({ detail: 'Approving tools requires the configured supervisor.' }, { status: 503 })
        : Response.json(pending),
    )
    render(<ApprovalModal taskId={FIRST_TASK} />)
    const review = within(await dialog())
    fireEvent.click(review.getByRole('button', { name: 'Approve & resume' }))

    expect((await review.findByRole('alert')).textContent).toBe('Approving tools requires the configured supervisor.')
    expect(review.getByRole<HTMLButtonElement>('button', { name: 'Reject' }).disabled).toBe(false)
  })

  it('refreshes after reconnect and closes a request decided in another client', async () => {
    render(<ApprovalModal taskId={FIRST_TASK} />)
    const [source] = TestEventSource.connections
    await waitFor(() => expect(requests('GET')).toHaveLength(1))
    pending = tools
    source.send('stream.ready')
    expect(await dialog()).toBeTruthy()

    pending = null
    source.send('approval.decided', { data: { approval_id: APPROVAL_ID, decision: 'rejected' } })
    await waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())
    expect(requests('POST')).toHaveLength(0)
  })

  it('aborts an old task lookup and ignores its response after switching tasks', async () => {
    const oldLookup = deferredResponse()
    fetchMock.mockImplementation(async (url) => url === pendingUrl ? oldLookup.promise : Response.json(null))
    const { rerender } = render(<ApprovalModal taskId={FIRST_TASK} />)
    await waitFor(() => expect(requests('GET')).toHaveLength(1))
    const signal = requests('GET')[0][1]?.signal
    const [oldStream] = TestEventSource.connections

    rerender(<ApprovalModal taskId={OTHER_TASK} />)
    expect(oldStream.close).toHaveBeenCalledOnce()
    expect(signal?.aborted).toBe(true)
    oldLookup.resolve(Response.json(tools))
    await waitFor(() => expect(requests('GET').at(-1)?.[0]).toBe(`/tasks/${OTHER_TASK}/approvals/pending`))
    expect(screen.queryByRole('dialog')).toBeNull()
  })
})
