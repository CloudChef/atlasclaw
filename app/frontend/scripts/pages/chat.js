/*
 *  Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.
 */

/**
 * chat.js - Chat Page Module
 */

import { initSession, getSessionKey, setSessionKey, validateChatSessionCandidate } from '../session-manager.js?v=36'
import { initChat, activateSession, abortCurrentStream, getCurrentAgentInfo, focusChatInput, cancelChatInputFocusRetry } from '../chat-ui.js?v=53'
import { listSessions, deleteSession, getAgentModelStatus } from '../api-client.js?v=33'
import { buildAppUrl } from '../config.js'
import { translateIfExists } from '../i18n.js'
import { updateHeaderTitleText } from '../components/header.js?v=27'
import { restoreInputFocus } from '../dom-utils.js?v=27'
import { EmbedContextController } from '../embed/context-controller.js?v=53'

let chatElement = null
let mounted = false
let mountGeneration = 0
let currentSessionKey = null
let sessionsCache = []
let searchQuery = ''
let searchOpen = false
let pageContainer = null
let currentAgentName = 'AtlasClaw'
let pendingDeleteSessionKey = null
let embedContextController = null
let floatingToolbar = null
let conversationHasVisibleMessages = false
let sessionsLoadGeneration = 0
let modelReadinessState = { modelReady: true, canConfigureModels: false }
const activeRunCountsBySession = new Map()

const handleExternalChatSessionChange = (event) => {
  const nextKey = event.detail?.sessionKey
  if (!mounted || nextKey === currentSessionKey) return
  if (nextKey) {
    void switchActiveSession(nextKey)
    return
  }
  currentSessionKey = null
  embedContextController?.resetActionInteraction()
  void activateSession(null)
}

function getTranslatedText(key, fallback) {
  return translateIfExists(key) || fallback
}

function getNewChatLabel() {
  return getTranslatedText('app.newChat', 'New Chat')
}

function getSessionSearchPlaceholder() {
  return getTranslatedText('chat.session.searchPlaceholder', 'Search chats...')
}

function getWorkspaceLabel() {
  return getTranslatedText('chat.session.workspace', 'Workspace')
}

function getSearchActionLabel() {
  return getTranslatedText('chat.session.searchAction', 'Search')
}

function getDeleteSessionLabel() {
  return getTranslatedText('chat.session.deleteLabel', 'Delete')
}

function getConfirmDeleteLabel() {
  return getTranslatedText('dialog.confirm', 'Confirm')
}

function getConfirmDeleteActionLabel() {
  return `${getConfirmDeleteLabel()} ${getDeleteSessionLabel()}`
}

function buildSessionDraftTitle(messageText) {
  const cleaned = String(messageText || '')
    .replace(/\s+/g, ' ')
    .trim()
    .replace(/[,.!?，。！？；：]+$/g, '')

  if (!cleaned) return getNewChatLabel()
  return cleaned.length > 24 ? `${cleaned.slice(0, 23).trim()}...` : cleaned
}

