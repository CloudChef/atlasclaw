/* Copyright 2026 Qianyun, Inc. */
const { readFileSync } = require('node:fs')

let page, root, payload, usageHandler
const response = data => ({ ok: true, json: async () => data })
const flush = async () => { for (let i = 0; i < 20; i += 1) await Promise.resolve() }
const item = {
  id: 'call-1', created_at: '2026-11-26T10:20:30Z', model: 'openai:gpt-4.1',
  provider: 'openai', token_id: 'primary', key_label: 'sk-…1234', action: '<img src=x onerror=alert(1)>',
  input_tokens: 1200, output_tokens: 300, total_tokens: 1500, source: 'reported',
  status: 'completed', duration_ms: 500, run_id: 'run-1', session_key: 'session-1'
}

beforeEach(async () => {
  jest.resetModules()
  document.head.innerHTML = ''
  document.body.innerHTML = '<div id="root"></div>'
  root = document.querySelector('#root')
  payload = { items: [item], total: 21, summary: {
    input_tokens: 1200, output_tokens: 300, total_tokens: 1500, calls: 2, requests: 1,
    unknown_calls: 1, estimated_calls: 0, average_duration_ms: 500
  } }
  usageHandler = () => Promise.resolve(response(payload))
  global.fetch = jest.fn(url => {
    const target = String(url)
    if (target.includes('/locales/')) return Promise.resolve(response(JSON.parse(readFileSync('locales/en-US.json', 'utf8'))))
    if (target.includes('/api/model-usage')) return usageHandler(target)
    if (target.endsWith('/api/model-configs')) return Promise.resolve(response([{ id: 'config-1', name: 'legacy-name', display_name: 'Legacy Display Name', model_id: 'gpt-4.1', provider: 'openai', api_key_masked: 'sk-…1234', is_active: true }]))
    return Promise.resolve(response({}))
  })
  const { loadLocale } = await import('../../app/frontend/scripts/i18n.js')
  await loadLocale('en-US')
  page = await import('../../app/frontend/scripts/pages/models.js')
})

afterEach(async () => { await page.unmount() })

test('renders real token usage, timestamp first and escaped action details without billing', async () => {
  await page.mount(root)
  await flush()
  const table = root.querySelector('#modelUsageTable')
  expect(table).not.toBeNull()
  expect(table.querySelector('th').textContent).toBe('Time')
  expect(table.textContent).toContain('1,500')
  expect(table.textContent).toContain('sk-…1234')
  expect(table.querySelector('thead').textContent).toContain('Cached tokens')
  expect(root.querySelector('[data-usage-summary="total_tokens"]').textContent).toBe('1,500')
  table.querySelector('button').click()
  expect(table.querySelector('.usage-details').hidden).toBe(false)
  expect(table.querySelector('.usage-details').textContent).toContain(item.action)
  expect(table.querySelector('img')).toBeNull()
  expect(root.textContent).not.toMatch(/12,450|80%|Billing|cheapest|MONTHLY/)
})

test('formats numeric-string summary aggregates from MySQL Decimal responses', async () => {
  payload.summary = {
    input_tokens: '58738',
    output_tokens: '74710',
    total_tokens: '133448',
    calls: 2,
    requests: 2,
    unknown_calls: '0',
    estimated_calls: '1',
    average_duration_ms: '1250.5000'
  }
  await page.mount(root)
  await flush()
  expect(root.querySelector('[data-usage-summary="total_tokens"]').textContent).toBe('133,448')
  expect(root.querySelector('[data-usage-summary="input_tokens"]').textContent).toBe('58,738')
  expect(root.querySelector('[data-usage-summary="output_tokens"]').textContent).toBe('74,710')
  expect(root.querySelector('[data-usage-summary="unknown_calls"]').textContent).toBe('0')
  expect(root.querySelector('[data-usage-summary="estimated_calls"]').textContent).toBe('1')
  expect(root.querySelector('[data-usage-summary="average_duration_ms"]').textContent).toBe('1,250.5 ms')
})

