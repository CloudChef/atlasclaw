/*
 *  Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.
 */

/**
 * app.js - SPA Application Shell
 *
 * Central application initialization for the SPA.
 * Handles auth, i18n, layout rendering, and router setup.
 */

import { createRouter } from './router.js?v=55'
import { installAuthFetchInterceptor, checkAuth } from './auth.js'
import { loadConfig, stripBasePath, buildAppUrl } from './config.js'
import { initI18n, updatePageTranslations, updateContainerTranslations } from './i18n.js'
import { renderSidebar, updateSidebarActive } from './components/sidebar.js'
import { setupProviderNav } from './components/provider-nav.js'
import { renderHeader, updateHeaderTitle, updateHeaderTitleText } from './components/header.js'
import { showToast } from './components/toast.js'
import { getAgentInfo } from './api-client.js?v=33'
import { parseEmbedSurface, applySurfaceClasses } from './embed/surface.js?v=32'
import { initializeIntegrationChatSession, startNewSession } from './session-manager.js?v=36'
import {
  canAccessChannelManagement,
  canAccessModelManagement,
  canAccessRoleManagement,
  canAccessUserManagement,
  canAccessProviderManagement
} from './permissions.js'

const SCRIPT_VERSION = '62'

/**
 * Route table - lazy loaded page modules
 * Each route has:
 * - path: URL path pattern
 * - loader: Dynamic import function for page module
 * - auth: Whether auth is required (always true for non-login pages)
 * - accessCheck: Optional permission guard evaluated before navigation
 * - title: i18n key for page title
 */
const routes = [
  {
    path: '/',
    loader: () => import(`./pages/chat.js?v=${SCRIPT_VERSION}`),
    auth: true,
    title: 'app.title'
  },
  {
    path: '/channels',
    loader: () => import(`./pages/channels.js?v=${SCRIPT_VERSION}`),
    auth: true,
    accessCheck: canAccessChannelManagement,
    accessDeniedMessage: 'Access denied. You do not have permission to manage channels.',
    title: 'channel.title'
  },
  {
    path: '/account',
    loader: () => import(`./pages/account-settings.js?v=${SCRIPT_VERSION}`),
    auth: true,
    title: 'account.title'
  },
  {
    path: '/account/tokens',
    loader: () => import(`./pages/account-tokens.js?v=${SCRIPT_VERSION}`),
    auth: true,
    title: 'nav.tokens'
  },
  {
    path: '/models',
    loader: () => import(`./pages/models.js?v=${SCRIPT_VERSION}`),
    auth: true,
    accessCheck: canAccessModelManagement,
    accessDeniedMessage: 'Access denied. You do not have permission to manage models.',
    title: 'model.pageTitle'
  },
  {
    path: '/admin/providers',
    loader: () => import(`./pages/provider-management.js?v=${SCRIPT_VERSION}`),
    auth: true,
    accessCheck: canAccessProviderManagement,
    accessDeniedMessage: 'Access denied. You do not have permission to view Provider Management.',
    title: 'providerManagement.title'
  },
  {
    path: '/ext/:providerType/:navId',
    loader: () => import(`./pages/provider-extension.js?v=${SCRIPT_VERSION}`),
    auth: true,
    title: 'ext.title'
  },
  {
    path: '/admin/users',
    loader: () => import(`./pages/admin-users.js?v=${SCRIPT_VERSION}`),
    auth: true,
    accessCheck: canAccessUserManagement,
    accessDeniedMessage: 'Access denied. You do not have permission to manage users.',
    title: 'admin.title'
  },
  {
    path: '/admin/roles',
    loader: () => import('./pages/role-management.js'),
    auth: true,
    accessCheck: canAccessRoleManagement,
    accessDeniedMessage: 'Access denied. You do not have permission to manage roles.',
    title: 'roles.title'
  }
]

// Store auth info globally for components that need it
let currentAuthInfo = null
let currentAgentInfo = null
const ROUTE_STYLES = [
  { match: /^\/admin\/users\/?$/, id: 'admin-users-page-css', href: '/styles/admin-users.css' },
  { match: /^\/account(?:\/tokens)?\/?$/, id: 'account-settings-page-css', href: '/styles/account-settings.css' },
  { match: /^\/models\/?$/, id: 'models-page-css', href: `/styles/models.css?v=${SCRIPT_VERSION}` },
  { match: /^\/admin\/providers\/?$/, id: 'provider-management-page-css', href: '/styles/provider-management.css' }
]

/**
 * Get current authenticated user info
 * @returns {Object|null}
 */
export function getAuthInfo() {
  return currentAuthInfo
}

function renderEmbeddedAccessDenied(message) {
  const pageContent = document.getElementById('page-content')
  if (!pageContent) return
  const safeMessage = String(message || 'Access denied. You do not have permission to view this page.')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
  pageContent.innerHTML = `
    <div class="embed-access-denied" role="alert">
      <h2>Access Denied</h2>
      <p>${safeMessage}</p>
    </div>
  `
}