export async function mount(container) {
  const generation = ++mountGeneration
  const isCurrent = () => generation === mountGeneration
  pageContainer = container
  conversationHasVisibleMessages = false
  modelReadinessState = { modelReady: true, canConfigureModels: false }
  activeRunCountsBySession.clear()
  const embedSurface = window.__atlasclawEmbedSurface
  const floatingEnabled = embedSurface?.surface === 'floating' && embedSurface?.bootstrapValidated === true
  const floatingExtension = floatingEnabled ? `
    <div class="embed-context-extension" aria-live="polite">
      <div id="embed-object-context-slot" hidden></div>
      <div id="embed-object-action-slot" hidden></div>
    </div>
  ` : ''

  container.innerHTML = `
    <div class="chat-page-shell">
      ${floatingExtension}
      <div class="chat-canvas-shell">
        <div id="chat-empty-state" class="chat-empty-state hidden">
          <div class="chat-empty-inner">
            <h1 class="chat-empty-title"></h1>
            <p class="chat-empty-copy"></p>
            <div id="chat-model-unconfigured" class="chat-model-unconfigured" hidden></div>
          </div>
        </div>
        <div class="chat-canvas-frame">
          <deep-chat
            id="chat"
            style="width: 100%; height: 100%; display: flex; flex-direction: column;"
            textMarkdown="true">
          </deep-chat>
        </div>
      </div>
    </div>
  `

  try {
    await initSession()
    if (!isCurrent()) return
    currentSessionKey = getSessionKey()
  } catch (error) {
    if (!isCurrent()) return
    console.error('[ChatPage] Failed to initialize session:', error)
    container.innerHTML = '<div class="error-message">Failed to initialize session.</div>'
    return
  }

  chatElement = container.querySelector('#chat')
  if (floatingEnabled) {
    floatingToolbar = document.createElement('div')
    floatingToolbar.className = 'floating-assistant-toolbar'
    floatingToolbar.setAttribute('aria-label', 'Floating assistant controls')
    floatingToolbar.innerHTML = `
      <button id="floating-close" class="floating-assistant-control floating-assistant-close" type="button" aria-label="Close" title="Close"><span aria-hidden="true">×</span></button>
    `
    const toolbarHost = document.querySelector('#app-header .chat-header-leading') ||
      container.querySelector('.chat-page-shell')
    toolbarHost?.appendChild(floatingToolbar)
    embedContextController = new EmbedContextController({
      surface: embedSurface,
      contextSlot: container.querySelector('#embed-object-context-slot'),
      actionSlot: container.querySelector('#embed-object-action-slot'),
      closeButton: floatingToolbar.querySelector('#floating-close')
    })
    embedContextController.start()
  }
  await initChat(chatElement, {
    isCurrent,
    onConversationStateChange: handleConversationStateChange,
    onUserTurnStarted: handleUserTurnStarted,
    onRunActivityChange: handleRunActivityChange,
    onRunCompleted: handleRunCompleted,
    onModelNotConfigured: () => { void refreshModelReadiness() },
    getTurnContext: () => embedContextController?.getTurnContext() || null
  })
  if (!isCurrent()) return

  currentAgentName = getCurrentAgentInfo()?.name || currentAgentName
  await Promise.all([loadSessions(), refreshModelReadiness()])
  if (!isCurrent()) return
  mounted = true
  window.addEventListener('atlasclaw:active-chat-session-changed', handleExternalChatSessionChange)
  if (modelReadinessState.modelReady) {
    focusChatInput()
  }
}

export async function unmount() {
  mountGeneration += 1
  window.removeEventListener('atlasclaw:active-chat-session-changed', handleExternalChatSessionChange)
  embedContextController?.destroy()
  embedContextController = null
  floatingToolbar?.remove()
  floatingToolbar = null
  cancelChatInputFocusRetry()
  abortCurrentStream({ unmount: true })
  const sidebarContent = document.getElementById('sidebar-dynamic-content')
  if (sidebarContent) sidebarContent.innerHTML = ''
  pageContainer = null
  chatElement = null
  currentSessionKey = null
  sessionsCache = []
  sessionsLoadGeneration += 1
  searchQuery = ''
  pendingDeleteSessionKey = null
  conversationHasVisibleMessages = false
  modelReadinessState = { modelReady: true, canConfigureModels: false }
  activeRunCountsBySession.clear()
  mounted = false
}

export async function activateChatSession(nextKey) {
  if (!mounted || !nextKey) return false
  if (!await switchActiveSession(nextKey)) return false
  focusChatInput()
  return true
}

function isUnusedEmptySession(session) {
  if (!session || typeof session !== 'object') return false
  const status = String(session.title_status || '').trim().toLowerCase()
  const title = String(session.title || '').trim()
  const messageCount = Number(session.message_count || 0)
  const totalTokens = Number(session.total_tokens || 0)
  return status === 'empty' && !title && messageCount <= 0 && totalTokens <= 0
}

