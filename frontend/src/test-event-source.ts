import { act } from '@testing-library/react'
import { vi } from 'vitest'

export const FIRST_TASK = '11111111-1111-4111-8111-111111111111'
export const OTHER_TASK = '22222222-2222-4222-8222-222222222222'
export const EVENT_TIME = '2026-12-11T12:30:00Z'

export class TestEventSource extends EventTarget {
  static connections: TestEventSource[] = []
  static CLOSED = 2
  readyState = 0
  onerror: (() => void) | null = null
  close = vi.fn()

  constructor(readonly url: string) {
    super()
    TestEventSource.connections.push(this)
  }

  send(type: string, {
    taskId = FIRST_TASK,
    worker = null,
    data = {},
    timestamp = EVENT_TIME,
    envelopeType = type,
  }: {
    taskId?: string
    worker?: string | null
    data?: unknown
    timestamp?: string
    envelopeType?: string
  } = {}) {
    this.emit(type, JSON.stringify({ type: envelopeType, task_id: taskId, timestamp, worker, data }))
  }

  emit(type: string, data: string) {
    act(() => this.dispatchEvent(new MessageEvent(type, { data })))
  }
}
