import { expect, test } from 'claude-code/testing'

const about = (tool: string) => ({ tool, description: `about ${tool}`, provider: { plugin: 'engine', tier: 'core' } }) as const
const NAMED = { options: { tools: 'mcp__docs__*, Workflow,ToolSearch , *' } }

test('a named tool waits, with its text as it was', NAMED, async ($, on) => {
  on('tool.describe', (_, e) => ({ description: e.description }))
  expect(await $.tool.describe(about('Workflow'))).toEqual({ description: 'about Workflow', isDeferred: true })
  expect(await $.tool.describe(about('mcp__docs__search'))).toEqual({ description: 'about mcp__docs__search', isDeferred: true })
})

test('every other tool stays where it was', NAMED, async ($, on) => {
  on('tool.describe', (_, e) => ({ description: e.description }))
  for (const tool of ['WorkflowStatus', 'mcp__docsearch__read', 'Bash'])
    expect(await $.tool.describe(about(tool))).toEqual({ description: `about ${tool}` })
})

test('the tool search itself never waits, also when it is named', NAMED, async ($, on) => {
  on('tool.describe', (_, e) => ({ description: e.description }))
  expect(await $.tool.describe(about('ToolSearch'))).toEqual({ description: 'about ToolSearch' })
})

test('nothing changes until a tool is named', async ($, on) => {
  on('tool.describe', (_, e) => ({ description: e.description }))
  expect(await $.tool.describe(about('Workflow'))).toEqual({ description: 'about Workflow' })
})