function enforceRouteAccess(route) {
  if (!route?.accessCheck) {
    return true
  }

  if (route.accessCheck(currentAuthInfo)) {
    return true
  }

  const deniedMessage = route.accessDeniedMessage || 'Access denied. You do not have permission to view this page.'
  if (isEmbeddedMode()) {
    renderEmbeddedAccessDenied(deniedMessage)
    return false
  }

  showToast(deniedMessage, 'error')

  if (window.__spaRouter) {
    setTimeout(() => {
      window.__spaRouter?.navigate('/', { replace: true })
    }, 0)
  } else {
    window.location.replace(buildAppUrl('/'))
  }

  return false
}

/**
 * Initialize the SPA application
 */
export async function initApp() {
  console.log('[App] Initializing SPA...')

  try {
    const embeddedMode = applyEmbeddedMode()

    // 1. Install auth fetch interceptor
    installAuthFetchInterceptor()

    // 2. Check auth (embedded surfaces strictly use host_cookie and show inline denied
    //    message instead of redirecting to /login.html, avoiding JWT-ignored login loops)
    const authInfo = await checkAuth({ redirect: !embeddedMode })
    if (!authInfo) {
      if (embeddedMode) {
        renderEmbeddedAccessDenied('Authentication required or access denied.')
      }
      return
    }
    currentAuthInfo = authInfo
    if (!window.__atlasclawProfileSyncBound) {
      document.addEventListener('atlasclaw:user-profile-updated', (event) => {
        currentAuthInfo = {
          ...(currentAuthInfo || {}),
          ...(event.detail || {})
        }
      })
      window.__atlasclawProfileSyncBound = true
    }

    // 3. Load runtime config
    await loadConfig()

    // 3.1 Bootstrap the integration-scoped Chat Active Session. Authentication
    // remains the existing shared Host Cookie and is not stored by this flow.
    await initializeEmbedIntegration()

    // 4. Initialize i18n (non-blocking)
    try {
      await initI18n()
    } catch (i18nError) {
      console.warn('[App] i18n initialization failed:', i18nError)
      // Continue without i18n
    }

    // 4.1 Load agent display metadata for chat UI shell
    try {
      currentAgentInfo = await getAgentInfo()
    } catch (agentInfoError) {
      console.warn('[App] Failed to load agent info:', agentInfoError)
      currentAgentInfo = null
    }

    // 5. Render layout (sidebar + header)
    const sidebarContainer = document.getElementById('sidebar')
    const headerContainer = document.getElementById('app-header')

    if (sidebarContainer) {
      renderSidebar(sidebarContainer, { authInfo })
      const providerNavContainer = document.getElementById('sidebar-provider-nav')
      if (providerNavContainer) {
        setupProviderNav(providerNavContainer, window.location.pathname)
      }
    }

    if (headerContainer) {
      renderHeader(headerContainer, { authInfo, embeddedMode })
      if (currentAgentInfo?.name) {
        updateHeaderTitleText(currentAgentInfo.name)
      }
    }

    updatePageTranslations()

    // 6. Setup global link interception for SPA navigation
    setupLinkInterception()

    // 7. Create and start router
    const router = createRouter(routes, {
      contentContainer: document.getElementById('page-content'),
      onBeforeRoute: (path, route) => {
        applyEmbeddedRouteMode(path, embeddedMode)
        if (!enforceRouteAccess(route)) {
          return false
        }

        ensureRouteStyle(path)
        updateSidebarActive(path)

        // Update header title
        if (path === '/' && currentAgentInfo?.name) {
          updateHeaderTitleText(currentAgentInfo.name)
        } else if (route && route.title) {
          updateHeaderTitle(route.title)
        }
      },
      onAfterRoute: () => {
        // Update translations for dynamically loaded content
        const pageContent = document.getElementById('page-content')
        if (pageContent) {
          updateContainerTranslations(pageContent)
        }
        const providerNav = document.getElementById('sidebar-provider-nav')
        if (providerNav) {
          setupProviderNav(providerNav, window.location.pathname)
        }
      }
    })

    // Expose router globally for components that need it
    window.__spaRouter = router

    router.start()

    console.log('[App] SPA initialized successfully')
  } catch (error) {
    console.error('[App] SPA initialization failed:', error)
  }
}

/**
 * Setup global link interception for SPA navigation
 * Intercepts clicks on internal links and uses router.navigate instead of full page reload
 */
function setupLinkInterception() {
  document.addEventListener('click', (e) => {
    const link = e.target.closest('a[href]')
    if (!link) return

    const href = link.getAttribute('href')

    if (link.matches('[data-new-chat], .new-chat-btn')) {
      e.preventDefault()
      handleNewChatClick()
      return
    }

    // Skip navigation for:
    // - Empty or no href
    // - External links (http://, https://, //)
    // - New tab links (target="_blank")
    // - API endpoints
    // - Hash links
    // - Login page links
    // - Download links
    if (!href ||
        href.startsWith('http') ||
        href.startsWith('//') ||
        link.target === '_blank' ||
        href.startsWith('/api/') ||
        href.startsWith('#') ||
        href.includes('login') ||
        link.hasAttribute('download')) {
      return
    }

    e.preventDefault()
    window.__spaRouter?.navigate(href)
  })
}

