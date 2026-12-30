/*
 *  Copyright 2026  Qianyun, Inc., www.cloudchef.io, All rights reserved.
 */

/**
 * account-tokens.js - Access Tokens Page Module
 *
 * Dedicated personal token management page hosting API Access Tokens and
 * Provider User Tokens. Shared identically between standalone and embedded views.
 */

import { updateContainerTranslations } from '../i18n.js'
import { checkAuth } from '../auth.js'
import { createAccessTokenController } from '../access-token-panel.js'
import { createProviderUserTokenController } from '../provider-user-token-panel.js'

let containerRef = null
let accessTokenController = null
let providerTokenController = null
let mountGeneration = 0

const PAGE_HTML = `
  <div class="account-settings-page account-tokens-page">
    <section class="account-main-pane">
      <article class="settings-card account-provider-token-card" id="accountAccessTokenCard">
        <div class="settings-card-header">
          <div class="settings-card-icon provider-token-icon">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <circle cx="8" cy="15" r="4"></circle>
              <path d="m11 12 9-9"></path>
              <path d="m15 8 3 3"></path>
            </svg>
          </div>
          <div>
            <h2 data-i18n="account.accessTokensTitle">API Access Tokens</h2>
            <p data-i18n="account.accessTokensDescription">Create long-lived access tokens for Agent API clients using this account's current permissions.</p>
          </div>
        </div>
        <div class="account-provider-token-panel" id="accountAccessTokenPanel"></div>
      </article>

      <article class="settings-card account-provider-token-card" id="accountProviderTokenCard">
        <div class="settings-card-header">
          <div class="settings-card-icon provider-token-icon">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2">
              <path d="M21 2l-2 2"></path>
              <path d="M15.5 7.5l2 2"></path>
              <circle cx="7.5" cy="16.5" r="5.5"></circle>
              <path d="M12 12 22 2"></path>
            </svg>
          </div>
          <div>
            <h2 data-i18n="account.providerTokensTitle">Provider Tokens</h2>
            <p data-i18n="account.providerTokensDescription">Set personal tokens for provider instances that support user-owned user_token.</p>
          </div>
        </div>
        <div class="account-provider-token-panel" id="accountProviderTokenPanel"></div>
      </article>
    </section>
  </div>

  <div id="accountProviderTokenModalHost"></div>
`

/**
 * Mount the personal access tokens page into the SPA content container.
 *
 * @param {HTMLElement} container - Page content host element
 */
export async function mount(container) {
  const generation = ++mountGeneration
  containerRef = container

  const user = await checkAuth({ redirect: !window.__atlasclawEmbeddedMode })
  if (!user || generation !== mountGeneration || containerRef !== container) {
    return
  }

  containerRef.innerHTML = PAGE_HTML

  // Match backend _token_management_owner_id: hide API token self-service for inactive or api_token sessions.
  const canManageAccessTokens = Boolean(
    user.is_active !== false &&
    String(user.auth_type || '').trim().toLowerCase() !== 'api_token'
  )
  const accessTokenCard = containerRef.querySelector('#accountAccessTokenCard')
  if (accessTokenCard) {
    accessTokenCard.classList.toggle('hidden', !canManageAccessTokens)
  }

  const loads = []
  if (canManageAccessTokens) {
    accessTokenController = createAccessTokenController({
      container: containerRef,
      panelSelector: '#accountAccessTokenPanel'
    })
    accessTokenController.bind()
    loads.push(accessTokenController.load())
  }

  providerTokenController = createProviderUserTokenController({
    container: containerRef,
    panelSelector: '#accountProviderTokenPanel',
    modalHostSelector: '#accountProviderTokenModalHost',
    idPrefix: 'account',
    configureAttribute: 'data-account-provider-token-configure',
    closeAttribute: 'data-account-provider-token-close'
  })
  providerTokenController.bind()
  loads.push(providerTokenController.load())

  updateContainerTranslations(containerRef)
  await Promise.all(loads)
}

/**
 * Unmount the personal access tokens page and dispose controllers.
 */
export async function unmount() {
  mountGeneration += 1
  accessTokenController?.destroy()
  providerTokenController?.destroy()

  accessTokenController = null
  providerTokenController = null
  containerRef = null
}
