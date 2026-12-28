import type { Register } from 'claude-code'

// The full text of a tool that always stands in front is read again with every step of a session. A tool named here
// waits behind ToolSearch instead: its name stays in the list Claude reads, and its text comes when Claude asks for it.
// ToolSearch itself never waits, because without it nothing that waits could be found.
export const register: Register = (on, options) => {
  const names = String(options.tools ?? '').split(',').map(n => n.trim()).filter(n => n !== '' && n !== '*')
  const waits = (tool: string) =>
    tool !== 'ToolSearch' && names.some(n => (n.endsWith('*') ? tool.startsWith(n.slice(0, -1)) : tool === n))
  if (names.length === 0) return
  on('tool.describe', async (_$, e, next) => {
    const said = await next(e)
    return waits(e.tool) ? { ...said, isDeferred: true } : said
  })
}