function filterVisibleSessions(sessions) {
  if (!Array.isArray(sessions)) return []
  return sessions.filter((session) => (
    session?.session_key === currentSessionKey || !isUnusedEmptySession(session)
  ))
}

const STALE_EMPTY_SESSION_TTL_MS = 5 * 60 * 1000

function isStaleEmptyWebSession(session) {
  if (!session?.session_key || session.session_key === currentSessionKey) return false
  if (session.channel !== 'web' || !isUnusedEmptySession(session)) return false
  const timestamp = session.last_activity || session.created_at
  if (!timestamp) return false
  const ageMs = Date.now() - new Date(timestamp).getTime()
  return Number.isFinite(ageMs) && ageMs >= STALE_EMPTY_SESSION_TTL_MS
}

async function loadSessions() {
  const sidebarContent = document.getElementById('sidebar-dynamic-content')
  if (!sidebarContent) return
  const loadGeneration = ++sessionsLoadGeneration

  let nextSessions
  try {
    nextSessions = await listSessions()
  } catch (error) {
    console.error('[ChatPage] Failed to load sessions:', error)
    nextSessions = []
  }
  if (loadGeneration !== sessionsLoadGeneration) return

  const staleEmptyWebSessions = Array.isArray(nextSessions)
    ? nextSessions.filter(isStaleEmptyWebSession)
    : []

  sessionsCache = filterVisibleSessions(nextSessions)
  for (const stale of staleEmptyWebSessions) {
    void deleteSession(stale.session_key).catch(() => {})
  }
  pendingDeleteSessionKey = null
  ensureActiveSessionEntry()
  renderSidebarContent(sidebarContent)
  syncHeaderTitle()
}

function ensureActiveSessionEntry() {
  if (!currentSessionKey) return
  const exists = sessionsCache.some((session) => session.session_key === currentSessionKey)
  if (!exists) {
    sessionsCache.unshift({
      session_key: currentSessionKey,
      title: getNewChatLabel(),
      title_status: 'empty'
    })
  }
}

