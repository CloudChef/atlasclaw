/*
 *  Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.
 */

beforeEach(() => {
  jest.resetModules()
  jest.spyOn(Date, 'now').mockReturnValue(new Date('2026-05-03T12:00:00Z').getTime())
  document.body.innerHTML = `
    <div id="sidebar-dynamic-content"></div>
    <div id="page-root"></div>
  `
  sessionStorage.clear()
  delete window.__atlasclawEmbedSurface
  global.fetch = jest.fn((url, options = {}) => {
    const target = String(url)
    if (target.endsWith('/api/sessions/threads')) {
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ session_key: 'session-a' })
      })
    }
    if (target.endsWith('/api/agent/info')) {
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({
          name: 'AtlasClaw Enterprise AI Assistant',
          welcome_message: 'Welcome'
        })
      })
    }
    if (target.endsWith('/api/sessions/session-a/history')) {
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({ messages: [] })
      })
    }
    if (target.endsWith('/api/sessions')) {
      if (options.method === 'POST') {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ session_key: 'session-a' })
        })
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve([
          {
            session_key: 'session-a',
            title: 'Query approvals',
            title_status: 'final',
            last_activity: '2026-05-03T06:00:00Z',
            created_at: '2026-05-03T06:00:00Z'
          },
          {
            session_key: 'session-b',
            title: 'Create virtual machine',
            title_status: 'final',
            last_activity: '2026-05-02T12:00:00Z',
            created_at: '2026-05-02T12:00:00Z'
          }
        ])
      })
    }
    return Promise.resolve({
      ok: true,
      json: () => Promise.resolve({})
    })
  })
})

afterEach(() => {
  jest.restoreAllMocks()
})

const sessionStorageMock = (() => {
  let store = {}
  return {
    getItem: jest.fn((key) => store[key] || null),
    setItem: jest.fn((key, value) => { store[key] = value }),
    removeItem: jest.fn((key) => { delete store[key] }),
    clear: jest.fn(() => { store = {} })
  }
})()

Object.defineProperty(global, 'sessionStorage', { value: sessionStorageMock })

