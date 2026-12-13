import { Archive, ChevronDown, Search, X } from 'lucide-react'
import { useCallback, useEffect, useId, useRef, useState } from 'react'
import type { FormEvent } from 'react'
import { normalizeTaskId } from './task-events'
import './memory-explorer.css'

export type MemoryExplorerProps = {
  taskId?: string | null
  className?: string
}

type Cursor = { created_at: string; id: string }
type MemoryItem = Cursor & {
  content: string
  metadata: unknown
  embedding_model: string | null
  distance: number | null
}
type MemoryPage = { items: MemoryItem[]; next_cursor: Cursor | null; embedding_model: string | null }

const dateFormat = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' })
const distanceFormat = new Intl.NumberFormat(undefined, { maximumFractionDigits: 3 })

async function fetchPage(taskId: string | null, query: string, cursor: Cursor | null, signal: AbortSignal) {
  const params = new URLSearchParams()
  if (taskId) params.set('task_id', taskId)
  if (cursor) {
    params.set('before_created_at', cursor.created_at)
    params.set('before_id', cursor.id)
  }
  const response = query
    ? await fetch('/memories/search', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ query, task_id: taskId }),
      signal,
    })
    : await fetch(`/memories${params.size ? `?${params}` : ''}`, { signal, cache: 'no-store' })
  if (!response.ok) {
    const error: { detail?: unknown } | null = await response.json().catch(() => null)
    throw new Error(typeof error?.detail === 'string' ? error.detail : 'The memory service could not complete the request.')
  }
  return response.json() as Promise<MemoryPage>
}

function MemoryCard({ memory }: { memory: MemoryItem }) {
  const preview = memory.content.split('\n', 6).slice(0, 5).join('\n').slice(0, 360)
  const hasMetadata = memory.metadata != null && (
    typeof memory.metadata !== 'object' || Object.keys(memory.metadata).length > 0
  )
  return (
    <li className="memory-card">
      <div className="memory-card__facts">
        <time dateTime={memory.created_at}>{dateFormat.format(new Date(memory.created_at))}</time>
        {memory.distance !== null ? (
          <span className="memory-card__badge" title="Lower distances are closer matches">
            Distance {distanceFormat.format(memory.distance)}
          </span>
        ) : !memory.embedding_model && <span className="memory-card__badge">Text only</span>}
      </div>
      {preview === memory.content ? (
        <p className="memory-card__text">{memory.content}</p>
      ) : (
        <details className="memory-card__expansion">
          <summary>
            <span className="memory-card__preview">{preview.trimEnd()}…</span>
            <span className="memory-card__expand-label"><ChevronDown size={16} aria-hidden="true" /> Full memory</span>
          </summary>
          <p className="memory-card__text">{memory.content}</p>
        </details>
      )}
      {hasMetadata && (
        <details className="memory-card__metadata">
          <summary>Metadata</summary>
          <pre>{JSON.stringify(memory.metadata, null, 2)}</pre>
        </details>
      )}
    </li>
  )
}

