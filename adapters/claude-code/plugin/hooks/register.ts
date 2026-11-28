import type { EngineInterface, Register } from 'claude-code'

// The coglib adapter for Claude Code. The mod places coglib's standing section, which names no library,
// at the end of every session's system prompt from its first request because Claude Code fixes a thread's
// system prompt once sent. Which subject a session continues comes from the bind receipt and view_index.
// Every failure leaves the session as it would be without the plugin.

const SECTION_ID = 'coglib:subject'

type Config = { admin: string; workspace: string }

// Another instance may have written the record since this one last found the store empty.
let cache: string | null | undefined

async function readConfig($: EngineInterface): Promise<Config> {
  const config = JSON.parse(await $.fs.read(`${$.plugin.root}/coglib.json`)) as Partial<Config>
  if (typeof config.admin !== 'string' || typeof config.workspace !== 'string') {
    throw new Error('coglib.json needs admin and workspace')
  }
  return config as Config
}

async function fetchStanding($: EngineInterface): Promise<string> {
  const { admin, workspace } = await readConfig($)
  const ran = await $.process.run([admin, '--workspace', workspace, '--json', 'standing-section'], {
    timeoutMs: 10_000,
  })
  if (ran.exitCode !== 0) throw new Error(`coglib-admin standing-section exited ${ran.exitCode}`)
  const section = (JSON.parse(ran.stdout) as { standing_section?: unknown }).standing_section
  if (typeof section !== 'string' || !section.trim()) throw new Error('coglib-admin gave no standing_section')
  return section
}

async function storedStanding($: EngineInterface): Promise<string | null> {
  const stored = (await $.store.get('standing')) as { section?: unknown } | undefined
  return typeof stored?.section === 'string' && stored.section.trim() ? stored.section : null
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    const started = await next(e)
    try {
      for (const key of await $.store.keys()) {
        if (key === 'section' || key.startsWith('binding:')) await $.store.delete(key)
      }
      const section = await fetchStanding($)
      await $.store.set('standing', { section, recorded_at: await $.clock.now() })
      cache = section
    } catch {
      cache = await storedStanding($).catch(() => null)
    }
    return started
  })

  on('prompt.compose', async ($, e, next) => {
    const composed = await next(e)
    try {
      cache ??= await storedStanding($)
      if (!cache) return composed
      const sections = composed.sections.filter(section => section.id !== SECTION_ID)
      return { ...composed, sections: [...sections, { id: SECTION_ID, text: cache, scope: 'session' as const }] }
    } catch {
      return composed
    }
  })
}
