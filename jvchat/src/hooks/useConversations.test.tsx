import { act, renderHook, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { apiClient } from '../config/api'
import type { Conversation, ConversationPage } from '../types/conversation'
import { getConversations, saveConversations, setToken } from '../utils/storage'
import { useConversations } from './useConversations'

vi.mock('../config/api', () => ({ apiClient: { listMyConversations: vi.fn() } }))

function signInAs(user: string) {
  setToken(`synthetic.${btoa(JSON.stringify({ sub: user }))}.test`)
}

function row(session: string, timestamp: string, agent = 'agent'): Conversation {
  return { session_id: session, agent_id: agent, agent_name: agent, created_at: timestamp }
}

describe('signed-in conversation discovery', () => {
  beforeEach(() => {
    localStorage.clear()
    vi.resetAllMocks()
    signInAs('caller')
  })

  it('pages remote metadata and preserves a local preview', async () => {
    const recent = row('recent', '2026-12-10T12:00:00Z')
    const older = row('older', '2026-12-09T12:00:00Z')
    saveConversations([{ ...recent, last_message: 'Existing preview' }], 'caller')
    vi.mocked(apiClient.listMyConversations)
      .mockResolvedValueOnce({ conversations: [recent], next_cursor: 'older-page' })
      .mockResolvedValueOnce({ conversations: [older, row('other', older.created_at, 'other-agent')], next_cursor: null })

    const { result } = renderHook(() => useConversations('agent'))
    await waitFor(() => expect(result.current.hasOlder).toBe(true))
    act(() => result.current.loadOlder())
    await waitFor(() => expect(result.current.conversations).toHaveLength(2))

    expect(apiClient.listMyConversations).toHaveBeenLastCalledWith(
      'agent', expect.any(AbortSignal), 'older-page',
    )
    expect(result.current.conversations[0]).toMatchObject({ last_message: 'Existing preview' })
    expect(getConversations('caller').map(item => item.session_id)).toEqual(['recent', 'older'])
    expect(result.current.hasOlder).toBe(false)
  })

  it('ignores an in-flight response after the signed-in caller changes', async () => {
    let deliver: (page: ConversationPage) => void = () => {}
    vi.mocked(apiClient.listMyConversations)
      .mockImplementationOnce(() => new Promise(resolve => { deliver = resolve }))
      .mockResolvedValueOnce({ conversations: [], next_cursor: null })
    const { result, rerender } = renderHook(() => useConversations('agent'))
    const firstSignal = vi.mocked(apiClient.listMyConversations).mock.calls[0][1]

    signInAs('new-caller')
    rerender()
    expect(firstSignal.aborted).toBe(true)
    await act(async () => deliver({ conversations: [row('previous', '2026-12-10T12:00:00Z')], next_cursor: null }))

    expect(apiClient.listMyConversations).toHaveBeenCalledTimes(2)
    expect(result.current.conversations).toEqual([])
    expect(getConversations('caller')).toEqual([])
    expect(getConversations('new-caller')).toEqual([])
  })
})
