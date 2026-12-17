// Loaded only by the private OpenCode process. The host supplies the schemas and
// validates each request against the active session before running a lookup.
import { Plugin } from '@opencode/plugin'
import { createConnection } from 'node:net'
import tools from './tools.json'

function callExplorer(sessionID: string, name: string, input: unknown): Promise<{content: string}> {
  return new Promise((resolve, reject) => {
    const socket = createConnection(process.env.EXPLORER_TOOL_SOCKET!)
    let content = ''
    socket.setEncoding('utf8')
    socket.setTimeout(12000, () => socket.destroy(new Error('Explorer lookup timed out')))
    socket.once('error', reject)
    socket.once('connect', () => socket.write(JSON.stringify({ sessionID, name, input }) + '\n'))
    socket.on('data', chunk => { content += chunk })
    socket.once('end', () => resolve({ content }))
  })
}

export default Plugin.define({
  id: 'wcecoli-explorer',
  async setup(ctx) {
    await ctx.tool.transform(editor => {
      for (const tool of editor.list()) editor.remove(tool.id)
      for (const tool of tools) {
        editor.add({
          ...tool,
          options: { codemode: false },
          execute: (input, context) => callExplorer(context.sessionID, tool.name, input),
        })
      }
    })
  },
})
