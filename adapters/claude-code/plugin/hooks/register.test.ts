import { expect, test } from 'claude-code/testing'

const STANDING = '# coglib\n\nThe standing section.'
const SUBJECT = { id: 'coglib:subject', text: STANDING, scope: 'session' as const }
const BASE = [{ id: 'intro', text: 'Intro.', scope: 'shared' as const }]

type Engine = {
  store: Map<string, unknown>
  runs: (readonly string[])[]
  now: number
  adminWorks: boolean
  sections: typeof BASE
}

// Stand in for the engine beneath the plugin: a clock, a store, the plugin's config file,
// coglib-admin, the bind tool and the core system prompt.
function engine(on: any, overrides: Partial<Engine> = {}): Engine {
  const world: Engine = {
    store: new Map(),
    runs: [],
    now: 100,
    adminWorks: true,
    sections: BASE,
    ...overrides,
  }
  on('clock.now', () => ({ value: world.now }))
  on('store.get', (_: unknown, e: { key: string }) => ({ value: world.store.get(e.key) }))
  on('store.set', (_: unknown, e: { key: string; value: unknown }) => (world.store.set(e.key, e.value), { value: undefined }))
  on('store.delete', (_: unknown, e: { key: string }) => (world.store.delete(e.key), { value: undefined }))
  on('store.keys', () => ({ value: [...world.store.keys()] }))
  on('fs.read', () => ({ value: JSON.stringify({ admin: '/opt/coglib/bin/coglib-admin', workspace: '/work' }) }))
  on('process.run', (_: unknown, e: { argv: readonly string[] }) => {
    world.runs.push(e.argv)
    return world.adminWorks && e.argv.at(-1) === 'standing-section'
      ? { value: { exitCode: 0, stdout: JSON.stringify({ standing_section: STANDING }), stderr: '' } }
      : { value: { exitCode: 1, stdout: '', stderr: 'admin failed' } }
  })
  on('tool.call', () => ({ result: 'Bound to library L-1 (知衡).', text: 'Bound to library L-1 (知衡).' }))
  on('prompt.compose', () => ({ sections: world.sections }))
  on('session.start', (_: unknown, e: { cwd: string }) => ({ cwd: e.cwd }))
  return world
}

const PROMPT = {
  model: 'claude-opus-5-5', promptModel: 'claude-opus-5-5', surfaces: [], tools: [], outputStyle: null, traits: [],
}
const compose = async ($: any) => (await $.prompt.compose(PROMPT)).sections
const start = ($: any) => $.session.start({ cwd: '/work', surface: 'terminal', isInteractive: true })

test('the first compose places the standing section last without a bind', async ($, on) => {
  const world = engine(on)
  await start($)
  expect(await compose($)).toEqual([...BASE, SUBJECT])
  expect(world.runs).toEqual([['/opt/coglib/bin/coglib-admin', '--workspace', '/work', '--json', 'standing-section']])

  world.sections = [{ id: SUBJECT.id, text: 'old section', scope: 'shared' }, ...BASE]
  expect(await compose($)).toEqual([...BASE, SUBJECT])
})

test('session start deletes legacy sections and records the standing section', async ($, on) => {
  const world = engine(on)
  for (const key of ['section', 'binding:S1', 'binding:S2']) {
    world.store.set(key, { library_id: 'L-1', section: 'old text', recorded_at: 10 })
  }
  world.store.set('unrelated', 1)
  await start($)

  expect([...world.store.keys()].sort()).toEqual(['standing', 'unrelated'])
  expect(world.store.get('standing')).toEqual({ section: STANDING, recorded_at: world.now })
})

test('session start keeps the stored standing section when coglib-admin fails', async ($, on) => {
  const world = engine(on, { adminWorks: false })
  const stored = { section: 'stored text', recorded_at: 10 }
  world.store.set('standing', stored)
  await start($)

  expect(world.store.get('standing')).toEqual(stored)
  expect(await compose($)).toEqual([...BASE, { ...SUBJECT, text: stored.section }])
})

test('the prompt passes through when coglib-admin fails and no standing section is stored', async ($, on) => {
  engine(on, { adminWorks: false })
  await start($)
  expect(await compose($)).toEqual(BASE)
})

test('compose finds a standing section written after it saw an empty store', async ($, on) => {
  const world = engine(on)
  expect(await compose($)).toEqual(BASE)
  world.store.set('standing', { section: STANDING, recorded_at: 10 })
  expect(await compose($)).toEqual([...BASE, SUBJECT])
})

test('a bind tool call passes through without running coglib-admin', async ($, on) => {
  const world = engine(on)
  const result = await $.tool.call({ tool: 'mcp__coglib__bind_library', name: '知衡' } as any)
  expect(result.text).toBe('Bound to library L-1 (知衡).')
  expect(world.runs).toEqual([])
})
