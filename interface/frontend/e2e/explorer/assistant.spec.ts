import { expect, test } from '@playwright/test'

test('Explorer Assistant uses the rotating free model and saves drafts after confirmation', async ({ page }) => {
  const requests: Record<string, unknown>[] = []
  await page.route('**/api/assistant/status', route => route.fulfill({ json: { ready: true, provider: 'OpenCode' } }))
  await page.route('**/api/assistant/chat', route => {
    requests.push(route.request().postDataJSON())
    const first = requests.length === 1
    const events = first ? [
      { type: 'model', model: 'First Free Model', chat: 'first-chat', switched: false },
      { type: 'reset' },
      { type: 'model', model: 'Hy4 flash Free', chat: 'first-chat', switched: true },
      { type: 'delta', text: 'Here is the published evidence.' },
      { type: 'done', content: 'Here is the published evidence.', tool_results: [
        { tool_name: 'inspect_gene', result: { gene: { symbol: 'hisG' } } },
      ] },
    ] : [
      { type: 'model', model: 'First Free Model', chat: 'second-chat', switched: false },
      { type: 'done', content: 'Review the draft below.', proposal: {
        tool: 'create_experiment', kind: 'experiment', name: 'Assistant test draft',
        description: 'Review the published baseline.', payload: {
          name: 'Assistant test draft', description: 'Review the published baseline.',
        },
      } },
    ]
    return route.fulfill({
      contentType: 'text/event-stream',
      body: events.map(event => `data: ${JSON.stringify(event)}\n\n`).join(''),
    })
  })

  await page.goto('/')
  await page.getByRole('link', { name: 'Ask the Assistant' }).click()
  await expect(page.getByRole('heading', { name: 'Assistant', exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Settings', exact: true })).toHaveCount(0)
  await page.goto('/assistant?assistantView=settings&gene=hisG')
  await expect(page.getByRole('heading', { name: 'Settings' })).toHaveCount(0)
  await page.getByTestId('assistant-input').fill('Check the published hisG entry.')
  await page.getByTestId('assistant-send').click()
  await expect(page.getByText('Hy4 flash · Free', { exact: true })).toBeVisible()
  await expect(page.getByText('Hy4 flash Free · Free', { exact: true })).toHaveCount(0)
  await expect(page.getByText('Powered by OpenCode', { exact: false })).toHaveCount(0)
  await expect(page.getByRole('link', { name: 'OpenCode privacy' })).toHaveCount(1)
  await expect(page.getByTestId('grounded-results')).toContainText('hisG')
  expect(requests[0].context).toMatchObject({ selected_gene: 'hisG' })
  expect(requests[0]).not.toHaveProperty('model')

  await page.reload()
  await expect(page.getByTestId('grounded-results')).toContainText('hisG')
  await page.getByRole('button', { name: 'New chat', exact: true }).click()
  await page.getByTestId('assistant-input').fill('Prepare a browser draft.')
  await page.getByTestId('assistant-send').click()
  await expect(page.getByText('First Free Model · Free', { exact: true })).toBeVisible()
  expect(requests[1]).not.toHaveProperty('chat')
  await page.getByTestId('proposal-preview').click()
  await page.getByTestId('proposal-confirm').click()
  await page.getByRole('link', { name: 'Open browser draft' }).click()
  await expect(page.getByLabel('Name', { exact: true })).toHaveValue('Assistant test draft')
})

test('mobile dock is available and preserves published page context', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 })
  await page.route('**/api/assistant/status', route => route.fulfill({ json: { ready: false, provider: 'OpenCode' } }))
  await page.goto('/results/1')
  await page.getByTestId('assistant-dock-toggle').click()
  const dock = page.getByTestId('assistant-dock')
  await expect(dock).toBeVisible()
  await expect(dock.getByRole('separator')).toHaveCount(0)
  await expect(dock.getByText('Job #1', { exact: true })).toBeVisible()
  await expect(dock.getByText('OpenCode is unavailable right now.')).toBeVisible()
  await dock.getByRole('button', { name: 'Close assistant', exact: true }).click()
  await expect(dock).toHaveCount(0)
  await page.goto('/guide')
  await page.getByTestId('assistant-dock-toggle').click()
  await expect(dock).toBeVisible()
})