test('keeps unavailable tokens distinct from zero and labels estimates', async () => {
  payload.items = [
    { ...item, input_tokens: null, output_tokens: null, total_tokens: null, source: 'unavailable' },
    { ...item, id: 'call-2', input_tokens: 0, total_tokens: 0, output_tokens: 0, source: 'estimated' }
  ]
  await page.mount(root)
  await flush()
  const rows = root.querySelectorAll('#modelUsageTable .usage-row')
  expect(rows[0].textContent).not.toContain('Unavailable')
  expect(rows[0].querySelectorAll('td')[3].textContent).toBe('—')
  expect(rows[1].textContent).toContain('Estimated')
  expect(rows[1].querySelectorAll('td')[3].textContent).toBe('0')
  rows[0].querySelector('[data-usage-detail]').click()
  expect(root.querySelector('.usage-details').textContent).toContain('Unavailable')
})

test('shows cached token counts as zero, unavailable, or a formatted value', async () => {
  payload.items = [
    { ...item, cache_read_tokens: 0 },
    { ...item, id: 'call-2', cache_read_tokens: null },
    { ...item, id: 'call-3', cache_read_tokens: 2048 }
  ]
  await page.mount(root)
  await flush()

  const rows = [...root.querySelectorAll('#modelUsageTable .usage-row')]
  expect(rows.map(row => row.querySelectorAll('td')[6].textContent)).toEqual(['0', '—', '2,048'])
  const detailId = rows[2].querySelector('[data-usage-detail]').getAttribute('aria-controls')
  rows[2].querySelector('[data-usage-detail]').click()
  expect(root.querySelector(`#${detailId}`).textContent).toContain('2,048')
})

test('filters by model/key, paginates, and resets page when filtering', async () => {
  await page.mount(root)
  await flush()
  root.querySelector('#usageNext').click()
  await flush()
  expect(fetch.mock.calls.some(([url]) => String(url).includes('page=2'))).toBe(true)
  root.querySelector('#usageModelFilter').value = 'openai:gpt-4.1'
  root.querySelector('#usageKeyFilter').value = 'primary'
  root.querySelector('#usageFilters').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
  await flush()
  const urls = fetch.mock.calls.map(([url]) => String(url)).filter(url => url.includes('/api/model-usage'))
  const query = new URL(urls.at(-1), 'http://localhost').searchParams
  expect(query.get('model')).toBe('openai:gpt-4.1')
  expect(query.get('token_id')).toBe('primary')
  expect(query.get('page')).toBe('1')
})

test('loads selected config usage and clears sidebar for a new config', async () => {
  await page.mount(root)
  await flush()
  root.querySelector('[data-action="edit"]').click()
  await flush()
  expect(fetch.mock.calls.some(([url]) => String(url).includes('model_config_id=config-1'))).toBe(true)
  expect(root.querySelector('#modelConfigUsage').textContent).toContain('1,500')
  root.querySelector('#btnFormCancel').click()
  await flush()
  root.querySelector('#btnCreateModelInPage').click()
  expect(root.querySelector('#modelConfigUsage').textContent).toContain('Save this configuration to view its usage.')
})

test('shows retry on errors without false zero totals', async () => {
  usageHandler = () => Promise.resolve({ ok: false, status: 500 })
  await page.mount(root)
  await flush()
  expect(root.querySelector('#modelUsageContent').textContent).toContain('Unable to load usage')
  expect(root.querySelector('[data-usage-summary="total_tokens"]').textContent).toBe('—')
  usageHandler = () => Promise.resolve(response(payload))
  root.querySelector('#usageRetry').click()
  await flush()
  expect(root.querySelector('#modelUsageTable').textContent).toContain('1,500')
})

test('ignores stale filter responses and responses after unmount', async () => {
  await page.mount(root)
  await flush()
  let finishOld
  usageHandler = () => new Promise(resolve => { finishOld = resolve })
  root.querySelector('#usageNext').click()
  await flush()
  usageHandler = () => Promise.resolve(response({ ...payload, items: [], total: 0 }))
  root.querySelector('#usageFilters').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
  await flush()
  finishOld(response(payload))
  await flush()
  expect(root.querySelector('#modelUsageContent').textContent).toContain('No usage recorded')
  usageHandler = () => new Promise(resolve => { finishOld = resolve })
  root.querySelector('#usageFilters').dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
  await flush()
  await page.unmount()
  root.innerHTML = 'Another page'
  finishOld(response(payload))
  await flush()
  expect(root.textContent).toBe('Another page')
})

