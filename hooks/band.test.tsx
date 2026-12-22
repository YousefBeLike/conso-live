import { expect, mock, test } from 'claude-code/testing'

const BAND = {
  plugin: 'conso-live',
  component: 'AbovePrompt',
  props: {
    hasSurvey: false,
    isCollapsed: false,
    isWorking: false,
    maxRows: 10,
    bodyColumns: 100,
    scroll: { offset: 0, bodyRows: 9 },
    view: {},
  },
} as const

test('the band draws on the terminal and the desktop', async $ => {
  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ ...BAND, surface })
    expect((await ui.find({ type: 'Text', text: /^Discussion$/ }))?.text).toBe('Discussion')
    expect(await ui.find({ type: 'Button', key: 'details' })).toBeTruthy()
    await ui.unmount()
  }
})

test('a survey keeps the band', async ($, on) => {
  on('ui.render', ($, e) => {
    const { Text } = $.ui.resolve(e)
    return <Text>survey</Text>
  })
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop', props: { ...BAND.props, hasSurvey: true } })
  expect((await ui.find({ type: 'Text', text: /survey/ }))?.text).toBe('survey')
  await ui.unmount()
})

test('the band draws limits and context with meters', async ($, on) => {
  on('session.measure', (_, e) => ({ changed: e.changed }))
  const resetsAt = new Date(Date.now() + 2 * 3600_000).toISOString()
  // @ts-ignore: raised the way the engine raises it
  await $.session.measure({
    context: { window: 200_000, tokens: 68_000, percent: 34 },
    rateLimits: [
      { kind: 'five_hour', percentUsed: 42, resetsAt },
      { kind: 'seven_day', percentUsed: 81, resetsAt },
    ],
    changed: [],
  })
  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ ...BAND, surface })
    expect((await ui.find({ type: 'Text', text: /^42 %$/ }))?.text).toBe('42 %')
    expect((await ui.find({ type: 'Text', text: /^34 %$/ }))?.text).toBe('34 %')
    if (surface === 'desktop') expect(await ui.find({ type: 'Svg' })).toBeTruthy()
    await ui.unmount()
  }
})

const PANE = {
  plugin: 'conso-live',
  component: 'Pane',
  requestId: 'conso-live',
  props: {
    title: 'Conso Claude',
    isFocused: false,
    bodyColumns: 44,
    placement: 'dock',
    scroll: { offset: 0, bodyRows: 40 },
    view: {},
  },
} as const

test('the details pane draws its sections with donuts', async ($, on) => {
  on('session.measure', (_, e) => ({ changed: e.changed }))
  const resetsAt = new Date(Date.now() + 2 * 3600_000).toISOString()
  // @ts-ignore: raised the way the engine raises it
  await $.session.measure({
    context: { window: 200_000, tokens: 68_000, percent: 34 },
    rateLimits: [{ kind: 'five_hour', percentUsed: 42, resetsAt }],
    changed: [],
  })
  for (const surface of ['terminal', 'desktop'] as const) {
    const ui = await $.ui.mount({ ...PANE, surface })
    for (const title of ['Cette discussion', "Limites d'abonnement", 'Contexte', 'Toutes les discussions']) {
      expect((await ui.find({ type: 'Text', text: title }))?.text).toBe(title)
    }
    if (surface === 'desktop') expect(await ui.find({ type: 'Svg' })).toBeTruthy()
    await ui.unmount()
  }
})

const line = (value: unknown) => ({ stream: 'stdout' as const, text: `${JSON.stringify(value)}\n` })
const whole = (id: string, input: number) =>
  line({ t: 'session', id, input, output: 0, cacheRead: 0, cacheWrite: 0, requests: 3, since: 1793352485, closedCost: 20, openCost: 1.5, baseCost: 18 })

test('a resumed discussion keeps its total, and /clear starts another', async ($, on) => {
  let id = 'S1'
  const asked: string[] = []
  const written: { path: string; limits: { kind: string }[] }[] = []
  mock.clock(on)
  mock.store(on)
  on('command.register', () => ({ value: { command: 'conso' } }))
  on('session.start', (_, e) => ({ cwd: e.cwd }))
  on('session.measure', (_, e) => ({ changed: e.changed }))
  on('session.id', () => ({ value: id }))
  on('session.usage', () => ({ value: { startedAt: 0, context: { window: 200_000 }, rateLimits: [] } }))
  on('classic.SessionStart', () => ({}))
  on('fs.write', (_, e) => {
    written.push({ path: e.path, limits: JSON.parse(e.text).limits })
    return { value: undefined }
  })
  on('process.spawn', async function* (_, e) {
    const session = e.argv.at(-1) ?? ''
    asked.push(session)
    yield line({ t: 'hello', engine: '/cache/engine.json' })
    yield line({ t: 'all', tokens: 7_360_000_000, cost: 2565.7, since: 1792053374, discussions: 20, today: [83_000_000, 48.1], month: [481_000_000, 203.2] })
    yield whole(session, session === 'S1' ? 46_000_000 : 1_200)
    await new Promise(() => undefined)
    return { value: { code: 0, signal: null } }
  })

  await $.session.start({ cwd: '/', surface: 'desktop', isInteractive: true })
  const ui = await $.ui.mount({ ...BAND, surface: 'desktop' })
  expect(await ui.find({ type: 'Text', text: /^46 000 000$/ })).toBeTruthy()

  // Its cost goes on from the last figure saved, and the pane has the history.
  expect(await ui.find({ type: 'Text', text: /21,50 \$/ })).toBeTruthy()
  const pane = await $.ui.mount({ ...PANE, surface: 'desktop' })
  expect(await pane.find({ type: 'Text', text: /depuis sa création, le 30 oct/ })).toBeTruthy()
  expect(await pane.find({ type: 'Text', text: /48,10 \$/ })).toBeTruthy()
  await pane.unmount()

  // The engine's limits are shared, but not one whose window is over.
  await $.session.measure({
    context: { window: 200_000, tokens: 1_000, percent: 1 },
    rateLimits: [
      { kind: 'five_hour', percentUsed: 46.5, resetsAt: new Date(Date.now() + 3600_000).toISOString() },
      { kind: 'seven_day', percentUsed: 9, resetsAt: new Date(Date.now() - 1000).toISOString() },
    ],
    changed: ['rateLimits'],
  })
  expect(written.at(-1)?.path).toBe('/cache/engine.json')
  expect(written.at(-1)?.limits.map(l => l.kind)).toEqual(['five_hour'])
  expect(await ui.find({ type: 'Text', text: /^46,5 %$/ })).toBeTruthy()

  id = 'S2'
  await $.classic.SessionStart({ source: 'clear' })
  expect(await ui.find({ type: 'Text', text: /^46 000 000$/ })).toBeFalsy()
  expect(asked[0]).toBe('S1')
  await ui.unmount()
})