test('an exhausted roster leaves the message available for retry', async ({ page }) => {
  let failed = false
  await page.route('**/api/assistant/status', route => route.fulfill({ json: { ready: true, provider: 'OpenCode' } }))
  await page.route('**/api/assistant/chat', route => {
    const events = failed
      ? [{ type: 'done', content: 'Retry worked.' }]
      : [{ type: 'model', model: 'Free Model', chat: 'test-chat' }, { type: 'error', message: 'Please try again shortly.' }]
    failed = true
    return route.fulfill({ contentType: 'text/event-stream',
      body: events.map(event => `data: ${JSON.stringify(event)}\n\n`).join('') })
  })
  await page.goto('/assistant')
  await page.getByTestId('assistant-input').fill('Keep this prompt.')
  await page.getByTestId('assistant-send').click()
  await expect(page.getByText('Please try again shortly.')).toBeVisible()
  await expect(page.getByTestId('assistant-input')).toHaveValue('Keep this prompt.')
  await page.getByTestId('assistant-send').click()
  await expect(page.getByText('Retry worked.')).toBeVisible()
})

test('right dock can be widened by dragging or keyboard and remembers the width', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.route('**/api/assistant/status', route => route.fulfill({ json: { ready: true, provider: 'OpenCode' } }))
  await page.goto('/results')
  const toggle = page.getByTestId('assistant-dock-toggle')
  await toggle.click()
  const dock = page.getByTestId('assistant-dock')
  const separator = dock.getByRole('separator', { name: 'Resize assistant width' })
  await expect(separator).toHaveAttribute('aria-valuenow', '440')
  const handle = (await separator.boundingBox())!
  await page.mouse.move(handle.x + 5, handle.y + handle.height / 2)
  await page.mouse.down()
  await page.mouse.move(handle.x - 115, handle.y + handle.height / 2, { steps: 4 })
  await page.mouse.up()
  await expect(separator).toHaveAttribute('aria-valuenow', '560')
  await expect.poll(async () => Math.round((await dock.boundingBox())!.x)).toBe(880)
  await separator.focus()
  await separator.press('ArrowLeft')
  await expect(separator).toHaveAttribute('aria-valuenow', '576')
  await page.reload()
  await toggle.click()
  await expect(separator).toHaveAttribute('aria-valuenow', '576')
})

test('a rate-limited OpenCode roster displays the retry time and preserves the draft', async ({ page }) => {
  await page.clock.install()
  let sent = 0
  await page.route('**/api/assistant/status', route => route.fulfill({ json: { ready: true, provider: 'OpenCode' } }))
  await page.route('**/api/assistant/chat', route => {
    sent++
    const event = sent === 1
      ? { type: 'error', code: 'free_limit', retry_after_seconds: 60, reset_known: true }
      : { type: 'done', content: 'OpenCode is back.' }
    return route.fulfill({ contentType: 'text/event-stream', body: `data: ${JSON.stringify(event)}\n\n` })
  })
  await page.goto('/assistant')
  const input = page.getByTestId('assistant-input')
  const send = page.getByTestId('assistant-send')
  await input.fill('Keep this prompt.')
  await send.click()
  await expect(page.getByText('All available OpenCode models are rate-limited.', { exact: false })).toBeVisible()
  await expect(page.locator('time')).toBeVisible()
  await expect(page.getByRole('link', { name: 'Browse results' })).toBeVisible()
  await expect(input).toHaveValue('Keep this prompt.')
  await expect(send).toBeDisabled()
  await expect(page.getByText('Interrupted', { exact: true })).toHaveCount(0)
  await page.clock.fastForward(61_000)
  await expect(send).toBeEnabled()
  await send.click()
  await expect(page.getByText('OpenCode is back.')).toBeVisible()
  expect(sent).toBe(2)
})