function renderSidebarContent(container) {
  if (!container) return
  const filtered = getFilteredSessions()
  if (pendingDeleteSessionKey && !filtered.some((session) => session.session_key === pendingDeleteSessionKey)) {
    pendingDeleteSessionKey = null
  }
  const itemsHtml = filtered.map((session) => {
    const isActive = session.session_key === currentSessionKey
    const isPendingDelete = session.session_key === pendingDeleteSessionKey
    const title = getSessionTitle(session)
    const activityLabel = getSessionActivityLabel(session)
    const actionLabel = isPendingDelete ? getConfirmDeleteActionLabel() : getDeleteSessionLabel()
    return `
      <div class="session-list-row${isActive ? ' active' : ''}${isPendingDelete ? ' delete-pending' : ''}">
        <button class="session-list-item" type="button" data-session-key="${escapeHtml(session.session_key)}">${escapeHtml(title)}</button>
        <button class="session-delete-btn" type="button" data-delete-session="${escapeHtml(session.session_key)}" aria-label="${escapeHtml(actionLabel)}">
          <span class="session-age" aria-hidden="true">${escapeHtml(activityLabel)}</span>
          <span class="session-delete-icon" aria-hidden="true">
            <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.15" stroke-linecap="round" stroke-linejoin="round">
              <path d="M3 6h18"></path>
              <path d="M8 6V4h8v2"></path>
              <path d="M19 6l-1 14H6L5 6"></path>
              <path d="M10 11v5"></path>
              <path d="M14 11v5"></path>
            </svg>
          </span>
          <span class="session-confirm-label">${escapeHtml(getConfirmDeleteLabel())}</span>
        </button>
      </div>
    `
  }).join('')

  container.innerHTML = `
    <div class="session-sidebar-shell">
      <div class="sidebar-workspace-head">
        <span>${escapeHtml(getWorkspaceLabel())}</span>
        <button type="button" id="session-search-toggle" class="sidebar-workspace-toggle"
                aria-label="${escapeHtml(getSearchActionLabel())}" aria-expanded="${searchOpen ? 'true' : 'false'}">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <circle cx="11" cy="11" r="7"></circle>
            <path d="m20 20-3.5-3.5"></path>
          </svg>
        </button>
      </div>
      ${searchOpen ? `
      <div class="session-search-shell">
        <input id="session-search-input" class="session-search-input" type="search" placeholder="${escapeHtml(getSessionSearchPlaceholder())}" value="${escapeHtml(searchQuery)}" />
      </div>` : ''}
      <div class="session-list">${itemsHtml}</div>
    </div>
  `

  const toggle = container.querySelector('#session-search-toggle')
  if (toggle) {
    toggle.addEventListener('click', () => {
      searchOpen = !searchOpen
      renderSidebarContent(container)
      if (searchOpen) {
        container.querySelector('#session-search-input')?.focus()
      }
    })
  }

  const input = container.querySelector('#session-search-input')
  if (input) {
    input.addEventListener('input', (event) => {
      const selectionStart = event.target.selectionStart
      const selectionEnd = event.target.selectionEnd
      searchQuery = event.target.value || ''
      pendingDeleteSessionKey = null
      renderSidebarContent(container)
      restoreInputFocus(container, '#session-search-input', selectionStart, selectionEnd)
    })
  }

  container.querySelectorAll('[data-session-key]').forEach((button) => {
    button.addEventListener('click', handleSessionClick)
  })
  container.querySelectorAll('[data-delete-session]').forEach((button) => {
    button.addEventListener('click', handleDeleteSessionClick)
  })
}

function getFilteredSessions() {
  const normalizedQuery = searchQuery.trim().toLowerCase()
  if (!normalizedQuery) return sessionsCache
  return sessionsCache.filter((session) => getSessionTitle(session).toLowerCase().includes(normalizedQuery))
}

function getSessionTitle(session) {
  return (session?.title || '').trim() || getNewChatLabel()
}

function getSessionActivityLabel(session) {
  const timestamp = session?.last_activity || session?.created_at
  if (!timestamp) return ''

  const activityDate = new Date(timestamp)
  const activityTime = activityDate.getTime()
  if (!Number.isFinite(activityTime)) return ''

  const diffMs = Math.max(0, Date.now() - activityTime)
  const hours = Math.floor(diffMs / (60 * 60 * 1000))
  if (hours < 24) return `${hours}h`

  const days = Math.floor(hours / 24)
  if (days < 7) return `${days}d`

  return `${Math.max(1, Math.floor(days / 7))}w`
}

async function handleSessionClick(event) {
  const nextKey = event.currentTarget.getAttribute('data-session-key')
  if (!nextKey) return
  if (nextKey === currentSessionKey) {
    if (pendingDeleteSessionKey) {
      pendingDeleteSessionKey = null
      renderSidebarContent(document.getElementById('sidebar-dynamic-content'))
    }
    return
  }

  pendingDeleteSessionKey = null
  if (await switchActiveSession(nextKey)) syncHeaderTitle()
}

async function switchActiveSession(nextKey) {
  const generation = mountGeneration
  const validatedKey = await validateChatSessionCandidate(nextKey)
  if (!validatedKey || generation !== mountGeneration) return false
  embedContextController?.resetActionInteraction()
  abortCurrentStream()
  pendingDeleteSessionKey = null
  setSessionKey(validatedKey)
  currentSessionKey = validatedKey
  sessionsCache = filterVisibleSessions(sessionsCache)
  await activateSession(validatedKey)
  if (generation !== mountGeneration || currentSessionKey !== validatedKey) return false
  ensureActiveSessionEntry()
  renderSidebarContent(document.getElementById('sidebar-dynamic-content'))
  return true
}