function MemoryResults({ taskId, query }: { taskId: string | null; query: string }) {
  const [page, setPage] = useState<MemoryPage>({ items: [], next_cursor: null, embedding_model: null })
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState('')
  const active = useRef<AbortController | null>(null)
  const headingId = useId()

  const load = useCallback(async (cursor: Cursor | null) => {
    active.current?.abort()
    const controller = new AbortController()
    active.current = controller
    setLoading(true)
    setError('')
    try {
      const result = await fetchPage(taskId, query, cursor, controller.signal)
      if (controller.signal.aborted) return
      setPage((previous) => cursor ? { ...result, items: [...previous.items, ...result.items] } : result)
    } catch (failure) {
      if (controller.signal.aborted) return
      setError(failure instanceof Error && !(failure instanceof TypeError || failure instanceof SyntaxError)
        ? failure.message
        : 'Could not reach the memory service.')
    } finally {
      if (!controller.signal.aborted) setLoading(false)
    }
  }, [query, taskId])

  useEffect(() => {
    void load(null)
    return () => active.current?.abort()
  }, [load])

  const count = page.items.length
  return (
    <section className="memory-results" aria-labelledby={headingId}>
      <header className="memory-results__header">
        <div>
          <h2 id={headingId}>{query ? 'Semantic results' : 'Recent memories'}</h2>
          {query && <p>“{query}”</p>}
        </div>
        <p className="memory-results__count" role="status">
          {loading ? (query ? 'Searching…' : 'Loading…') : !error && `${count} ${count === 1 ? 'memory' : 'memories'}`}
        </p>
      </header>
      {count > 0 && (
        <ol className="memory-results__list">
          {page.items.map((memory) => <MemoryCard key={memory.id} memory={memory} />)}
        </ol>
      )}
      {loading && count === 0 && (
        <div className="memory-results__skeleton" aria-hidden="true">
          <span /><span /><span />
        </div>
      )}
      {error && (
        <div className="memory-results__message">
          <p role="alert">{error}</p>
          <button className="memory-secondary" type="button" onClick={() => void load(page.next_cursor)}>Retry</button>
        </div>
      )}
      {!loading && !error && count === 0 && (
        <div className="memory-results__message">
          <Archive size={22} aria-hidden="true" />
          <p>
            {query
              ? `No memories in this scope have a compatible ${page.embedding_model ?? 'search'} embedding.`
              : 'No memories have been saved in this scope yet.'}
          </p>
        </div>
      )}
      {page.next_cursor && !error && (
        <div className="memory-results__more">
          <button
            className="memory-secondary"
            type="button"
            disabled={loading}
            onClick={() => void load(page.next_cursor)}
          >
            Load more <ChevronDown size={16} aria-hidden="true" />
          </button>
        </div>
      )}
    </section>
  )
}

export function MemoryExplorer({ taskId = null, className }: MemoryExplorerProps) {
  const id = normalizeTaskId(taskId)
  const [scope, setScope] = useState<'shared' | 'task'>('shared')
  const [draft, setDraft] = useState('')
  const [search, setSearch] = useState({ query: '', attempt: 0 })
  const searchId = useId()
  const scopeId = useId()
  const selectedTask = scope === 'task' ? id : null

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const query = draft.trim()
    setDraft(query)
    setSearch((previous) => ({ query, attempt: previous.attempt + 1 }))
  }

  return (
    <div className={['memory-explorer', className].filter(Boolean).join(' ')}>
      <header className="workspace-heading">
        <div>
          <h1>Memory explorer</h1>
          <p>Search by meaning to find saved context and past agent results.</p>
        </div>
      </header>
      <form className="memory-search" aria-label="Search memories" onSubmit={submit}>
        <div className="memory-search__field">
          <label htmlFor={searchId}>Search by meaning</label>
          <div className="memory-search__input">
            <Search size={18} aria-hidden="true" />
            <input
              type="search"
              id={searchId}
              value={draft}
              maxLength={1000}
              placeholder="Describe what you’re looking for"
              onChange={(event) => setDraft(event.target.value)}
            />
            {(draft || search.query) && (
              <button
                className="memory-search__clear"
                type="button"
                aria-label="Clear search"
                onClick={() => {
                  setDraft('')
                  setSearch((previous) => ({ query: '', attempt: previous.attempt + 1 }))
                }}
              >
                <X size={17} aria-hidden="true" />
              </button>
            )}
          </div>
        </div>
        {id && (
          <div className="memory-search__field">
            <label htmlFor={scopeId}>Memory scope</label>
            <select id={scopeId} value={scope} onChange={(event) => setScope(event.target.value === 'task' ? 'task' : 'shared')}>
              <option value="shared">Shared memories</option>
              <option value="task">Watched task</option>
            </select>
          </div>
        )}
        <button className="button button--primary memory-search__submit" type="submit">Search</button>
      </form>
      <MemoryResults key={`${selectedTask}:${search.attempt}`} taskId={selectedTask} query={search.query} />
    </div>
  )
}