test('keeps historical usage accessible when no model configs remain', async () => {
  const originalFetch = global.fetch
  global.fetch = jest.fn((url, options) => String(url).endsWith('/api/model-configs')
    ? Promise.resolve(response([])) : originalFetch(url, options))
  await page.mount(root)
  await flush()
  expect(root.querySelector('#modelUsageTable').textContent).toContain('1,500')
  expect(root.querySelector('#btnCreateModelInPage')).not.toBeNull()
})

test('shows failed call status in timestamp details', async () => {
  payload.items = [{ ...item, status: 'failed' }]
  await page.mount(root)
  await flush()
  root.querySelector('#modelUsageTable button').click()
  expect(root.querySelector('.usage-details').textContent).toContain('Failed')
})

test('ignores a pending config response after opening a new config', async () => {
  await page.mount(root)
  await flush()
  let finishConfig
  usageHandler = url => url.includes('model_config_id')
    ? new Promise(resolve => { finishConfig = resolve }) : Promise.resolve(response(payload))
  root.querySelector('[data-action="edit"]').click()
  await flush()
  root.querySelector('#btnFormCancel').click()
  await flush()
  root.querySelector('#btnCreateModelInPage').click()
  finishConfig(response(payload))
  await flush()
  expect(root.querySelector('#modelConfigUsage').textContent).toBe('Save this configuration to view its usage.')
})

test('shows canonical model and provider names in the list and form without editable names', async () => {
  await page.mount(root)
  await flush()

  expect(root.querySelector('.model-identity-name').textContent).toBe('gpt-4.1 (openai)')
  root.querySelector('[data-action="edit"]').click()

  expect(root.querySelector('#modelName')).toBeNull()
  expect(root.querySelector('#modelDisplayName')).toBeNull()
  const identityRow = root.querySelector('.model-form-layout .form-row-2col')
  expect(identityRow.querySelector('#modelProvider')).not.toBeNull()
  expect(identityRow.querySelector('#modelModelId')).not.toBeNull()
  expect(identityRow.querySelector('label[for="modelProvider"]')).not.toBeNull()
  expect(identityRow.querySelector('label[for="modelModelId"]')).not.toBeNull()
  expect(root.querySelector('#modelBaseUrl').closest('.form-row')).not.toBe(identityRow)
  expect(root.querySelector('#modelApiKey').closest('.form-row')).not.toBe(identityRow)
})

test('creates duplicate model/provider configs with distinct internal names and the same visible label', async () => {
  const savedConfigs = []
  global.fetch = jest.fn((url, options = {}) => {
    const target = String(url)
    if (target.includes('/locales/')) return Promise.resolve(response(JSON.parse(readFileSync('locales/en-US.json', 'utf8'))))
    if (target.includes('/api/model-usage')) return usageHandler(target)
    if (target.endsWith('/api/model-configs') && options.method === 'POST') {
      const saved = JSON.parse(options.body)
      savedConfigs.push({ id: `config-${savedConfigs.length + 1}`, ...saved })
      return Promise.resolve(response(savedConfigs.at(-1)))
    }
    if (target.endsWith('/api/model-configs')) return Promise.resolve(response(savedConfigs))
    return Promise.resolve(response({}))
  })
  await page.mount(root)
  await flush()

  const createConfig = async () => {
    root.querySelector('#btnCreateModelInPage').click()
    root.querySelector('#modelProvider').value = 'openai'
    root.querySelector('#modelProvider').dispatchEvent(new Event('change', { bubbles: true }))
    await flush()
    const modelSelect = root.querySelector('#modelModelId')
    modelSelect.value = '__custom__'
    modelSelect.dispatchEvent(new Event('change', { bubbles: true }))
    root.querySelector('#modelModelIdCustom').value = 'gpt-4.1'
    root.querySelector('#modelApiKey').value = 'secret'
    root.querySelector('#btnFormSave').click()
    await flush()
  }

  await createConfig()
  const firstVisibleName = root.querySelector('.model-identity-name').textContent
  await createConfig()

  expect(savedConfigs).toHaveLength(2)
  expect(savedConfigs[0].name).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i)
  expect(savedConfigs[1].name).toMatch(/^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i)
  expect(savedConfigs[1].name).not.toBe(savedConfigs[0].name)
  expect(savedConfigs[0]).not.toHaveProperty('display_name')
  expect(savedConfigs[1]).not.toHaveProperty('display_name')
  expect(firstVisibleName).toBe('gpt-4.1 (openai)')
  expect(root.querySelectorAll('.model-identity-name')[1].textContent).toBe(firstVisibleName)
})

