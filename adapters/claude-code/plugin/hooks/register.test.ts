import { expect, test } from 'claude-code/testing'

const BIND = 'mcp__coglib__bind_library'
const SECTION = '# coglib: 知衡\n\nThe brief and contract card.'
const BASE = [{ id: 'intro', text: 'Intro.', scope: 'shared' as const }]
const DAY = 24 * 60 * 60 * 1000

type Engine = {
  store: Map<string, unknown>
  runs: (readonly string[])[]
  session: string
  now: number
  section: string | null
  toolText: string
  toolError: boolean
}

// Stand in for the engine beneath the plugin: a session, a clock, a store, the plugin's config file,
// coglib-admin, the bind tool and the core system prompt.
function engine(on: any, overrides: Partial<Engine> = {}): Engine {
  const world: Engine = {
    store: new Map(),
    runs: [],
    session: 'S1',
    now: 100 * DAY,
    section: SECTION,
    toolText: 'Bound to library L-7B8AD5A2 (知衡).',
    toolError: false,
    ...overrides,
  }
  on('session.id', () => ({ value: world.session }))
  on('clock.now', () => ({ value: world.now }))
  on('store.get', (_: unknown, e: { key: string }) => ({ value: world.store.get(e.key) }))
  on('store.set', (_: unknown, e: { key: string; value: unknown }) => (world.store.set(e.key, e.value), { value: undefined }))
  on('store.delete', (_: unknown, e: { key: string }) => (world.store.delete(e.key), { value: undefined }))
  on('store.keys', () => ({ value: [...world.store.keys()] }))
  on('fs.read', () => ({ value: JSON.stringify({ admin: '/opt/coglib/bin/coglib-admin', workspace: '/work' }) }))
  on('process.run', (_: unknown, e: { argv: readonly string[] }) => {
    world.runs.push(e.argv)
    return world.section === null
      ? { value: { exitCode: 1, stdout: '', stderr: 'LIBRARY_NOT_FOUND' } }
      : { value: { exitCode: 0, stdout: JSON.stringify({ system_section: world.section }), stderr: '' } }
  })
  on('tool.call', () => ({ result: world.toolText, text: world.toolText, ...(world.toolError ? { isError: true } : {}) }))
  on('prompt.compose', () => ({ sections: BASE }))
  on('session.start', (_: unknown, e: { cwd: string }) => ({ cwd: e.cwd }))
  return world
}

const PROMPT = {
  model: 'claude-opus-5-5', promptModel: 'claude-opus-5-5', surfaces: [], tools: [], outputStyle: null, traits: [],
}
const compose = async ($: any) => (await $.prompt.compose(PROMPT)).sections

test('a successful bind places the shared-layer section last in the system prompt', async ($, on) => {
  const world = engine(on)
  expect(await compose($)).toEqual(BASE)

  const result = await $.tool.call({ tool: BIND, name: '知衡' } as any)
  expect(result.text).toBe(world.toolText)
  expect(world.runs).toEqual([['/opt/coglib/bin/coglib-admin', '--workspace', '/work', '--json', 'brief', 'L-7B8AD5A2']])

  const sections = await compose($)
  expect(sections.slice(0, -1)).toEqual(BASE)
  expect(sections.at(-1)).toEqual({ id: 'coglib:subject', text: SECTION, scope: 'session' })
  expect(world.store.get('binding:S1')).toEqual({ library_id: 'L-7B8AD5A2', section: SECTION, recorded_at: 100 * DAY })
})

test('a takeover still waiting for approval adds nothing until the bind succeeds', async ($, on) => {
  const world = engine(on, { toolText: 'Waiting for takeover approval: L-7B8AD5A2 (知衡)\nrequest_id: r1' })
  await $.tool.call({ tool: BIND, library_id: 'L-7B8AD5A2' } as any)
  expect(world.runs).toEqual([])
  expect(await compose($)).toEqual(BASE)

  world.toolText = 'Bound to library L-7B8AD5A2 (知衡).'
  await $.tool.call({ tool: BIND, library_id: 'L-7B8AD5A2', request_id: 'r1' } as any)
  expect((await compose($)).at(-1)?.id).toBe('coglib:subject')
})

test('a failed bind or an unreachable coglib-admin leaves the result and the prompt as they were', async ($, on) => {
  const world = engine(on, { toolError: true })
  const failed = await $.tool.call({ tool: BIND, name: 'x' } as any)
  expect(failed.isError).toBe(true)
  expect(world.runs).toEqual([])

  world.toolError = false
  world.section = null
  const bound = await $.tool.call({ tool: BIND, name: 'x' } as any)
  expect(bound.text).toBe(world.toolText)
  expect(await compose($)).toEqual(BASE)
  expect(world.store.size).toBe(0)
})

test('the section belongs to its session only', async ($, on) => {
  const world = engine(on)
  await $.tool.call({ tool: BIND, name: '知衡' } as any)
  world.session = 'S2'
  expect(await compose($)).toEqual(BASE)
})

test('a resumed session gets a refreshed section, and old bindings are forgotten', async ($, on) => {
  const world = engine(on)
  world.store.set('binding:S1', { library_id: 'L-1', section: 'old text', recorded_at: world.now - DAY })
  world.store.set('binding:OLD', { library_id: 'L-2', section: 'stale', recorded_at: world.now - 31 * DAY })
  world.store.set('unrelated', 1)
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })

  expect([...world.store.keys()].sort()).toEqual(['binding:S1', 'unrelated'])
  expect(world.runs.map(argv => argv.at(-1))).toEqual(['L-1'])
  expect((await compose($)).at(-1)?.text).toBe(SECTION)
})

test('a resumed session keeps its stored section when coglib-admin cannot refresh it', async ($, on) => {
  const world = engine(on, { section: null })
  world.store.set('binding:S1', { library_id: 'L-1', section: 'kept text', recorded_at: world.now })
  await $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })
  expect((await compose($)).at(-1)?.text).toBe('kept text')
})