describe('chat page', () => {
  test('menu keeps legacy Chat DOM while floating reuses one DeepChat with Context slots', async () => {
    window.__atlasclawEmbedSurface = Object.freeze({
      surface: 'menu',
      bootstrapValidated: true
    })
    const chatPage = await import('../../app/frontend/scripts/pages/chat.js')
    const container = document.getElementById('page-root')

    await chatPage.mount(container)

    expect(container.querySelector('deep-chat')).not.toBeNull()
    expect(container.querySelector('.embed-context-extension')).toBeNull()
    expect(container.querySelector('#embed-object-action-slot')).toBeNull()
    expect(container.querySelector('.floating-assistant-toolbar')).toBeNull()
    await chatPage.unmount()

    window.__atlasclawEmbedSurface = Object.freeze({
      surface: 'floating',
      hostOrigin: 'https://host.example',
      nonce: 'abcdefghijklmnopqrstuvwxyz123456',
      bootstrapValidated: true
    })
    await chatPage.mount(container)

    expect(container.querySelectorAll('deep-chat')).toHaveLength(1)
    expect(container.querySelector('#embed-object-context-slot').hidden).toBe(true)
    expect(container.querySelector('#embed-object-action-slot').hidden).toBe(true)
    expect(container.querySelector('#floating-open-full')).toBeNull()
    const closeButton = container.querySelector('#floating-close')
    expect(closeButton).not.toBeNull()
    expect(closeButton.getAttribute('aria-label')).toBe('Close')
    expect(closeButton.getAttribute('title')).toBe('Close')
    await chatPage.unmount()
  })

  test('mount reuses loaded i18n state for chat labels and inline delete confirmation', async () => {
    jest.resetModules()
    jest.spyOn(Date, 'now').mockReturnValue(new Date('2026-05-03T12:00:00Z').getTime())
    document.body.innerHTML = `
      <div id="sidebar-dynamic-content"></div>
      <div id="page-root"></div>
    `
    sessionStorage.clear()

    Object.defineProperty(window.navigator, 'language', {
      configurable: true,
      value: 'zh-CN'
    })

    global.fetch = jest.fn((url, options = {}) => {
      const target = String(url)

      if (target.includes('/locales/zh-CN.json')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({
            app: {
              newChat: '新建对话'
            },
            chat: {
              placeholder: '请输入问题...',
              session: {
                searchPlaceholder: '搜索对话...',
                deleteLabel: '删除对话'
              }
            },
            dialog: {
              confirmTitle: '确认操作',
              confirmMessage: '确定要继续吗？',
              cancel: '取消',
              confirm: '确认'
            }
          })
        })
      }

      if (target.endsWith('/api/sessions/threads')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ session_key: 'session-a' })
        })
      }
      if (target.endsWith('/api/agent/info')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({
            name: '企业助手',
            welcome_message: '欢迎使用'
          })
        })
      }
      if (target.endsWith('/api/sessions/session-a/history')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ messages: [] })
        })
      }
      if (target.endsWith('/api/sessions')) {
        if (options.method === 'POST') {
          return Promise.resolve({
            ok: true,
            json: () => Promise.resolve({ session_key: 'session-a' })
          })
        }
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve([
            {
              session_key: 'session-a',
              title: '',
              title_status: 'empty',
              last_activity: '2026-05-03T11:00:00Z',
              created_at: '2026-05-03T11:00:00Z'
            }
          ])
        })
      }

      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({})
      })
    })

    const i18n = await import('../../app/frontend/scripts/i18n.js')
    await i18n.initI18n()

    const chatPage = await import('../../app/frontend/scripts/pages/chat.js')
    const container = document.getElementById('page-root')

    await chatPage.mount(container)

    const sidebar = document.getElementById('sidebar-dynamic-content')
    sidebar.querySelector('#session-search-toggle').click()
    const searchInput = sidebar.querySelector('#session-search-input')
    const deleteButton = sidebar.querySelector('[data-delete-session="session-a"]')
    const chatElement = container.querySelector('#chat')

    expect(sidebar.textContent).toContain('新建对话')
    expect(searchInput.placeholder).toBe('搜索对话...')
    expect(deleteButton.getAttribute('aria-label')).toBe('删除对话')
    expect(chatElement.textInput.placeholder.text).toBe('请输入问题...')

    deleteButton.click()

    const confirmButton = sidebar.querySelector('.session-list-row.delete-pending [data-delete-session="session-a"]')
    expect(container.querySelector('#confirmDialog')).toBeNull()
    expect(confirmButton.getAttribute('aria-label')).toBe('确认 删除对话')
    expect(confirmButton.querySelector('.session-confirm-label').textContent).toBe('确认')
  })

  test('empty active session is reused when starting a new chat', async () => {
    jest.resetModules()
    document.body.innerHTML = `
      <div id="sidebar-dynamic-content"></div>
      <div id="page-root"></div>
    `
    sessionStorage.clear()

    global.fetch = jest.fn((url, options = {}) => {
      const target = String(url)
      if (target.endsWith('/api/sessions/threads')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ session_key: 'session-a' })
        })
      }
      if (target.endsWith('/api/agent/info')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({
            name: 'AtlasClaw Enterprise AI Assistant',
            welcome_message: 'Welcome'
          })
        })
      }
      if (target.endsWith('/api/sessions/session-a/history')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ messages: [] })
        })
      }
      if (target.endsWith('/api/sessions')) {
        if (options.method === 'POST') {
          return Promise.resolve({
            ok: true,
            json: () => Promise.resolve({ session_key: 'session-a' })
          })
        }
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve([
            {
              session_key: 'session-a',
              title: '',
              title_status: 'empty',
              last_activity: '2026-05-03T11:00:00Z',
              created_at: '2026-05-03T11:00:00Z'
            }
          ])
        })
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({})
      })
    })

    const chatPage = await import('../../app/frontend/scripts/pages/chat.js')
    const { startNewSession } = await import('../../app/frontend/scripts/session-manager.js')
    const container = document.getElementById('page-root')

    await chatPage.mount(container)
    global.fetch.mockClear()

    const nextSessionKey = await startNewSession()

    expect(nextSessionKey).toBe('session-a')
    expect(global.fetch).not.toHaveBeenCalled()
  })

  test('mount renders searchable session titles without date grouping', async () => {
    const chatPage = await import('../../app/frontend/scripts/pages/chat.js')
    const container = document.getElementById('page-root')

    await chatPage.mount(container)

    const sidebar = document.getElementById('sidebar-dynamic-content')
    expect(sidebar.textContent).toContain('Query approvals')
    expect(sidebar.textContent).toContain('Create virtual machine')
    expect(sidebar.textContent).not.toContain('Today')

    const searchInput = sidebar.querySelector('#session-search-toggle')
    searchInput.click()
    const searchField = sidebar.querySelector('#session-search-input')
    searchField.focus()
    searchField.value = 'approvals'
    searchField.setSelectionRange(searchField.value.length, searchField.value.length)
    searchField.dispatchEvent(new Event('input'))

    expect(sidebar.textContent).toContain('Query approvals')
    expect(sidebar.textContent).not.toContain('Create virtual machine')
    const refreshedSearchInput = sidebar.querySelector('#session-search-input')
    expect(document.activeElement).toBe(refreshedSearchInput)
    expect(refreshedSearchInput.value).toBe('approvals')
    expect(refreshedSearchInput.selectionStart).toBe('approvals'.length)
  })

  test('mount renders compact h d w session activity labels', async () => {
    global.fetch = jest.fn((url, options = {}) => {
      const target = String(url)
      if (target.endsWith('/api/sessions/threads')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ session_key: 'session-a' })
        })
      }
      if (target.endsWith('/api/agent/info')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({
            name: 'AtlasClaw Enterprise AI Assistant',
            welcome_message: 'Welcome'
          })
        })
      }
      if (target.endsWith('/api/sessions/session-a/history')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ messages: [] })
        })
      }
      if (target.endsWith('/api/sessions')) {
        if (options.method === 'POST') {
          return Promise.resolve({
            ok: true,
            json: () => Promise.resolve({ session_key: 'session-a' })
          })
        }
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve([
            {
              session_key: 'session-a',
              title: 'Recent activity',
              title_status: 'final',
              last_activity: '2026-05-03T06:00:00Z',
              created_at: '2026-05-03T06:00:00Z'
            },
            {
              session_key: 'session-b',
              title: 'Daily activity',
              title_status: 'final',
              last_activity: '2026-05-01T12:00:00Z',
              created_at: '2026-05-01T12:00:00Z'
            },
            {
              session_key: 'session-c',
              title: 'Weekly activity',
              title_status: 'final',
              last_activity: '2026-04-19T12:00:00Z',
              created_at: '2026-04-19T12:00:00Z'
            }
          ])
        })
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({})
      })
    })

    const chatPage = await import('../../app/frontend/scripts/pages/chat.js')
    const container = document.getElementById('page-root')

    await chatPage.mount(container)

    const sidebar = document.getElementById('sidebar-dynamic-content')
    expect(sidebar.querySelector('[data-delete-session="session-a"] .session-age').textContent).toBe('6h')
    expect(sidebar.querySelector('[data-delete-session="session-b"] .session-age').textContent).toBe('2d')
    expect(sidebar.querySelector('[data-delete-session="session-c"] .session-age').textContent).toBe('2w')
  })

  test('delete session requires inline confirmation before calling the API', async () => {
    const chatPage = await import('../../app/frontend/scripts/pages/chat.js')
    const container = document.getElementById('page-root')

    await chatPage.mount(container)
    global.fetch.mockClear()

    const sidebar = document.getElementById('sidebar-dynamic-content')
    const firstDeleteButton = sidebar.querySelector('[data-delete-session="session-b"]')

    firstDeleteButton.click()

    expect(sidebar.querySelector('.session-list-row.delete-pending [data-delete-session="session-b"]')).not.toBeNull()
    expect(global.fetch).not.toHaveBeenCalledWith(
      expect.stringContaining('/api/sessions/session-b'),
      expect.objectContaining({ method: 'DELETE' })
    )

    sidebar.querySelector('[data-delete-session="session-b"]').click()
    await new Promise((resolve) => setTimeout(resolve, 0))

    expect(global.fetch).toHaveBeenCalledWith(
      expect.stringContaining('/api/sessions/session-b'),
      expect.objectContaining({ method: 'DELETE' })
    )
    expect(sidebar.querySelector('[data-session-key="session-b"]')).toBeNull()
  })

  test('deleting the last session clears a pending floating action interaction', async () => {
    window.__atlasclawEmbedSurface = Object.freeze({
      surface: 'floating',
      hostOrigin: 'https://host.example',
      nonce: 'abcdefghijklmnopqrstuvwxyz123456',
      bootstrapValidated: true
    })

    const chatPage = await import('../../app/frontend/scripts/pages/chat.js')
    const container = document.getElementById('page-root')
    await chatPage.mount(container)

    const actionSlot = container.querySelector('#embed-object-action-slot')
    const staleConfirmation = document.createElement('div')
    staleConfirmation.className = 'object-action-confirmation-card'
    actionSlot.appendChild(staleConfirmation)
    actionSlot.hidden = false

    const sidebar = document.getElementById('sidebar-dynamic-content')
    const confirmDelete = async (sessionKey) => {
      sidebar.querySelector(`[data-delete-session="${sessionKey}"]`).click()
      sidebar.querySelector(`[data-delete-session="${sessionKey}"]`).click()
      await new Promise((resolve) => setTimeout(resolve, 0))
    }

    await confirmDelete('session-b')
    expect(staleConfirmation.isConnected).toBe(true)

    await confirmDelete('session-a')

    expect(global.fetch).toHaveBeenCalledWith(
      expect.stringContaining('/api/sessions/session-a'),
      expect.objectContaining({ method: 'DELETE' })
    )
    expect(staleConfirmation.isConnected).toBe(false)
  })

  test('activateChatSession switches the mounted chat page to a fresh empty session', async () => {
    const chatPage = await import('../../app/frontend/scripts/pages/chat.js')
    const container = document.getElementById('page-root')

    await chatPage.mount(container)

    const activated = await chatPage.activateChatSession('session-c')

    expect(activated).toBe(true)
    expect(sessionStorage.getItem('atlasclaw_session_key')).toBe('session-c')

    const sidebar = document.getElementById('sidebar-dynamic-content')
    const activeButton = sidebar.querySelector('.session-list-row.active [data-session-key="session-c"]')
    expect(activeButton).not.toBeNull()
    expect(activeButton.textContent).toBe('New Chat')
  })

  test('activateChatSession focuses the chat input after new chat activation', async () => {
    jest.resetModules()

    const focusChatInput = jest.fn()
    const cancelChatInputFocusRetry = jest.fn()
    jest.unstable_mockModule('../../app/frontend/scripts/chat-ui.js', () => ({
      initChat: jest.fn(async () => {}),
      activateSession: jest.fn(async () => false),
      abortCurrentStream: jest.fn(),
      getCurrentAgentInfo: jest.fn(() => ({ name: 'AtlasClaw Enterprise AI Assistant' })),
      focusChatInput,
      cancelChatInputFocusRetry,
      renderContextObjectActions: jest.fn()
    }))

    const chatPage = await import('../../app/frontend/scripts/pages/chat.js')
    const container = document.getElementById('page-root')

    await chatPage.mount(container)
    focusChatInput.mockClear()

    const activated = await chatPage.activateChatSession('session-c')

    expect(activated).toBe(true)
    expect(focusChatInput).toHaveBeenCalledTimes(1)

    await chatPage.unmount()
    expect(cancelChatInputFocusRetry).toHaveBeenCalledTimes(1)
  })

  test('activateChatSession reports a rejected scoped session without changing focus', async () => {
    const chatPage = await import('../../app/frontend/scripts/pages/chat.js')
    const sessionManager = await import('../../app/frontend/scripts/session-manager.js?v=36')
    const container = document.getElementById('page-root')
    await chatPage.mount(container)

    global.fetch
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({ agent_id: 'main', session_scope: 'tenant-scope', active_session_key: null })
      })
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({ agent_id: 'main', session_scope: 'tenant-scope', active_session_key: null })
      })
    await sessionManager.initializeIntegrationChatSession({
      integrationMode: true,
      surface: 'menu'
    })

    await expect(chatPage.activateChatSession('out-of-scope-session')).resolves.toBe(false)
    expect(sessionManager.getSessionKey()).toBeNull()
  })

  test('empty state follows visible messages and current-session run activity', async () => {
    jest.resetModules()

    let capturedCallbacks = null
    jest.unstable_mockModule('../../app/frontend/scripts/chat-ui.js', () => ({
      initChat: jest.fn(async (_element, callbacks = {}) => {
        capturedCallbacks = callbacks
      }),
      activateSession: jest.fn(async () => false),
      refreshActiveSessionHistory: jest.fn(async () => false),
      abortCurrentStream: jest.fn(),
      getCurrentAgentInfo: jest.fn(() => ({ name: 'AtlasClaw Enterprise AI Assistant' })),
      focusChatInput: jest.fn(),
      cancelChatInputFocusRetry: jest.fn(),
      renderContextObjectActions: jest.fn()
    }))

    const chatPage = await import('../../app/frontend/scripts/pages/chat.js')
    const container = document.getElementById('page-root')

    await chatPage.mount(container)

    capturedCallbacks.onConversationStateChange({
      hasMessages: false,
      agentInfo: {
        name: 'AtlasClaw Enterprise AI Assistant',
        welcome_message: 'Welcome'
      }
    })

    const emptyState = container.querySelector('#chat-empty-state')
    expect(emptyState.classList.contains('hidden')).toBe(false)

    capturedCallbacks.onRunActivityChange({
      sessionKey: 'session-a',
      active: true,
      activeCount: 1
    })
    expect(emptyState.classList.contains('hidden')).toBe(true)

    capturedCallbacks.onRunActivityChange({
      sessionKey: 'session-a',
      active: false,
      activeCount: 0
    })
    expect(emptyState.classList.contains('hidden')).toBe(false)

    capturedCallbacks.onRunActivityChange({
      sessionKey: 'session-b',
      active: true,
      activeCount: 1
    })
    expect(emptyState.classList.contains('hidden')).toBe(false)

    capturedCallbacks.onUserTurnStarted({
      sessionKey: 'session-a',
      messageText: '你好'
    })

    expect(emptyState.classList.contains('hidden')).toBe(true)
    expect(container.classList.contains('chat-empty-mode')).toBe(false)

    capturedCallbacks.onRunActivityChange({
      sessionKey: 'session-a',
      active: false,
      activeCount: 0
    })
    expect(emptyState.classList.contains('hidden')).toBe(true)

    capturedCallbacks.onConversationStateChange({
      hasMessages: false,
      agentInfo: {
        name: 'AtlasClaw Enterprise AI Assistant',
        welcome_message: 'Welcome'
      }
    })
    expect(emptyState.classList.contains('hidden')).toBe(false)
  })

  test('completion refresh ignores an older session-list response that finishes last', async () => {
    jest.resetModules()

    let capturedCallbacks = null
    jest.unstable_mockModule('../../app/frontend/scripts/chat-ui.js', () => ({
      initChat: jest.fn(async (_element, callbacks = {}) => {
        capturedCallbacks = callbacks
      }),
      activateSession: jest.fn(async () => false),
      abortCurrentStream: jest.fn(),
      getCurrentAgentInfo: jest.fn(() => ({ name: 'AtlasClaw Enterprise AI Assistant' })),
      focusChatInput: jest.fn(),
      cancelChatInputFocusRetry: jest.fn(),
      renderContextObjectActions: jest.fn()
    }))

    const pendingSessionLists = []
    global.fetch = jest.fn((url, options = {}) => {
      const target = String(url)
      if (target.endsWith('/api/sessions/threads')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ session_key: 'session-a' })
        })
      }
      if (target.endsWith('/api/sessions') && options.method !== 'POST') {
        if (pendingSessionLists.length === 0) {
          pendingSessionLists.push(null)
          return Promise.resolve({
            ok: true,
            json: () => Promise.resolve([{
              session_key: 'session-a',
              title: 'Initial title',
              title_status: 'final'
            }])
          })
        }
        let resolveList
        const listPromise = new Promise((resolve) => {
          resolveList = resolve
        })
        pendingSessionLists.push(resolveList)
        return Promise.resolve({
          ok: true,
          json: () => listPromise
        })
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({})
      })
    })

    const chatPage = await import('../../app/frontend/scripts/pages/chat.js')
    const container = document.getElementById('page-root')
    await chatPage.mount(container)

    const olderRefresh = capturedCallbacks.onRunCompleted()
    await Promise.resolve()
    const newerRefresh = capturedCallbacks.onRunCompleted()
    await Promise.resolve()

    pendingSessionLists[2]([{
      session_key: 'session-a',
      title: 'Newest title',
      title_status: 'final'
    }])
    await newerRefresh
    expect(document.getElementById('sidebar-dynamic-content').textContent).toContain('Newest title')

    pendingSessionLists[1]([{
      session_key: 'session-a',
      title: 'Stale title',
      title_status: 'final'
    }])
    await olderRefresh
    const sidebarText = document.getElementById('sidebar-dynamic-content').textContent
    expect(sidebarText).toContain('Newest title')
    expect(sidebarText).not.toContain('Stale title')
  })

  test('renders actionable model setup CTA for admins and contact prompt for regular users when unconfigured', async () => {
    let canConfigure = true
    const navigateMock = jest.fn()
    window.__spaRouter = { navigate: navigateMock }

    const originalFetch = global.fetch
    global.fetch = jest.fn((url, options = {}) => {
      const target = String(url)
      if (target.endsWith('/api/agent/model-status')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({
            model_ready: false,
            active_model_count: 0,
            can_configure_models: canConfigure
          })
        })
      }
      return originalFetch(url, options)
    })

    const chatPage = await import('../../app/frontend/scripts/pages/chat.js')
    const container = document.getElementById('page-root')
    await chatPage.mount(container)

    const banner = container.querySelector('#chat-model-unconfigured')
    expect(banner.hidden).toBe(false)
    const setupLink = container.querySelector('#chat-goto-model-config')
    expect(setupLink).not.toBeNull()
    setupLink.click()
    expect(navigateMock).toHaveBeenCalledWith('/models?setup=first')
    await chatPage.unmount()

    canConfigure = false
    await chatPage.mount(container)
    const userBanner = container.querySelector('#chat-model-unconfigured')
    expect(userBanner.hidden).toBe(false)
    expect(userBanner.textContent).toContain('administrator')
    expect(container.querySelector('#chat-goto-model-config')).toBeNull()
    await chatPage.unmount()
    delete window.__spaRouter
  })

  test('switches unconfigured notice to non-overlay banner mode when conversation has visible messages', async () => {
    jest.resetModules()

    let localCallbacks = null
    jest.unstable_mockModule('../../app/frontend/scripts/chat-ui.js', () => ({
      initChat: jest.fn(async (_element, callbacks = {}) => {
        localCallbacks = callbacks
      }),
      activateSession: jest.fn(async () => false),
      abortCurrentStream: jest.fn(),
      getCurrentAgentInfo: jest.fn(() => ({ name: 'AtlasClaw Enterprise AI Assistant' })),
      focusChatInput: jest.fn(),
      cancelChatInputFocusRetry: jest.fn(),
      renderContextObjectActions: jest.fn()
    }))

    const originalFetch = global.fetch
    global.fetch = jest.fn((url, options = {}) => {
      const target = String(url)
      if (target.endsWith('/api/agent/model-status')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({
            model_ready: false,
            active_model_count: 0,
            can_configure_models: true
          })
        })
      }
      return originalFetch(url, options)
    })

    const chatPage = await import('../../app/frontend/scripts/pages/chat.js')
    const container = document.getElementById('page-root')
    await chatPage.mount(container)

    const emptyState = container.querySelector('#chat-empty-state')
    expect(emptyState.classList.contains('hidden')).toBe(false)
    expect(emptyState.classList.contains('chat-empty-banner-only')).toBe(false)

    localCallbacks.onConversationStateChange({ hasMessages: true })
    expect(emptyState.classList.contains('hidden')).toBe(false)
    expect(emptyState.classList.contains('chat-empty-banner-only')).toBe(true)
    expect(container.classList.contains('chat-empty-mode')).toBe(false)

    await chatPage.unmount()
  })

  test('hides and prunes stale inactive empty web sessions while keeping active draft and real conversations', async () => {
    const deletedKeys = []
    global.fetch = jest.fn((url, options = {}) => {
      const target = String(url)
      if (target.endsWith('/api/sessions/threads')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ session_key: 'session-active-empty' })
        })
      }
      if (target.endsWith('/api/agent/info')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({
            name: 'AtlasClaw Enterprise AI Assistant',
            welcome_message: 'Welcome'
          })
        })
      }
      if (target.includes('/api/sessions/') && options.method === 'DELETE') {
        deletedKeys.push(decodeURIComponent(target.split('/api/sessions/')[1]))
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ status: 'deleted' })
        })
      }
      if (target.endsWith('/history')) {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve({ messages: [] })
        })
      }
      if (target.endsWith('/api/sessions') && options.method !== 'POST') {
        return Promise.resolve({
          ok: true,
          json: () => Promise.resolve([
            {
              session_key: 'session-active-empty',
              channel: 'web',
              title: '',
              title_status: 'empty',
              message_count: 0,
              total_tokens: 0,
              last_activity: '2026-05-03T12:00:00Z',
              created_at: '2026-05-03T12:00:00Z'
            },
            {
              session_key: 'session-other-tab-recent-empty',
              channel: 'web',
              title: '',
              title_status: 'empty',
              message_count: 0,
              total_tokens: 0,
              last_activity: '2026-05-03T11:59:00Z',
              created_at: '2026-05-03T11:59:00Z'
            },
            {
              session_key: 'session-stale-empty-1',
              channel: 'web',
              title: '',
              title_status: 'empty',
              message_count: 0,
              total_tokens: 0,
              last_activity: '2026-05-02T23:00:00Z',
              created_at: '2026-05-02T23:00:00Z'
            },
            {
              session_key: 'session-stale-empty-2',
              channel: 'web',
              title: '',
              title_status: 'empty',
              message_count: 0,
              total_tokens: 0,
              last_activity: '2026-05-01T10:00:00Z',
              created_at: '2026-05-01T10:00:00Z'
            },
            {
              session_key: 'session-real-chat',
              channel: 'web',
              title: '你好',
              title_status: 'final',
              message_count: 2,
              total_tokens: 48,
              last_activity: '2026-04-20T10:00:00Z',
              created_at: '2026-04-20T10:00:00Z'
            }
          ])
        })
      }
      return Promise.resolve({
        ok: true,
        json: () => Promise.resolve({})
      })
    })

    const chatPage = await import('../../app/frontend/scripts/pages/chat.js')
    const container = document.getElementById('page-root')
    await chatPage.mount(container)

    const sidebar = document.getElementById('sidebar-dynamic-content')
    const sessionButtons = [...sidebar.querySelectorAll('[data-session-key]')].map(
      (btn) => btn.getAttribute('data-session-key')
    )
    expect(sessionButtons).toEqual(['session-active-empty', 'session-real-chat'])
    expect(deletedKeys).toEqual(['session-stale-empty-1', 'session-stale-empty-2'])

    await chatPage.unmount()
  })
})