test('keeps config identity and blank API key semantics when saving an edit', async () => {
  let saved
  const originalFetch = global.fetch
  global.fetch = jest.fn((url, options = {}) => {
    const target = String(url)
    if (target.includes('/locales/')) return Promise.resolve(response(JSON.parse(readFileSync('locales/en-US.json', 'utf8'))))
    if (target.includes('/api/model-usage')) return usageHandler(target)
    if (target.endsWith('/api/model-configs/config-1') && options.method === 'PUT') {
      saved = JSON.parse(options.body)
      return Promise.resolve(response({ id: 'config-1', ...saved }))
    }
    return originalFetch(url, options)
  })
  await page.mount(root)
  await flush()
  root.querySelector('[data-action="edit"]').click()
  await flush()
  root.querySelector('#modelApiKey').value = ''
  root.querySelector('#btnFormSave').click()
  await flush()

  expect(fetch.mock.calls.some(([url]) => String(url).endsWith('/api/model-configs/config-1'))).toBe(true)
  expect(saved.name).toBeUndefined()
  expect(saved.display_name).toBeUndefined()
  expect(saved.api_key).toBeNull()
})

test('offers OpenRouter and saves its preset endpoint with a qualified model ID', async () => {
  let saved
  const originalFetch = global.fetch
  global.fetch = jest.fn((url, options = {}) => {
    const target = String(url)
    if (target.endsWith('/api/providers')) return Promise.resolve(response({
      openrouter: { base_url: 'https://openrouter.ai/api/v1', api_type: 'openai', models: [] }
    }))
    if (target.endsWith('/api/model-configs') && options.method === 'POST') {
      saved = JSON.parse(options.body)
      return Promise.resolve(response({ id: 'new-model', ...saved }))
    }
    return originalFetch(url, options)
  })
  await page.mount(root)
  await flush()
  root.querySelector('#btnCreateModelInPage').click()
  const provider = root.querySelector('#modelProvider')
  expect(provider.querySelector('option[value="openrouter"]').textContent).toBe('OpenRouter')
  provider.value = 'openrouter'
  provider.dispatchEvent(new Event('change', { bubbles: true }))
  expect(root.querySelector('#modelBaseUrl').value).toBe('https://openrouter.ai/api/v1')
  expect(root.querySelector('#modelBaseUrl').readOnly).toBe(true)
  const model = root.querySelector('#modelModelId')
  model.value = '__custom__'
  model.dispatchEvent(new Event('change', { bubbles: true }))
  root.querySelector('#modelModelIdCustom').value = 'vendor/model-name'
  root.querySelector('#modelApiKey').value = 'test-key'
  root.querySelector('#btnFormSave').click()
  await flush()
  expect(saved).toMatchObject({
    provider: 'openrouter', model_id: 'vendor/model-name',
    base_url: 'https://openrouter.ai/api/v1', api_type: 'openai', api_key: 'test-key'
  })
})