function handleUserTurnStarted({ sessionKey, messageText }) {
  currentSessionKey = sessionKey
  pendingDeleteSessionKey = null
  const draftTitle = buildSessionDraftTitle(messageText)
  upsertSession({ session_key: sessionKey, title: draftTitle, title_status: 'draft' })
  conversationHasVisibleMessages = true
  updateEmptyStateVisibility()
  renderSidebarContent(document.getElementById('sidebar-dynamic-content'))
  syncHeaderTitle()
}

function handleRunActivityChange({ sessionKey, activeCount }) {
  if (activeCount > 0) {
    activeRunCountsBySession.set(sessionKey, activeCount)
  } else {
    activeRunCountsBySession.delete(sessionKey)
  }
  if (sessionKey === currentSessionKey) {
    updateEmptyStateVisibility()
  }
}

async function handleRunCompleted() {
  await loadSessions()
}

function handleConversationStateChange({ hasMessages, agentInfo }) {
  const emptyState = pageContainer?.querySelector('#chat-empty-state')
  if (!emptyState) return

  currentAgentName = agentInfo?.name || currentAgentName
  conversationHasVisibleMessages = !!hasMessages
  const emptyTitle = emptyState.querySelector('.chat-empty-title')
  const emptyCopy = emptyState.querySelector('.chat-empty-copy')
  if (emptyTitle) {
    emptyTitle.textContent = currentAgentName
  }
  if (emptyCopy) {
    emptyCopy.textContent = agentInfo?.welcome_message || ''
  }

  updateEmptyStateVisibility()
  syncHeaderTitle(hasMessages)
}

async function refreshModelReadiness() {
  const generation = mountGeneration
  try {
    const status = await getAgentModelStatus()
    if (generation !== mountGeneration || !pageContainer) return
    if (status && status.model_ready === false) {
      modelReadinessState = {
        modelReady: false,
        canConfigureModels: status.can_configure_models === true
      }
    } else {
      modelReadinessState = {
        modelReady: true,
        canConfigureModels: status?.can_configure_models === true
      }
    }
  } catch (error) {
    if (generation !== mountGeneration) return
    console.warn('[ChatPage] Failed to query model readiness:', error)
    modelReadinessState = { modelReady: true, canConfigureModels: false }
  }
  renderModelUnconfiguredBanner()
  updateEmptyStateVisibility()
}

function renderModelUnconfiguredBanner() {
  const banner = pageContainer?.querySelector('#chat-model-unconfigured')
  if (!banner) return

  if (modelReadinessState.modelReady) {
    banner.hidden = true
    banner.innerHTML = ''
    if (chatElement) {
      chatElement.removeAttribute('data-model-unconfigured')
    }
    return
  }

  const title = getTranslatedText('chat.modelUnconfiguredTitle', 'No Active Model Configured')
  const description = modelReadinessState.canConfigureModels
    ? getTranslatedText(
        'chat.modelUnconfiguredAdminCopy',
        'Configure a model and API token in Model Management. Conversations become available immediately after saving.'
      )
    : getTranslatedText(
        'chat.modelUnconfiguredUserCopy',
        'No active model is configured yet. Please contact an administrator to configure a model and API token.'
      )
  const actionLabel = getTranslatedText('chat.configureModelNow', 'Configure Model & Token')
  const modelsHref = buildAppUrl('/models?setup=first')

  banner.innerHTML = `
    <div class="chat-model-unconfigured-card" role="status" aria-live="polite">
      <div class="chat-model-unconfigured-title">${escapeHtml(title)}</div>
      <p class="chat-model-unconfigured-desc">${escapeHtml(description)}</p>
      ${modelReadinessState.canConfigureModels ? `
        <a id="chat-goto-model-config" class="chat-model-setup-btn" href="${escapeHtml(modelsHref)}">${escapeHtml(actionLabel)}</a>
      ` : ''}
    </div>
  `
  banner.hidden = false
  if (chatElement) {
    chatElement.setAttribute('data-model-unconfigured', 'true')
  }

  const setupLink = banner.querySelector('#chat-goto-model-config')
  if (setupLink) {
    setupLink.addEventListener('click', (event) => {
      if (window.__spaRouter) {
        event.preventDefault()
        window.__spaRouter.navigate('/models?setup=first')
      }
    })
  }
}

