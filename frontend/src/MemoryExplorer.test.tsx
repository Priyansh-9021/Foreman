import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { MemoryExplorer } from './MemoryExplorer'
import { FIRST_TASK, OTHER_TASK } from './test-event-source'

const createdAt = '2026-12-11T12:00:00Z'
const sharedMemory = {
  id: '33333333-3333-4333-8333-333333333333',
  created_at: createdAt,
  content: 'The editorial workspace holds final drafts.',
  metadata: { source: '<literal tag>' },
  distance: null,
  embedding_model: null,
}
const olderMemory = {
  ...sharedMemory,
  id: '44444444-4444-4444-8444-444444444444',
  content: 'An earlier memory.',
  metadata: {},
}
const taskMemory = { ...olderMemory, content: 'Only available to this task.' }
const cursor = { id: sharedMemory.id, created_at: sharedMemory.created_at }

function page(items: Array<Record<string, unknown>>, nextCursor: typeof cursor | null = null, model: string | null = null) {
  return Response.json({ items, next_cursor: nextCursor, embedding_model: model })
}

function deferredResponse() {
  let resolve!: (response: Response) => void
  const promise = new Promise<Response>((finish) => { resolve = finish })
  return { promise, resolve }
}

function searchFor(query: string) {
  fireEvent.change(screen.getByRole('searchbox'), { target: { value: query } })
  fireEvent.submit(screen.getByRole('form', { name: 'Search memories' }))
}