test('offers OpenCode and saves its preset endpoint with a model ID', async () => {
  let saved
  const originalFetch = global.fetch
  global.fetch = jest.fn((url, options = {}) => {
    const target = String(url)
    if (target.endsWith('/api/providers')) return Promise.resolve(response({
      opencode: { base_url: 'https://opencode.ai/zen/go/v1', api_type: 'openai', models: [] }
    }))
    if (target.endsWith('/api/model-configs') && options.method === 'POST') {
      saved = JSON.parse(options.body)
      return Promise.resolve(response({ id: 'new-opencode-model', ...saved }))
    }
    return originalFetch(url, options)
  })
  await page.mount(root)
  await flush()
  root.querySelector('#btnCreateModelInPage').click()
  const provider = root.querySelector('#modelProvider')
  expect(provider.querySelector('option[value="opencode"]').textContent).toBe('OpenCode')
  provider.value = 'opencode'
  provider.dispatchEvent(new Event('change', { bubbles: true }))
  expect(root.querySelector('#modelBaseUrl').value).toBe('https://opencode.ai/zen/go/v1')
  expect(root.querySelector('#modelBaseUrl').readOnly).toBe(true)
  const model = root.querySelector('#modelModelId')
  model.value = '__custom__'
  model.dispatchEvent(new Event('change', { bubbles: true }))
  root.querySelector('#modelModelIdCustom').value = 'deepseek-v4.1-flash'
  root.querySelector('#modelApiKey').value = 'test-key'
  root.querySelector('#btnFormSave').click()
  await flush()
  expect(saved).toMatchObject({
    provider: 'opencode', model_id: 'deepseek-v4.1-flash',
    base_url: 'https://opencode.ai/zen/go/v1', api_type: 'openai', api_key: 'test-key'
  })
})

test('resets noncustom endpoints from provider presets and only exposes a URL editor for Custom', async () => {
  const config = {
    id: 'config-1', name: 'legacy-name', display_name: 'Legacy Display Name',
    model_id: 'gpt-4.1', provider: 'openai', base_url: 'https://proxy.example/v1',
    api_type: 'anthropic', api_key_masked: 'sk-…1234', is_active: true
  }
  global.fetch = jest.fn(url => {
    const target = String(url)
    if (target.includes('/locales/')) return Promise.resolve(response(JSON.parse(readFileSync('locales/en-US.json', 'utf8'))))
    if (target.endsWith('/api/providers')) return Promise.resolve(response({
      openai: { base_url: 'https://api.openai.test/v1', api_type: 'openai', models: ['gpt-4.1'] },
      anthropic: { base_url: 'https://api.anthropic.test', api_type: 'anthropic', models: ['claude-test'] },
      google: { base_url: '', api_type: 'google', models: ['gemini-test'] },
      custom: { base_url: 'https://must-not-leak.test', api_type: 'openai', models: [] }
    }))
    if (target.endsWith('/api/model-configs')) return Promise.resolve(response([config]))
    if (target.includes('/api/model-usage')) return usageHandler(target)
    return Promise.resolve(response({}))
  })
  await page.mount(root)
  await flush()
  root.querySelector('[data-action="edit"]').click()

  const baseUrl = root.querySelector('#modelBaseUrl')
  const apiType = root.querySelector('#modelApiType')
  const baseUrlRow = baseUrl.closest('.form-row')
  expect(baseUrl.value).toBe('https://proxy.example/v1')
  expect(baseUrl.readOnly).toBe(true)
  expect(baseUrlRow.hidden).toBe(false)

  const provider = root.querySelector('#modelProvider')
  provider.value = 'anthropic'
  provider.dispatchEvent(new Event('change', { bubbles: true }))
  expect(baseUrl.value).toBe('https://api.anthropic.test')
  expect(apiType.value).toBe('anthropic')
  expect(baseUrl.readOnly).toBe(true)

  provider.value = 'custom'
  provider.dispatchEvent(new Event('change', { bubbles: true }))
  expect(baseUrl.value).toBe('')
  expect(apiType.value).toBe('openai')
  expect(baseUrl.readOnly).toBe(false)
  expect(baseUrlRow.hidden).toBe(false)

  provider.value = 'google'
  provider.dispatchEvent(new Event('change', { bubbles: true }))
  expect(baseUrl.value).toBe('')
  expect(apiType.value).toBe('google')
  expect(baseUrl.readOnly).toBe(true)
  expect(baseUrlRow.hidden).toBe(true)
})

