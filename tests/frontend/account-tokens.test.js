/*
 *  Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.
 */

const okJson = data => Promise.resolve({ ok: true, json: () => Promise.resolve(data) })

describe('account tokens page', () => {
  let currentAuthUser
  let userProviderPayloads
  let accessTokenPayloads

  beforeEach(() => {
    jest.resetModules()
    document.body.innerHTML = '<div id="page-root"></div>'
    currentAuthUser = { username: 'atlas-admin', is_active: true, auth_type: 'local' }
    userProviderPayloads = []
    accessTokenPayloads = []

    global.fetch = jest.fn((url, options = {}) => {
      const target = String(url)
      const method = String(options.method || 'GET').toUpperCase()

      if (target === '/api/auth/me') {
        return okJson(currentAuthUser)
      }
      if (target === '/api/service-providers/available-instances') {
        return okJson({
          providers: [
            { provider_type: 'smartcmp', instance_name: 'default', auth_type: ['cookie', 'user_token'] },
            { provider_type: 'smartcmp', instance_name: 'backup', auth_type: 'cookie' }
          ]
        })
      }
      if (target === '/api/service-providers/definitions') {
        return okJson({
          providers: [{
            provider_type: 'smartcmp',
            display_name: 'SmartCMP',
            schema: {
              fields: [
                { name: 'base_url', label: 'Base URL', type: 'text', required: true },
                { name: 'user_token', label: 'User Token', type: 'password', required: true, auth_types: ['user_token'] }
              ]
            }
          }]
        })
      }
      if (target === '/api/users/me/provider-settings' && method === 'GET') {
        return okJson({ providers: { smartcmp: { default: { configured: true, config: {} } } } })
      }
      if (target === '/api/users/me/provider-settings' && method === 'PUT') {
        const payload = JSON.parse(options.body)
        userProviderPayloads.push(payload)
        return okJson({ providers: { [payload.provider_type]: { [payload.instance_name]: { configured: true, config: payload.config } } } })
      }
      if (target === '/api/access-tokens' && method === 'GET') {
        return okJson({ tokens: [], total: 0 })
      }
      if (target === '/api/access-tokens' && method === 'POST') {
        const payload = JSON.parse(options.body)
        accessTokenPayloads.push(payload)
        return okJson({ id: 'access-token-1', name: payload.name, token: 'ac_pat_v1_one_time_plaintext', token_hint: 'ac_pat_v1_...text' })
      }
      return okJson({})
    })
  })

  test('filters user_token providers and saves only user_token in modal', async () => {
    const page = await import('../../app/frontend/scripts/pages/account-tokens.js')
    const container = document.getElementById('page-root')

    await page.mount(container)

    expect(container.textContent).toContain('default')
    expect(container.textContent).not.toContain('backup')

    document.querySelector('[data-account-provider-token-configure]').click()
    expect(document.querySelector('#accountProviderTokenForm input[name="user_token"]')).not.toBeNull()
    expect(document.querySelector('#accountProviderTokenForm input[name="base_url"]')).toBeNull()

    document.querySelector('#accountProviderTokenForm input[name="user_token"]').value = 'user-secret-token'
    document.getElementById('accountProviderTokenForm').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    await new Promise(resolve => setTimeout(resolve, 0))

    expect(userProviderPayloads).toEqual([
      { provider_type: 'smartcmp', instance_name: 'default', config: { user_token: 'user-secret-token' } }
    ])
    await page.unmount()
  })

  test('creates an API access token and displays plaintext once', async () => {
    const page = await import('../../app/frontend/scripts/pages/account-tokens.js')
    await page.mount(document.getElementById('page-root'))

    document.getElementById('accountAccessTokenName').value = 'Automation client'
    document.getElementById('accountAccessTokenCreateForm').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    await new Promise(resolve => setTimeout(resolve, 0))

    expect(accessTokenPayloads).toEqual([{ name: 'Automation client' }])
    expect(document.getElementById('accountAccessTokenPlaintext').textContent).toBe('ac_pat_v1_one_time_plaintext')
    await page.unmount()
  })

  test('hides API access tokens card for api_token sessions without fetching', async () => {
    currentAuthUser = { username: 'bot', is_active: true, auth_type: 'api_token' }
    const page = await import('../../app/frontend/scripts/pages/account-tokens.js')
    await page.mount(document.getElementById('page-root'))

    expect(document.getElementById('accountAccessTokenCard').classList.contains('hidden')).toBe(true)
    expect(global.fetch.mock.calls.some(([url]) => String(url) === '/api/access-tokens')).toBe(false)
    await page.unmount()
  })
})