function updateEmptyStateVisibility() {
  const emptyState = pageContainer?.querySelector('#chat-empty-state')
  if (!emptyState) return
  const hasActiveRun = (activeRunCountsBySession.get(currentSessionKey) || 0) > 0
  const isConversationEmpty = !conversationHasVisibleMessages && !hasActiveRun
  const isUnconfigured = !modelReadinessState.modelReady
  const showEmptyState = isConversationEmpty || isUnconfigured
  const bannerOnlyMode = !isConversationEmpty && isUnconfigured
  emptyState.classList.toggle('hidden', !showEmptyState)
  emptyState.classList.toggle('chat-empty-banner-only', bannerOnlyMode)
  pageContainer.classList.toggle('chat-empty-mode', isConversationEmpty)
  pageContainer.classList.toggle('chat-model-unconfigured-mode', isUnconfigured)
}

function syncHeaderTitle(hasMessages = true) {
  const active = sessionsCache.find((session) => session.session_key === currentSessionKey)
  const title = hasMessages && active ? getSessionTitle(active) : currentAgentName
  updateHeaderTitleText(title || currentAgentName)
}

function upsertSession(nextSession) {
  const idx = sessionsCache.findIndex((session) => session.session_key === nextSession.session_key)
  if (idx >= 0) {
    sessionsCache[idx] = { ...sessionsCache[idx], ...nextSession }
    return
  }
  sessionsCache.unshift(nextSession)
}

function buildDraftTitle(messageText) {
  const cleaned = String(messageText || '').replace(/\s+/g, ' ').trim().replace(/[,.!?，。！？；：]+$/g, '')
  if (!cleaned) return 'New Chat'
  return cleaned.length > 24 ? `${cleaned.slice(0, 23).trim()}…` : cleaned
}

async function handleDeleteSessionClick(event) {
  event.stopPropagation()
  const sessionKey = event.currentTarget.getAttribute('data-delete-session')
  if (!sessionKey) return

  if (pendingDeleteSessionKey === sessionKey) {
    await deleteCurrentSession(sessionKey)
    return
  }

  pendingDeleteSessionKey = sessionKey
  renderSidebarContent(document.getElementById('sidebar-dynamic-content'))
  document.querySelector(`[data-delete-session="${cssEscape(sessionKey)}"]`)?.focus()
}

async function deleteCurrentSession(sessionKey) {
  try {
    await deleteSession(sessionKey)
    sessionsCache = sessionsCache.filter((session) => session.session_key !== sessionKey)
    if (sessionKey === currentSessionKey) {
      let switched = false
      for (const nextSession of sessionsCache) {
        if (await switchActiveSession(nextSession.session_key)) {
          switched = true
          break
        }
      }
      if (!switched) {
        currentSessionKey = null
        embedContextController?.resetActionInteraction()
        setSessionKey(null)
        await activateSession(null)
      }
    }
    syncHeaderTitle()
  } catch (error) {
    console.error('[ChatPage] Failed to delete session:', error)
  } finally {
    pendingDeleteSessionKey = null
    renderSidebarContent(document.getElementById('sidebar-dynamic-content'))
  }
}

function cssEscape(value) {
  if (window.CSS?.escape) return window.CSS.escape(value)
  return String(value || '').replace(/["\\]/g, '\\$&')
}

function escapeHtml(text) {
  return String(text || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#039;')
}