test.each([null, ''])('fills the provider endpoint when editing a config with base_url=%p', async baseUrlValue => {
  const config = {
    id: 'config-1', name: 'legacy-name', model_id: 'claude-test', provider: 'anthropic',
    base_url: baseUrlValue, api_type: null, api_key_masked: 'sk-…1234', is_active: true
  }
  global.fetch = jest.fn(url => {
    const target = String(url)
    if (target.includes('/locales/')) return Promise.resolve(response(JSON.parse(readFileSync('locales/en-US.json', 'utf8'))))
    if (target.endsWith('/api/providers')) return Promise.resolve(response({
      anthropic: { base_url: 'https://api.anthropic.test', api_type: 'anthropic', models: ['claude-test'] }
    }))
    if (target.endsWith('/api/model-configs')) return Promise.resolve(response([config]))
    if (target.includes('/api/model-usage')) return usageHandler(target)
    return Promise.resolve(response({}))
  })
  await page.mount(root)
  await flush()
  root.querySelector('[data-action="edit"]').click()

  expect(root.querySelector('#modelBaseUrl').value).toBe('https://api.anthropic.test')
  expect(root.querySelector('#modelApiType').value).toBe('anthropic')
  expect(root.querySelector('#modelBaseUrl').readOnly).toBe(true)
})

test('uses light card classes for list summaries and form usage panels', async () => {
  await page.mount(root)
  await flush()

  expect(root.querySelector('.stats-card-clusters')).toBeNull()
  expect(root.querySelector('.panel-card-dark')).toBeNull()
  root.querySelector('[data-action="edit"]').click()
  expect(root.querySelector('.sidebar-card-dark')).toBeNull()
  expect(root.querySelector('.model-form-sidebar .sidebar-card')).not.toBeNull()
})

test('shows file models before database models with translated sources, null limits, and readonly actions', async () => {
  global.fetch = jest.fn(url => {
    const target = String(url)
    if (target.includes('/locales/')) return Promise.resolve(response(JSON.parse(readFileSync('locales/en-US.json', 'utf8'))))
    if (target.endsWith('/api/model-configs')) return Promise.resolve(response({
      model_configs: [{
        id: 'db-id', name: 'db-internal', model_id: 'db-model', provider: 'openai',
        context_window: 4096, max_tokens: 1024, is_active: true, source: 'database', read_only: false
      }],
      total: 1,
      file_models: [{
        id: 'file:0', name: 'openrouter', model_id: '<img src=x onerror=alert(1)>', provider: 'openrouter',
        context_window: null, max_tokens: null, is_active: true, source: 'config_file', read_only: true
      }]
    }))
    if (target.includes('/api/model-usage')) return usageHandler(target)
    return Promise.resolve(response({}))
  })
  await page.mount(root)
  await flush()

  const rows = [...root.querySelectorAll('.model-table tbody tr.model-row')]
  expect(rows.map(row => row.dataset.id)).toEqual(['file:0', 'db-id'])
  expect(root.querySelector('.ecosystem-badges').textContent).toContain('Total: 2 Models')
  expect(rows[0].textContent).toContain('openrouter')
  expect(rows[0].querySelector('img')).toBeNull()
  expect(rows[0].querySelector('.model-identity-name').textContent).toBe('<img src=x onerror=alert(1)> (openrouter)')
  expect([...rows[0].querySelectorAll('td')].map(cell => cell.textContent.trim())).toContain('—')
  expect(rows[0].textContent).toContain('Configuration file')
  expect(rows[0].querySelector('.model-actions-cell').textContent).toContain('Read only')
  expect(rows[0].querySelector('[data-action]')).toBeNull()
  expect(rows[1].textContent).toContain('Database')
  expect(rows[1].querySelector('[data-action="edit"]')).not.toBeNull()
})