for (const mobile of [false, true]) test(`free model preferences and pinned failure in ${mobile ? 'mobile dock' : 'desktop chat'}`, async ({ page }) => {
  await page.setViewportSize(mobile ? { width: 390, height: 844 } : { width: 1440, height: 900 })
  await page.emulateMedia({ colorScheme: mobile ? 'dark' : 'light' })
  const requests: Record<string, unknown>[] = []
  await page.route('**/api/assistant/status', route => route.fulfill({ json: {
    provider: 'OpenCode', ready: true, models: [
      { id: 'a', name: 'First Free', variants: ['low', 'high'], available: requests.length < 2 },
      { id: 'b', name: 'Second', variants: [], available: true },
    ],
  } }))
  await page.route('**/api/assistant/chat', route => {
    requests.push(route.request().postDataJSON())
    const events = requests.length === 2 ? [{ type: 'error', code: 'model_unavailable', message: 'Selected model unavailable.' }] : [
      { type: 'model', model: 'First Free', model_id: 'a', variant: 'high', chat: 'a'.repeat(32) },
      { type: 'done', content: 'Completed reply.' },
    ]
    return route.fulfill({ contentType: 'text/event-stream', body: events.map(event => `data: ${JSON.stringify(event)}\n\n`).join('') })
  })
  await page.goto(mobile ? '/guide' : '/assistant')
  if (mobile) await page.getByTestId('assistant-dock-toggle').click()
  const picker = page.getByRole('combobox', { name: 'Free model' })
  const effort = page.getByRole('combobox', { name: 'Thinking level' })
  const input = page.getByTestId('assistant-input')
  await expect(picker).toHaveValue('')
  await expect(effort).toHaveCount(0)
  await picker.selectOption('a')
  await effort.selectOption('high')
  await picker.selectOption('b')
  await expect(effort).toHaveCount(0)
  await picker.selectOption('a')
  await expect(effort).toHaveValue('')
  await effort.selectOption('high')
  await input.fill('Check preferences')
  await page.getByTestId('assistant-send').click()
  await expect(page.getByText('Completed reply.')).toBeVisible()
  expect(requests[0]).toMatchObject({ model_id: 'a', variant: 'high' })
  await page.reload()
  if (mobile) await page.getByTestId('assistant-dock-toggle').click()
  await expect(picker).toHaveValue('a')
  await expect(effort).toHaveValue('high')
  await input.fill('Try again')
  await page.getByTestId('assistant-send').click()
  const auto = page.getByRole('button', { name: 'Switch to Auto' })
  await expect(auto).toBeVisible()
  await expect(picker).toHaveValue('a')
  await expect(input).toHaveValue('Try again')
  expect(requests).toHaveLength(2)
  await auto.click()
  await expect(picker).toHaveValue('')
  await expect(effort).toHaveCount(0)
  await expect(input).toHaveValue('Try again')
  await expect(page.getByTestId('assistant-send')).toBeEnabled()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true)
})

test('Explorer context describes the source page without assuming edits or showing empty memory', async ({ page }) => {
  await page.route('**/api/assistant/status', route => route.fulfill({ json: { ready: true, provider: 'OpenCode' } }))
  await page.goto('/assistant')
  await expect(page.getByTestId('assistant-input')).toBeVisible()
  await expect(page.locator('.assistant-context')).toHaveCount(0)
  await page.goto('/assistant?route=%2Fenvironment-builder&surface=conditions_builder')
  const panel = page.locator('.assistant-context')
  await expect(panel.locator('summary').first()).toContainText('Conditions Builder')
  await panel.locator('summary').first().click()
  await expect(panel).not.toContainText('editing environment inputs')
  await expect(panel).not.toContainText('Page context')
  await expect(panel.locator('.assistant-memory')).toHaveCount(0)
  await page.goto('/guide?route=%2Fenvironment-builder')
  await page.getByTestId('assistant-dock-toggle').click()
  await expect(panel.locator('summary').first()).toContainText('Explorer guide')
})

test('a request-specific error stays visible without disabling the pinned model', async ({ page }) => {
  let sent = 0
  await page.route('**/api/assistant/status', route => route.fulfill({ json: {
    ready: true, provider: 'OpenCode', models: [{ id: 'a', name: 'First Free', available: true, variants: [] }],
  } }))
  const message = 'The model returned an incomplete or invalid answer.'
  await page.route('**/api/assistant/chat', route => {
    sent++
    return route.fulfill({ contentType: 'text/event-stream',
      body: 'data: ' + JSON.stringify({ type: 'error', code: 'model_unavailable', message }) + '\n\n' })
  })
  await page.goto('/assistant')
  const picker = page.getByRole('combobox', { name: 'Free model' })
  await picker.selectOption('a')
  const input = page.getByTestId('assistant-input')
  await input.fill('Keep my draft')
  await page.getByTestId('assistant-send').click()
  await expect(page.getByText(message, { exact: false })).toBeVisible()
  await expect(page.getByTestId('assistant-send')).toBeEnabled()
  await expect(picker).toHaveValue('a')
  await page.getByRole('button', { name: 'Switch to Auto' }).click()
  await expect(picker).toHaveValue('')
  await expect(input).toHaveValue('Keep my draft')
  await expect(page.getByText(message, { exact: false })).toHaveCount(0)
  expect(sent).toBe(1)
})

