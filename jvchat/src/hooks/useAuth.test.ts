import { describe, expect, it } from 'vitest'
import { loginErrorMessage } from './useAuth'

describe('loginErrorMessage', () => {
  it('renders validation details as text without repeating the submitted input', () => {
    const error = { response: { status: 422, data: { detail: [{ input: 'private' }] } } }
    expect(loginErrorMessage(error)).toBe('Check your email address and login details.')
  })

  it('preserves the login message for invalid credentials', () => {
    expect(loginErrorMessage({ response: { status: 401 } })).toBe('Invalid email or password.')
  })
})