test('ignores delegated edit and delete actions on readonly file model rows', async () => {
  global.fetch = jest.fn(url => {
    const target = String(url)
    if (target.includes('/locales/')) return Promise.resolve(response(JSON.parse(readFileSync('locales/en-US.json', 'utf8'))))
    if (target.endsWith('/api/model-configs')) return Promise.resolve(response({
      model_configs: [], total: 0,
      file_models: [{ id: 'file:0', name: 'openrouter', provider: 'openrouter', model_id: 'model-x', read_only: true, is_active: true }]
    }))
    if (target.includes('/api/model-usage')) return usageHandler(target)
    return Promise.resolve(response({}))
  })
  await page.mount(root)
  await flush()

  const row = root.querySelector('.model-row')
  for (const action of ['edit', 'delete']) {
    const button = document.createElement('button')
    button.dataset.action = action
    button.dataset.id = 'file:0'
    row.querySelector('.model-actions-cell').append(button)
    button.click()
    button.remove()
  }

  expect(root.querySelector('.model-form-page').style.display).toBe('none')
  expect(root.querySelector('#deleteDialog').classList.contains('hidden')).toBe(true)
  expect(fetch.mock.calls.some(([url, options]) => String(url).includes('/api/model-configs/file%3A0') && options?.method === 'DELETE')).toBe(false)
})

test('displays unbound token status, allows saving inactive unbound draft, and verifies model connection', async () => {
  let savedPayload = null
  let verifyPayload = null
  global.fetch = jest.fn((url, options = {}) => {
    const target = String(url)
    if (target.includes('/locales/')) return Promise.resolve(response(JSON.parse(readFileSync('locales/en-US.json', 'utf8'))))
    if (target.includes('/api/model-usage')) return usageHandler(target)
    if (target.endsWith('/api/providers')) return Promise.resolve(response({
      deepseek: { base_url: 'https://api.deepseek.com', api_type: 'openai', models: ['deepseek-chat'] }
    }))
    if (target.endsWith('/api/model-configs/verify') && options.method === 'POST') {
      verifyPayload = JSON.parse(options.body)
      return Promise.resolve(response({ ok: true, latency_ms: 128, detail: 'Connection verified' }))
    }
    if (target.endsWith('/api/model-configs') && options.method === 'POST') {
      savedPayload = JSON.parse(options.body)
      return Promise.resolve(response({
        id: 'draft-1',
        credential_status: savedPayload.api_key ? 'configured' : 'unbound',
        ...savedPayload
      }))
    }
    if (target.endsWith('/api/model-configs')) {
      return Promise.resolve(response([{
        id: 'unbound-1',
        name: 'unbound-deepseek',
        provider: 'deepseek',
        model_id: 'deepseek-chat',
        is_active: false,
        credential_status: 'unbound'
      }]))
    }
    return Promise.resolve(response({}))
  })

  await page.mount(root)
  await flush()

  expect(root.querySelector('.model-row').textContent).toContain('Token unbound')
  expect(root.querySelector('.status-unbound')).not.toBeNull()

  root.querySelector('#btnCreateModelInPage').click()
  const provider = root.querySelector('#modelProvider')
  provider.value = 'deepseek'
  provider.dispatchEvent(new Event('change', { bubbles: true }))
  const modelSelect = root.querySelector('#modelModelId')
  modelSelect.value = 'deepseek-chat'
  modelSelect.dispatchEvent(new Event('change', { bubbles: true }))

  // Inactive draft without API key can be saved first
  root.querySelector('#modelIsActive').checked = false
  root.querySelector('#btnFormSave').click()
  await flush()
  expect(savedPayload).toMatchObject({
    provider: 'deepseek',
    model_id: 'deepseek-chat',
    api_key: null,
    is_active: false
  })

  // Test Connection calls /api/model-configs/verify and renders inline latency feedback
  root.querySelector('#btnCreateModelInPage').click()
  provider.value = 'deepseek'
  provider.dispatchEvent(new Event('change', { bubbles: true }))
  modelSelect.value = 'deepseek-chat'
  modelSelect.dispatchEvent(new Event('change', { bubbles: true }))
  root.querySelector('#modelApiKey').value = 'sk-deepseek-valid'
  root.querySelector('#btnTestConnection').click()
  await flush()

  expect(verifyPayload).toMatchObject({
    provider: 'deepseek',
    model_id: 'deepseek-chat',
    base_url: 'https://api.deepseek.com',
    api_key: 'sk-deepseek-valid'
  })
  const verifyStatus = root.querySelector('#modelVerifyStatus')
  expect(verifyStatus.hidden).toBe(false)
  expect(verifyStatus.textContent).toContain('128 ms')
})

