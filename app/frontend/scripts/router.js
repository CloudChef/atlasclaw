/*
 *  Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.
 */

/**
 * router.js - SPA Router based on History API
 *
 * API:
 * createRouter(routes, options) → { navigate, start, getCurrentPath }
 *
 * Route definition:
 * { path: '/models', loader: () => import('./pages/models.js'), auth: true, title: 'model.title' }
 *
 * Features:
 * - pushState / popstate based navigation
 * - Exact path matching + parameter matching (e.g. /admin/users/:id)
 * - Navigation guards (auth check before route change)
 * - Dynamic import() for lazy loading page modules
 * - Page module lifecycle: mount(container) / unmount()
 */

import { buildAppUrl, stripBasePath } from './config.js'

/**
 * Parse route path pattern to regex and extract param names
 * @param {string} pattern - Route pattern (e.g., '/users/:id')
 * @returns {{ regex: RegExp, paramNames: string[] }}
 */
function parseRoutePath(pattern) {
  const paramNames = []
  const regexStr = pattern
    .replace(/\//g, '\\/')
    .replace(/:(\w+)/g, (_, name) => {
      paramNames.push(name)
      return '([^/]+)'
    })
  return {
    regex: new RegExp(`^${regexStr}$`),
    paramNames
  }
}

/**
 * Match a path against a route pattern
 * @param {string} path - Current URL path
 * @param {string} pattern - Route pattern
 * @returns {{ matched: boolean, params: Record<string, string> }}
 */
function matchRoute(path, pattern) {
  const { regex, paramNames } = parseRoutePath(pattern)
  const match = path.match(regex)

  if (!match) {
    return { matched: false, params: {} }
  }

  const params = {}
  paramNames.forEach((name, index) => {
    params[name] = match[index + 1]
  })

  return { matched: true, params }
}

/**
 * Create SPA router instance
 * @param {Array<{path: string, loader: Function, auth?: boolean, title?: string}>} routes - Route definitions
 * @param {Object} options - Router options
 * @param {HTMLElement} options.contentContainer - Container for page content
 * @param {Function} [options.onBeforeRoute] - Called before route change with (path, route); return false to cancel
 * @param {Function} [options.onAfterRoute] - Called after route change with (path, route)
 * @returns {{ navigate: Function, start: Function, getCurrentPath: Function }}
 */
export function createRouter(routes, options = {}) {
  const { contentContainer, onBeforeRoute, onAfterRoute } = options

  // Current mounted page module (with unmount method)
  let currentPage = null
  let currentPath = ''
  let navigationId = 0
  let activeNavigation = 0
  let unmounting = null

  function normalizeRoutePath(path) {
    const strippedPath = stripBasePath(String(path || '/').split(/[?#]/, 1)[0] || '/')
    if (!strippedPath || strippedPath === '') {
      return '/'
    }
    return strippedPath.startsWith('/') ? strippedPath : `/${strippedPath}`
  }

  function extractRouteSearch(path) {
    const raw = String(path || '')
    const queryIndex = raw.indexOf('?')
    if (queryIndex < 0) {
      return ''
    }
    const hashIndex = raw.indexOf('#', queryIndex)
    const search = hashIndex >= 0 ? raw.slice(queryIndex, hashIndex) : raw.slice(queryIndex)
    return search === '?' ? '' : search
  }

  /**
   * Find matching route for given path
   * @param {string} path - URL path to match
   * @returns {{ route: Object|null, params: Record<string, string> }}
   */
  function findRoute(path) {
    // Normalize path: remove trailing slash except for root
    const normalizedPath = path === '/' ? '/' : path.replace(/\/$/, '')

    for (const route of routes) {
      const { matched, params } = matchRoute(normalizedPath, route.path)
      if (matched) {
        return { route, params }
      }
    }
    return { route: null, params: {} }
  }

  /**
   * Load and mount a route
   * @param {string} path - URL path
   * @param {boolean} [addHistory=true] - Whether to push to history
   */
  async function loadRoute(path, addHistory = true) {
    const normalizedPath = normalizeRoutePath(path)
    const searchPart = extractRouteSearch(path)
    const { route, params } = findRoute(normalizedPath)

    if (!route) {
      console.warn(`[Router] No route found for: ${normalizedPath}`)
      // Could render 404 page here
      return
    }

    const id = ++navigationId
    // Call before route hook
    if (onBeforeRoute) {
      try {
        const beforeResult = await onBeforeRoute(normalizedPath, route)
        if (beforeResult === false) {
          return
        }
      } catch (err) {
        console.error('[Router] onBeforeRoute error:', err)
      }
    }

    // A rejected navigation must not invalidate a pending, authorized page.
    if (id < activeNavigation) return
    activeNavigation = id
    const previousPage = currentPage
    currentPage = null
    if (typeof previousPage?.unmount === 'function') {
      unmounting = Promise.resolve().then(() => previousPage.unmount())
        .catch(err => console.error('[Router] Page unmount error:', err))
    }
    if (unmounting) {
      await unmounting
      if (id !== activeNavigation) return
      unmounting = null
    }

    currentPath = normalizedPath

    // A delayed mount may still write to its own node after the next navigation.
    const pageContainer = contentContainer && document.createElement('div')
    if (contentContainer) {
      pageContainer.style.display = 'contents'
      contentContainer.replaceChildren(pageContainer)
    }

    // Update browser history before mount so page modules see the target URL and query string
    const browserPath = buildAppUrl(normalizedPath)
    const browserUrl = `${browserPath}${searchPart}`
    const currentBrowserUrl = `${window.location.pathname}${window.location.search || ''}`
    if (addHistory && currentBrowserUrl !== browserUrl) {
      window.history.pushState({ path: normalizedPath }, '', browserUrl)
    }

    // Load page module via dynamic import
    try {
      const pageModule = await route.loader()
      if (id !== activeNavigation) return

      // Mount new page
      if (pageModule && typeof pageModule.mount === 'function') {
        currentPage = pageModule
        await pageModule.mount(pageContainer, { params, route, search: searchPart })
        if (id !== activeNavigation) return
      } else {
        console.warn('[Router] Page module missing mount function:', normalizedPath)
      }
    } catch (err) {
      if (id !== activeNavigation) return
      console.error('[Router] Failed to load page module:', err)
      if (contentContainer) {
        contentContainer.innerHTML = `<div class="error-message">Failed to load page</div>`
      }
    }

    // Call after route hook
    if (onAfterRoute) {
      try {
        onAfterRoute(normalizedPath, route)
      } catch (err) {
        console.error('[Router] onAfterRoute error:', err)
      }
    }
  }

  /**
   * Navigate to a path
   * @param {string} path - Target path
   * @param {{ replace?: boolean }} [options] - Navigation options
   */
  function navigate(path, { replace = false } = {}) {
    const normalizedPath = normalizeRoutePath(path)
    const searchPart = extractRouteSearch(path)
    if (replace) {
      window.history.replaceState({ path: normalizedPath }, '', `${buildAppUrl(normalizedPath)}${searchPart}`)
    }
    loadRoute(path, !replace)
  }

  /**
   * Handle popstate event (browser back/forward)
   * @param {PopStateEvent} event
   */
  function handlePopState(event) {
    const target = `${window.location.pathname}${window.location.search || ''}`
    loadRoute(target, false)
  }

  /**
   * Start router - listen to popstate and handle current URL
   */
  function start() {
    // Listen for browser navigation
    window.addEventListener('popstate', handlePopState)

    // Handle current URL on initial load
    const initialTarget = `${window.location.pathname}${window.location.search || ''}`
    loadRoute(initialTarget, false)
  }

  /**
   * Get current path
   * @returns {string}
   */
  function getCurrentPath() {
    return currentPath
  }

  /**
   * Stop router - remove event listeners
   */
  function stop() {
    window.removeEventListener('popstate', handlePopState)
  }

  return {
    navigate,
    start,
    stop,
    getCurrentPath,
    findRoute
  }
}

export default createRouter