async function handleNewChatClick() {
  try {
    const nextSessionKey = await startNewSession(true, { channel: 'web', chatType: 'dm' })
    if (stripBasePath(window.location.pathname) === '/') {
      const { activateChatSession } = await import(`./pages/chat.js?v=${SCRIPT_VERSION}`)
      if (await activateChatSession(nextSessionKey)) {
        return
      }
    }
    window.__spaRouter?.navigate('/', { replace: stripBasePath(window.location.pathname) === '/' })
  } catch (error) {
    console.error('[App] Failed to start new chat:', error)
  }
}

function applyEmbeddedMode() {
  const embeddedMode = isEmbeddedMode()
  const surface = parseEmbedSurface(window.location)
  window.__atlasclawEmbedSurface = surface
  window.__atlasclawEmbeddedMode = embeddedMode
  document.documentElement.classList.toggle('atlas-embedded-mode', embeddedMode)
  document.body.classList.toggle('atlas-embedded-mode', embeddedMode)
  applySurfaceClasses(surface, document.documentElement)
  applySurfaceClasses(surface, document.body)
  applyEmbeddedRouteMode(window.location.pathname, embeddedMode)
  return embeddedMode
}

async function initializeEmbedIntegration() {
  const surface = window.__atlasclawEmbedSurface
  if (!surface?.integrationMode) return
  try {
    const profile = await initializeIntegrationChatSession(surface)
    window.__atlasclawEmbedSurface = Object.freeze({
      ...surface,
      bootstrapValidated: !!profile,
      agentId: profile?.agent_id || null,
      sessionScope: profile?.session_scope || null
    })
  } catch (error) {
    // Preserve Chat availability but do not start Context messaging or trust a
    // scoped Chat Active Session when bootstrap rejects this integration.
    window.__atlasclawEmbedSurface = Object.freeze({
      ...surface,
      bootstrapValidated: false
    })
    console.warn('[App] Embed integration bootstrap failed:', error)
  }
}

function applyEmbeddedRouteMode(path, embeddedMode = isEmbeddedMode()) {
  const surface = window.__atlasclawEmbedSurface?.surface || null
  const chatEmbeddedMode = embeddedMode && surface !== 'config' && isChatEmbeddedPath(path)
  const configEmbeddedMode = embeddedMode && (surface === 'config' || isConfigEmbeddedPath(path))

  window.__atlasclawChatEmbeddedMode = chatEmbeddedMode
  window.__atlasclawConfigEmbeddedMode = configEmbeddedMode
  document.documentElement.classList.toggle('atlas-chat-embedded-mode', chatEmbeddedMode)
  document.body.classList.toggle('atlas-chat-embedded-mode', chatEmbeddedMode)
  document.documentElement.classList.toggle('atlas-config-embedded-mode', configEmbeddedMode)
  document.body.classList.toggle('atlas-config-embedded-mode', configEmbeddedMode)
}

function getLogicalPath(path) {
  const strippedPath = stripBasePath(String(path || window.location.pathname || '').split(/[?#]/, 1)[0] || '/')
  if (!strippedPath || strippedPath === '') {
    return '/'
  }
  return strippedPath === '/' ? '/' : strippedPath.replace(/\/$/, '')
}

function isChatEmbeddedPath(path) {
  return getLogicalPath(path) === '/'
}

function isConfigEmbeddedPath(path) {
  const logicalPath = getLogicalPath(path)
  const pageName = logicalPath === '/' ? '' : logicalPath.split('/').pop()
  return logicalPath === '/account/tokens' || pageName === 'models' || pageName === 'channels' || pageName === 'providers'
}

function isEmbeddedMode() {
  const params = new URLSearchParams(window.location.search)
  const explicitMode = params.get('embedded') || params.get('embed') || params.get('iframe')
  const normalizedMode = String(explicitMode || '').trim().toLowerCase()

  if (['1', 'true', 'yes'].includes(normalizedMode)) {
    return true
  }
  if (['0', 'false', 'no'].includes(normalizedMode)) {
    return false
  }

  try {
    return window.self !== window.top
  } catch (error) {
    return true
  }
}

/**
 * Get the router instance
 * @returns {Object|null}
 */
export function getRouter() {
  return window.__spaRouter || null
}

function ensureRouteStyle(path) {
  const logicalPath = stripBasePath(String(path || window.location.pathname || '').split(/[?#]/, 1)[0] || '/')
  const target = ROUTE_STYLES.find(({ match }) => match.test(logicalPath))

  // Remove account-settings stylesheet when leaving /account* so global modal/toggle rules do not leak.
  if (!target || target.id !== 'account-settings-page-css') {
    document.getElementById('account-settings-page-css')?.remove()
  }

  if (!target || document.getElementById(target.id)) {
    return
  }

  const cssLink = document.createElement('link')
  cssLink.rel = 'stylesheet'
  cssLink.href = buildAppUrl(target.href)
  cssLink.id = target.id
  document.head.appendChild(cssLink)
}

export default { initApp, getAuthInfo, getRouter }