test('SPA router navigate("/models?setup=first") preserves query string, auto-opens create form, and cleans URL', async () => {
  const { createRouter } = await import('../../app/frontend/scripts/router.js')
  const router = createRouter(
    [{ path: '/models', loader: () => Promise.resolve(page) }],
    { contentContainer: root }
  )

  router.navigate('/models?setup=first')
  await flush()
  await flush()

  expect(root.querySelector('.model-form-page').style.display).toBe('block')
  expect(root.querySelector('.model-list-page').style.display).toBe('none')
  expect(window.location.pathname).toBe('/models')
  expect(window.location.search).toBe('')
})

test('renders per-key API call counts and token usage table and filters when clicking a key', async () => {
  payload.by_key = [
    {
      key_label: '•••• APNw',
      provider: 'opencode',
      token_ids: ['db-model:1', 'db-model:2'],
      models: ['deepseek-v4.1-flash', 'qwen3.7-plus'],
      calls: 42,
      completed_calls: 40,
      failed_calls: 2,
      input_tokens: 120000,
      output_tokens: 80000,
      cache_read_tokens: 25000,
      total_tokens: 200000,
      model_breakdown: [
        { model: 'deepseek-v4.1-flash', calls: 36, completed_calls: 34, failed_calls: 2, input_tokens: 112000, output_tokens: 78000, cache_read_tokens: 25000, total_tokens: 190000 },
        { model: 'qwen3.7-plus', calls: 6, completed_calls: 6, failed_calls: 0, input_tokens: 8000, output_tokens: 2000, cache_read_tokens: 0, total_tokens: 10000 }
      ]
    }
  ]
  await page.mount(root)
  await flush()

  const keyTable = root.querySelector('#modelKeyUsageTable')
  expect(keyTable).not.toBeNull()
  const modelRows = [...keyTable.querySelectorAll('tbody tr.usage-key-row')]
  expect(modelRows).toHaveLength(2)
  expect(modelRows[0].textContent).toContain('•••• APNw')
  expect(modelRows[0].textContent).toContain('deepseek-v4.1-flash')
  expect(modelRows[0].textContent).toContain('36')
  expect(modelRows[0].textContent).toContain('190,000')
  expect(modelRows[1].textContent).toContain('qwen3.7-plus')
  expect(modelRows[1].textContent).toContain('6')
  expect(modelRows[1].textContent).toContain('10,000')

  const subtotalRow = keyTable.querySelector('tbody tr.usage-key-subtotal-row')
  expect(subtotalRow).not.toBeNull()
  expect(subtotalRow.textContent).toContain('42')
  expect(subtotalRow.textContent).toContain('200,000')

  // Clicking a specific (Key, Model) button filters by both token_id and model
  modelRows[1].querySelector('[data-filter-model]').click()
  await flush()
  let urls = fetch.mock.calls.map(([url]) => String(url)).filter(url => url.includes('/api/model-usage'))
  let query = new URL(urls.at(-1), 'http://localhost').searchParams
  expect(query.get('token_id')).toBe('•••• APNw')
  expect(query.get('model')).toBe('qwen3.7-plus')

  // Clicking the Key button clears model filter and filters by Key
  root.querySelector('#modelKeyUsageTable .usage-key-filter-btn').click()
  await flush()
  urls = fetch.mock.calls.map(([url]) => String(url)).filter(url => url.includes('/api/model-usage'))
  query = new URL(urls.at(-1), 'http://localhost').searchParams
  expect(query.get('token_id')).toBe('•••• APNw')
  expect(query.get('model')).toBeNull()
  expect(root.querySelector('#usageKeyFilter').value).toBe('•••• APNw')
})