test('a pinned model cooldown expires without resending or changing the selection', async ({ page }) => {
  await page.clock.install()
  let paused = false
  let sent = 0
  const reason = 'OpenCode is rate-limiting this model.'
  await page.route('**/api/assistant/status', route => route.fulfill({ json: {
    ready: true, provider: 'OpenCode', models: [
      { id: 'a', name: 'First', variants: [], available: !paused,
        ...(paused ? { reason, reset_known: true, retry_after_seconds: 60 } : {}) },
      { id: 'b', name: 'Second', variants: [], available: true },
    ],
  } }))
  await page.route('**/api/assistant/chat', route => {
    sent++
    paused = true
    return route.fulfill({ contentType: 'text/event-stream',
      body: 'data: ' + JSON.stringify({ type: 'error', code: 'model_unavailable', message: reason }) + '\n\n' })
  })
  await page.goto('/assistant')
  const picker = page.getByRole('combobox', { name: 'Free model' })
  const input = page.getByTestId('assistant-input')
  const send = page.getByTestId('assistant-send')
  await picker.selectOption('a')
  await input.fill('Keep my draft')
  await send.click()
  await expect(page.locator('time')).toBeVisible()
  await expect(send).toBeDisabled()
  await expect(page.getByText(reason, { exact: false })).toBeVisible()
  paused = false
  await page.clock.fastForward(61_000)
  await expect(send).toBeEnabled()
  await expect(page.getByText(reason, { exact: false })).toHaveCount(0)
  await expect(picker).toHaveValue('a')
  await expect(input).toHaveValue('Keep my draft')
  expect(sent).toBe(1)
})

test('Auto remembers failed choices until a successful reply, with no automatic resend', async ({ page }) => {
  const requests: Record<string, unknown>[] = []
  const models = ['a', 'b', 'c', 'd'].map(id => ({ id, name: id.toUpperCase(), available: true, variants: [] }))
  await page.route('**/api/assistant/status', route => route.fulfill({ json: { ready: true, models } }))
  await page.route('**/api/assistant/chat', route => {
    requests.push(route.request().postDataJSON())
    const events = requests.length === 1
      ? [{ type: 'error', code: 'model_unavailable', message: 'Invalid answer.', tried_models: ['a'] }]
      : requests.length === 2
        ? [{ type: 'reset' }, { type: 'error', code: 'fallback_exhausted', message: 'Try another free model.', tried_models: ['b', 'c', 'd'] }]
        : [{ type: 'model', model: 'A', model_id: 'a', chat: 'a'.repeat(32) }, { type: 'done', content: 'Recovered.' }]
    return route.fulfill({ contentType: 'text/event-stream', body: events.map(event => 'data: ' + JSON.stringify(event) + '\n\n').join('') })
  })
  await page.goto('/assistant')
  await page.getByRole('combobox', { name: 'Free model' }).selectOption('a')
  const input = page.getByTestId('assistant-input')
  const send = page.getByTestId('assistant-send')
  await input.fill('Keep my question')
  await send.click()
  await page.getByRole('button', { name: 'Switch to Auto' }).click()
  await expect(input).toHaveValue('Keep my question')
  expect(requests).toHaveLength(1)
  await send.click()
  await expect(page.getByText('Try another free model.')).toBeVisible()
  await expect(page.getByText('Interrupted', { exact: true })).toHaveCount(0)
  expect(requests[1].recent_failures).toEqual(['a'])
  await expect(input).toHaveValue('Keep my question')
  await send.click()
  await expect(page.getByText('Recovered.')).toBeVisible()
  expect(requests[2].recent_failures).toEqual(['b', 'c', 'd'])
  await input.fill('Follow-up')
  await send.click()
  await expect(page.getByText('Recovered.')).toHaveCount(2)
  expect(requests[3]).not.toHaveProperty('recent_failures')
  expect(requests).toHaveLength(4)
})

test('refreshing a paused roster only checks status and lists eligible models first', async ({ page }) => {
  let allPaused = true
  let sent = 0
  await page.route('**/api/assistant/status', route => route.fulfill({ json: {
    ready: !allPaused, provider: 'OpenCode',
    ...(allPaused ? { code: 'free_limit', reset_known: true, retry_after_seconds: 120 } : {}),
    models: [
      { id: 'a', name: 'First', variants: [], available: false, reset_known: true, retry_after_seconds: 240 },
      { id: 'b', name: 'Second', variants: [], available: !allPaused },
    ],
  } }))
  await page.route('**/api/assistant/chat', route => { sent++; return route.abort() })
  await page.goto('/assistant')
  const input = page.getByTestId('assistant-input')
  await input.fill('Keep this draft')
  await expect(page.getByTestId('assistant-send')).toBeDisabled()
  allPaused = false
  await page.getByRole('button', { name: 'Refresh availability' }).click()
  await expect(page.getByTestId('assistant-send')).toBeEnabled()
  const options = page.getByRole('combobox', { name: 'Free model' }).locator('option')
  await expect(options.nth(1)).toHaveAttribute('value', 'b')
  await expect(options.nth(2)).toBeDisabled()
  await expect(input).toHaveValue('Keep this draft')
  expect(sent).toBe(0)
})
