import { Activity, ArrowDown, Check, CircleAlert, Hourglass, Network, Wrench } from 'lucide-react'
import { useId, useLayoutEffect, useReducer, useRef, useState } from 'react'
import { initialTimeline, reduceTimeline } from './event-timeline-state'
import type { TimelineEntry } from './event-timeline-state'
import { connectionLabel, normalizeTaskId, useTaskEvents } from './task-events'
import './event-timeline.css'

export type EventTimelineProps = {
  taskId: string | null
  className?: string
}

const clock = new Intl.DateTimeFormat(undefined, { hour: 'numeric', minute: '2-digit', second: '2-digit' })
const dateAndTime = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'long' })

const icons = { task: Activity, agent: Network, tool: Wrench, result: Check, approval: Hourglass }

function TimelineRow({ entry }: { entry: TimelineEntry }) {
  const Icon = entry.tone === 'error' ? CircleAlert : icons[entry.kind]
  const timestamp = new Date(entry.timestamp)

  return (
    <li className="event-timeline__entry" data-tone={entry.tone}>
      <span className="event-timeline__marker" aria-hidden="true"><Icon size={15} /></span>
      <div className="event-timeline__content">
        <div className="event-timeline__meta">
          <span>{entry.actor}</span>
          <time dateTime={entry.timestamp} title={dateAndTime.format(timestamp)}>{clock.format(timestamp)}</time>
        </div>
        <p className="event-timeline__title">{entry.title}</p>
        {entry.detail && <p className="event-timeline__detail">{entry.detail}</p>}
        {entry.tool && <code title={`Call ID ${entry.tool.callId}`}>{entry.tool.name}</code>}
        {entry.output && (
          <details className="event-timeline__output">
            <summary>View worker output</summary>
            <p>{entry.output}</p>
          </details>
        )}
      </div>
    </li>
  )
}

export function EventTimeline({ taskId, className }: EventTimelineProps) {
  const id = normalizeTaskId(taskId)
  return <TaskTimeline key={id} taskId={id} className={className} />
}

function TaskTimeline({ taskId, className }: EventTimelineProps) {
  const [state, dispatch] = useReducer(reduceTimeline, taskId, initialTimeline)
  const [following, setFollowing] = useState(true)
  const log = useRef<HTMLDivElement>(null)
  const headingId = useId()
  const logId = useId()

  useTaskEvents(taskId, dispatch)

  useLayoutEffect(() => {
    if (following && log.current) log.current.scrollTop = log.current.scrollHeight
  }, [following, state.entries])

  const isEmpty = state.entries.length === 0
  const emptyText = {
    idle: 'Enter a task ID to watch its updates.',
    connecting: 'Opening the event stream…',
    live: 'Waiting for the first task update.',
    reconnecting: 'Waiting for the stream to reconnect.',
    offline: 'Watch the task again to reconnect.',
  }

  return (
    <section className={['event-timeline', className].filter(Boolean).join(' ')} aria-labelledby={headingId}>
      <header className="event-timeline__header">
        <h2 id={headingId}>Event timeline</h2>
        <span className="event-timeline__connection" data-connection={state.connection} role="status">
          <span aria-hidden="true" />{connectionLabel[state.connection]}
        </span>
      </header>
      <div className="event-timeline__body">
        <div
          className="event-timeline__log"
          id={logId}
          ref={log}
          role="log"
          aria-label="Task events"
          tabIndex={isEmpty ? undefined : 0}
          onScroll={(event) => {
            const { scrollHeight, scrollTop, clientHeight } = event.currentTarget
            setFollowing(scrollHeight - scrollTop - clientHeight <= 24)
          }}
        >
          {isEmpty ? (
            <p className="event-timeline__empty">
              <span aria-hidden="true"><Activity size={21} /></span>
              {emptyText[state.connection]}
            </p>
          ) : (
            <ol className="event-timeline__entries">
              {state.entries.map((entry) => <TimelineRow key={entry.id} entry={entry} />)}
            </ol>
          )}
        </div>
        {!following && !isEmpty && (
          <button
            className="event-timeline__latest"
            type="button"
            aria-controls={logId}
            onClick={() => {
              log.current?.focus({ preventScroll: true })
              setFollowing(true)
            }}
          >
            Jump to latest <ArrowDown size={14} aria-hidden="true" />
          </button>
        )}
      </div>
    </section>
  )
}
