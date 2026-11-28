import type { EngineInterface, Register } from 'claude-code'

// The coglib adapter for Claude Code. It carries no product wording: the section text comes from the shared
// layer (`coglib-admin brief`, built from contract.json). Its job is delivery: notice a successful bind, keep the
// binding per session, and place the section at the end of the system prompt, where it survives compaction.
// Every failure leaves the session as it would be without the plugin.

const BIND = 'mcp__coglib__bind_library'
const RENAME = 'mcp__coglib__rename_library'
const SECTION_ID = 'coglib:subject'
const BOUND = /^\s*Bound to library (L-[0-9A-Za-z-]+) \(/
const KEY_PREFIX = 'binding:'
const KEEP_MS = 30 * 24 * 60 * 60 * 1000

type Config = { admin: string; workspace: string }
type Binding = { library_id: string; section: string; recorded_at: number }

// The module's own cache of this session's binding; the store is the record.
let cache: { sessionId: string; binding: Binding | null } | undefined

async function readConfig($: EngineInterface): Promise<Config> {
  const config = JSON.parse(await $.fs.read(`${$.plugin.root}/coglib.json`)) as Partial<Config>
  if (typeof config.admin !== 'string' || typeof config.workspace !== 'string') {
    throw new Error('coglib.json needs admin and workspace')
  }
  return config as Config
}

async function fetchSection($: EngineInterface, libraryId: string): Promise<string> {
  const { admin, workspace } = await readConfig($)
  const ran = await $.process.run([admin, '--workspace', workspace, '--json', 'brief', libraryId], {
    timeoutMs: 10_000,
  })
  if (ran.exitCode !== 0) throw new Error(`coglib-admin brief exited ${ran.exitCode}`)
  const section = (JSON.parse(ran.stdout) as { system_section?: unknown }).system_section
  if (typeof section !== 'string' || !section.trim()) throw new Error('coglib-admin brief gave no system_section')
  return section
}

async function remember($: EngineInterface, libraryId: string): Promise<void> {
  const sessionId = await $.session.id()
  const binding: Binding = {
    library_id: libraryId,
    section: await fetchSection($, libraryId),
    recorded_at: await $.clock.now(),
  }
  await $.store.set(KEY_PREFIX + sessionId, binding)
  cache = { sessionId, binding }
}

async function current($: EngineInterface): Promise<Binding | null> {
  const sessionId = await $.session.id()
  if (cache?.sessionId !== sessionId) {
    const stored = (await $.store.get(KEY_PREFIX + sessionId)) as Binding | undefined
    cache = { sessionId, binding: stored ?? null }
  }
  return cache.binding
}

export const register: Register = on => {
  // A bind that succeeded (at once or after the user approved a takeover) starts the section; a rename refreshes
  // it. The tool's result passes through untouched either way.
  on('tool.call', { tool: [BIND, RENAME] }, async ($, e, next) => {
    const result = await next(e)
    try {
      if (result.deny === undefined && result.isError !== true && typeof result.text === 'string') {
        if (e.tool === BIND) {
          const bound = BOUND.exec(result.text)
          if (bound?.[1]) await remember($, bound[1])
        } else {
          const binding = await current($)
          if (binding) await remember($, binding.library_id)
        }
      }
    } catch {
      // Fail open: the bind itself already succeeded; the section simply stays as it was.
    }
    return result
  }).catch(($, e, next) => next(e)) // never stand between the model and the tool: replay or run the call as is

  // The section goes last, on the session side of the cache boundary.
  on('prompt.compose', async ($, e, next) => {
    const composed = await next(e)
    const binding = await current($).catch(() => null)
    if (!binding) return composed
    const sections = composed.sections.filter(section => section.id !== SECTION_ID)
    return { sections: [...sections, { id: SECTION_ID, text: binding.section, scope: 'session' as const }] }
  })

  // On start, resume or reload: refresh a resumed session's section (the library may have been renamed, the
  // contract text upgraded) and forget bindings older than the keep window.
  on('session.start', async ($, e, next) => {
    const started = await next(e)
    try {
      const now = await $.clock.now()
      for (const key of await $.store.keys()) {
        if (!key.startsWith(KEY_PREFIX)) continue
        const stored = (await $.store.get(key)) as Binding | undefined
        if (!stored || now - stored.recorded_at > KEEP_MS) await $.store.delete(key)
      }
      const binding = await current($)
      if (binding) await remember($, binding.library_id)
    } catch {
      // Fail open: keep whatever binding is stored.
    }
    return started
  })
}