describe('MemoryExplorer', () => {
  const fetchMemory = vi.fn<(url: string, options?: RequestInit) => Promise<Response>>()

  beforeEach(() => {
    vi.stubGlobal('fetch', fetchMemory)
    fetchMemory.mockImplementation(async () => page([sharedMemory]))
  })

  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    fetchMemory.mockReset()
  })

  it('shows recent shared memories without calling the embedding route', async () => {
    const recent = deferredResponse()
    fetchMemory.mockReturnValueOnce(recent.promise)
    const { container } = render(<MemoryExplorer className="workspace-memory" />)
    expect(container.firstElementChild?.classList.contains('workspace-memory')).toBe(true)
    expect(screen.getByRole('status').textContent).toBe('Loading…')
    recent.resolve(page([sharedMemory]))

    const results = within(await screen.findByRole('region', { name: 'Recent memories' }))
    expect(await results.findByText(sharedMemory.content)).toBeTruthy()
    expect(results.getByText('Text only')).toBeTruthy()
    expect(fetchMemory.mock.calls.map(([url]) => url)).toEqual(['/memories'])
    expect(screen.queryByLabelText('Memory scope')).toBeNull()
    fireEvent.click(results.getByText('Metadata'))
    expect(results.getByText(/literal tag/).textContent).toContain('<literal tag>')
  })

  it('appends another page without discarding memories already loaded', async () => {
    fetchMemory.mockImplementationOnce(async () => page([sharedMemory], cursor))
    fetchMemory.mockImplementationOnce(async () => page([olderMemory]))
    render(<MemoryExplorer />)
    fireEvent.click(await screen.findByRole('button', { name: 'Load more' }))
    expect(await screen.findByText(olderMemory.content)).toBeTruthy()
    expect(screen.getAllByRole('listitem')).toHaveLength(2)
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull()

    const url = new URL(fetchMemory.mock.calls[1][0], window.location.origin)
    expect(url.searchParams.get('before_id')).toBe(cursor.id)
    expect(url.searchParams.get('before_created_at')).toBe(cursor.created_at)
  })

  it('submits a trimmed query for the selected task and shows local distance ranking', async () => {
    fetchMemory.mockImplementation(async (url) => {
      if (url === '/memories/search') {
        return page([
          { ...taskMemory, distance: 0.012, embedding_model: 'all-minilm' },
          { ...sharedMemory, distance: 0.335, embedding_model: 'all-minilm' },
        ], null, 'all-minilm')
      }
      return url.includes('task_id=') ? page([taskMemory]) : page([sharedMemory])
    })
    render(<MemoryExplorer taskId={FIRST_TASK} />)
    await screen.findByText(sharedMemory.content)
    fireEvent.change(screen.getByLabelText('Memory scope'), { target: { value: 'task' } })
    await screen.findByText(taskMemory.content)
    expect(fetchMemory.mock.calls.at(-1)?.[0]).toBe(`/memories?task_id=${FIRST_TASK}`)
    searchFor('  where do drafts go?  ')

    const results = within(await screen.findByRole('region', { name: 'Semantic results' }))
    const rows = await results.findAllByRole('listitem')
    expect(rows[0].textContent).toContain(taskMemory.content)
    expect(within(rows[0]).getByText(/^Distance /)).toBeTruthy()
    const [path, request] = fetchMemory.mock.calls.at(-1)!
    expect(path).toBe('/memories/search')
    expect(request?.method).toBe('POST')
    expect(JSON.parse(request?.body as string)).toEqual({ query: 'where do drafts go?', task_id: FIRST_TASK })

    fireEvent.click(screen.getByRole('button', { name: 'Clear search' }))
    expect(await screen.findByRole('region', { name: 'Recent memories' })).toBeTruthy()
    expect(await screen.findByText(taskMemory.content)).toBeTruthy()
  })

  it('cancels an earlier search when a new search is submitted', async () => {
    const oldSearch = deferredResponse()
    fetchMemory.mockImplementation(async (url, options) => {
      if (url !== '/memories/search') return page([sharedMemory])
      return JSON.parse(options?.body as string).query === 'earlier'
        ? oldSearch.promise
        : page([taskMemory], null, 'all-minilm')
    })
    render(<MemoryExplorer />)
    await screen.findByText(sharedMemory.content)
    searchFor('earlier')
    const signal = fetchMemory.mock.calls.at(-1)?.[1]?.signal
    searchFor('latest')
    expect(signal?.aborted).toBe(true)
    expect(await screen.findByText(taskMemory.content)).toBeTruthy()

    await act(async () => oldSearch.resolve(page([olderMemory], null, 'all-minilm')))
    expect(screen.queryByText(olderMemory.content)).toBeNull()
  })

  it('does not render an earlier task scope after the watched task changes', async () => {
    const oldScope = deferredResponse()
    fetchMemory.mockImplementation(async (url) => url.includes(FIRST_TASK) ? oldScope.promise : page([olderMemory]))
    const { rerender } = render(<MemoryExplorer taskId={FIRST_TASK} />)
    await screen.findByText(olderMemory.content)
    fireEvent.change(screen.getByLabelText('Memory scope'), { target: { value: 'task' } })
    const signal = fetchMemory.mock.calls.at(-1)?.[1]?.signal
    rerender(<MemoryExplorer taskId={OTHER_TASK} />)
    expect(signal?.aborted).toBe(true)
    await act(async () => oldScope.resolve(page([taskMemory])))
    expect(await screen.findByText(olderMemory.content)).toBeTruthy()
    expect(screen.queryByText(taskMemory.content)).toBeNull()
    expect(fetchMemory.mock.calls.at(-1)?.[0]).toBe(`/memories?task_id=${OTHER_TASK}`)
  })

  it('shows a retryable error and an explicit empty search state', async () => {
    render(<MemoryExplorer />)
    await screen.findByText(sharedMemory.content)
    fetchMemory.mockImplementationOnce(async () => Response.json({ detail: 'Ollama could not embed the search text.' }, { status: 503 }))
    searchFor('delivery date')
    expect((await screen.findByRole('alert')).textContent).toBe('Ollama could not embed the search text.')

    fetchMemory.mockImplementationOnce(async () => page([], null, 'all-minilm'))
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }))
    await waitFor(() => expect(screen.getByText(/compatible all-minilm embedding/)).toBeTruthy())
    expect(screen.queryByRole('alert')).toBeNull()
  })
})
