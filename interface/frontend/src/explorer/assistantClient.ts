import { consumeAssistantStream } from '../api/client'
import type { AssistantMemory, AssistantStreamHandlers } from '../api/client'
import { fetchJSON } from '../api/transport'
import type {
  ExplorerModel, AssistantConfirmation, AssistantContext, AssistantConversation, AssistantFreeLimit, AssistantMessage, AssistantProvenance,
  AssistantProviderConfig, AssistantProviderModelOption, AssistantToolCall, AssistantToolExecution,
  AssistantToolPreview, AssistantToolResultEntry, PlatformStatus,
} from '../types'
import { saveDraft, type DraftKind } from './drafts'

export type { AssistantMemory } from '../api/client'
const STORAGE_KEY = 'wcecoli-explorer-assistant-v1'
const PROVIDER = 'opencode'
const DRAFT_TOOLS: Readonly<Record<string, DraftKind>> = {
  create_experiment: 'experiment', save_condition: 'condition', save_timeline: 'timeline',
  save_recipe: 'mediaRecipe', save_tf_condition: 'tfCondition',
}
function draftTool(tool: string) { return Object.prototype.hasOwnProperty.call(DRAFT_TOOLS, tool) ? DRAFT_TOOLS[tool] : undefined }
function sameArguments(first: Record<string, unknown>, second: Record<string, unknown>) {
  return JSON.stringify(first) === JSON.stringify(second)
}
type StoredMessage = AssistantMessage & { tool_results?: AssistantToolResultEntry[] }
type Chat = {
  conversation: AssistantConversation
  token?: string
  recentFailures?: string[]
  memoryCutoff?: number
  messages: StoredMessage[]
  calls: AssistantToolCall[]
  confirmations: AssistantConfirmation[]
  provenance: AssistantProvenance[]
}

function restore(): Chat[] {
  try {
    const data: unknown = JSON.parse(sessionStorage.getItem(STORAGE_KEY) || '[]')
    return Array.isArray(data) ? data.filter(item => item?.conversation && Array.isArray(item.messages)) : []
  } catch { return [] }
}

let chats = restore()
let lastId = Date.now() * 1000
const id = () => ++lastId
const now = () => new Date().toISOString()

function persist() {
  try { sessionStorage.setItem(STORAGE_KEY, JSON.stringify(chats)) } catch { /* Current tab still has in-memory history. */ }
}

function chatById(id: number) {
  const chat = chats.find(item => item.conversation.id === id)
  if (!chat) throw new Error('This conversation is unavailable in this browser tab.')
  return chat
}

function unavailable(): never { throw new Error('This action is unavailable in the public Explorer.') }

export async function getPlatformStatus(): Promise<PlatformStatus> {
  const data = await fetchJSON<{ ready: boolean; code?: string; models?: (ExplorerModel & { retry_after_seconds?: number })[] } & Partial<AssistantFreeLimit>>('/assistant/status', { cache: 'no-store' })
  const { ready } = data
  const freeLimit = data.code === 'free_limit' && typeof data.retry_after_seconds === 'number'
    ? { retry_after_seconds: data.retry_after_seconds, reset_known: Boolean(data.reset_known) }
    : undefined
  return {
    providers: {
      explorer_models: (data.models ?? []).map(({ retry_after_seconds, ...model }) => ({
        ...model, retryAt: retry_after_seconds ? Date.now() + retry_after_seconds * 1000 : undefined,
      })),
      mode: 'explorer', runtime_ready: ready, active_runtime_model: '', free_limit: freeLimit,
      active_runtime_provider_id: PROVIDER, selected_provider_id: PROVIDER,
      configured_provider_count: Number(ready), runtime_issue: '', providers: [], notes: [],
    },
    assistant: {
      state: ready ? 'ready' : 'unavailable', provider_required: true, provider_configured: ready,
      tool_execution_enabled: true, tool_preview_enabled: true, execution_enabled_tools: ['inspect_result', ...Object.keys(DRAFT_TOOLS)],
      side_effect_execution_enabled: true, db_persistence_enabled: false,
      confirmation_required_for: Object.keys(DRAFT_TOOLS), context_contract: [], visible_artifacts: [], tool_registry: [], notes: [],
    },
    distribution: {
      mode: 'explorer', runtime: 'hosted', requires_hosted_backend: true,
      artifact_bootstrap: { enabled: true, source: null, repository: null, role: 'publication' },
      paths: {}, notes: [],
    },
  }
}

export async function getAssistantProviderConfigs(): Promise<AssistantProviderConfig[]> { return [] }
export async function getAssistantProviderModelOptions(): Promise<AssistantProviderModelOption[]> { return [] }
export async function warmAssistantProvider() { return { warmed: false } }
type Preference = { model?: string; thinking_variant?: string }
export async function updateAssistantConversation(id: number, data: Preference) {
  const chat = chatById(id)
  chat.conversation = { ...chat.conversation, preferred_model: data.model, thinking_variant: data.thinking_variant }
  persist()
  return chat.conversation
}
export async function createAssistantMessage() { return unavailable() }

export async function getAssistantConversations() {
  return chats.map(chat => chat.conversation).sort((a, b) => b.updated_at.localeCompare(a.updated_at))
}

export async function createAssistantConversation(data: { title: string; assistant_surface: string } & Preference) {
  const conversation = {
    id: id(), title: data.title, assistant_surface: data.assistant_surface,
    preferred_model: data.model, thinking_variant: data.thinking_variant,
    status: 'active', provider_id: PROVIDER, model: '', created_at: now(), updated_at: now(),
  }
  chats = [{ conversation, messages: [], calls: [], confirmations: [], provenance: [] }, ...chats].slice(0, 24)
  persist()
  return conversation
}

export async function getAssistantMessages(id: number) { return chatById(id).messages }
export async function deleteAssistantConversation(id: number) {
  chats = chats.filter(chat => chat.conversation.id !== id)
  persist()
  return { deleted: true }
}
export async function renameAssistantConversation(id: number, title: string) {
  const chat = chatById(id)
  chat.conversation = { ...chat.conversation, title, updated_at: now() }
  persist()
  return chat.conversation
}

function contextForProvider(context: AssistantContext) {
  const path = context.route.split(/[?#]/, 1)[0].slice(0, 250)
  const resultId = /^\/results\/(\d+)$/.exec(path)?.[1]
  return {
    route: path,
    selected_gene: context.selected_gene?.slice(0, 100),
    selected_job: context.selected_job ?? (resultId ? Number(resultId) : undefined),
    selected_experiment: context.selected_experiment,
    selected_condition: context.selected_condition?.slice(0, 100),
    selected_variant_type: context.selected_variant_type?.slice(0, 100),
    selected_builder_section: context.selected_builder_section?.slice(0, 100),
  }
}

export async function streamAssistantMessage(
  conversationId: number, data: { content: string; context: AssistantContext },
  handlers: AssistantStreamHandlers, signal?: AbortSignal,
) {
  const chat = chatById(conversationId)
  if (data.content.length > 6000) throw new Error('Keep the message within 6,000 characters.')
  const history: { role: string; content: string }[] = []
  const latest = chat.messages.filter(item => item.id > (chat.memoryCutoff ?? 0)).slice(-22)
  let budget = 16000
  for (const message of [...latest].reverse()) {
    const content = message.content.slice(0, Math.min(6000, budget))
    if (!content) break
    history.unshift({ role: message.role, content })
    budget -= content.length
  }
  const context = contextForProvider(data.context)
  const response = await fetch('/api/assistant/chat', {
    method: 'POST', signal, headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ chat: chat.token, context,
      model_id: chat.conversation.preferred_model || undefined,
      recent_failures: chat.conversation.preferred_model ? undefined : chat.recentFailures,
      variant: chat.conversation.thinking_variant || undefined,
      messages: [...history, { role: 'user', content: data.content }] }),
  })
  const message = (role: 'user' | 'assistant', content: string): StoredMessage => ({
    id: id(), conversation_id: conversationId, role, content, status: 'stored',
    context: { ...data.context, route: context.route, page_state: null },
    created_at: now(), provider_id: role === 'user' ? '' : PROVIDER,
    model: role === 'user' ? '' : chat.conversation.model,
  })
  await consumeAssistantStream(response, {
    ...handlers,
    onError(message, details) {
      // Only influence the next Auto ordering. Never retry a manual send here.
      const tried = details?.tried_models
      chat.recentFailures = Array.isArray(tried) && tried.length ? tried : undefined
      handlers.onError?.(message, details)
    },
  }, event => {
    if (event.type === 'model' && typeof event.model === 'string' && typeof event.chat === 'string') {
      chat.token = event.chat
      chat.conversation = {
        ...chat.conversation, model: event.model,
        responding_model_id: typeof event.model_id === 'string' ? event.model_id : undefined,
        applied_variant: typeof event.variant === 'string' ? event.variant : null,
      }
      persist()
      handlers.onModel?.(event.model)
    } else if (event.type === 'reset') {
      handlers.onReset?.()
    } else if (event.type === 'done' && typeof event.content === 'string') {
      delete chat.recentFailures
      const user = message('user', data.content)
      const assistant = message('assistant', event.content)
      assistant.tool_results = Array.isArray(event.tool_results) ? event.tool_results : []
      const proposal = event.proposal as Record<string, unknown> | undefined
      chat.calls = chat.calls.map(item => item.status === 'proposed' ? { ...item, status: 'superseded' } : item)
      const tool = typeof proposal?.tool === 'string' ? proposal.tool : ''
      const proposals: AssistantToolCall[] = proposal && draftTool(tool) ? [{
        id: id(), conversation_id: conversationId, message_id: assistant.id, tool_name: tool,
        arguments: proposal, status: 'proposed',
        result: { title: proposal.name, description: proposal.description, side_effect: true, source: 'assistant' },
        created_at: now(), updated_at: now(),
      }] : []
      const completed: AssistantToolCall[] = assistant.tool_results.map(entry => ({
        id: id(), conversation_id: conversationId, message_id: assistant.id, tool_name: entry.tool_name,
        status: entry.result.error ? 'failed' : 'executed', arguments: {}, result: entry.result,
        created_at: now(), updated_at: now(),
      }))
      chat.calls = [...proposals, ...completed, ...chat.calls].slice(0, 100)
      chat.messages = [...chat.messages, user, assistant].slice(-100)
      chat.conversation = { ...chat.conversation, updated_at: now() }
      const provenanceId = id()
      chat.provenance = [{
        id: provenanceId, conversation_id: conversationId, message_id: assistant.id, provider_id: PROVIDER,
        model: assistant.model, prompt_hash: '', request: {}, response: { tool_count: completed.length },
        created_at: now(),
      }, ...chat.provenance].slice(0, 100)
      persist()
      handlers.onDone?.({
        conversation: chat.conversation, user_message: user, assistant_message: assistant,
        provenance_id: provenanceId, pending_confirmations: [], tool_calls: completed.map(row => row.id),
        proposals, tool_results: assistant.tool_results,
      })
    }
  })
}

type Filters = { conversation_id?: number; status?: string }
function filteredChats(id?: number) { return id == null ? chats : [chatById(id)] }
export async function getAssistantToolCalls(filters: Filters = {}) {
  return filteredChats(filters.conversation_id).flatMap(chat => chat.calls)
    .filter(call => !filters.status || call.status === filters.status)
}
export async function getAssistantConfirmations(filters: Filters = {}) {
  return filteredChats(filters.conversation_id).flatMap(chat => chat.confirmations)
    .filter(row => !filters.status || row.status === filters.status)
}
export async function getAssistantProvenance(filters: Filters = {}) {
  return filteredChats(filters.conversation_id).flatMap(chat => chat.provenance)
}

export async function getAssistantMemory(conversationId: number): Promise<AssistantMemory> {
  const chat = chatById(conversationId)
  const recent = chat.messages.filter(message => message.id > (chat.memoryCutoff ?? 0)).slice(-22)
  const genes = recent.flatMap(row => row.context.selected_gene ? [row.context.selected_gene] : [])
  return {
    conversation_id: conversationId, covered_up_to_message_id: chat.memoryCutoff ?? 0,
    summary: recent.length ? 'The assistant can use recent messages from this chat.' : '',
    remembered_genes: [...new Set(genes)],
    pending_confirmations: chat.confirmations.filter(row => row.status === 'pending'),
    recent_unresolved_questions: [],
  }
}

export async function clearAssistantMemory(conversationId: number) {
  const chat = chatById(conversationId)
  delete chat.token
  chat.memoryCutoff = chat.messages[chat.messages.length - 1]?.id ?? 0
  persist()
  return { cleared: true }
}

type ToolRequest = { arguments: Record<string, unknown>; context: AssistantContext }
export async function previewAssistantTool(name: string, request: ToolRequest): Promise<AssistantToolPreview> {
  const args = request.arguments
  const draft = draftTool(name)
  const job = args.job_id
  const valid = draft
    ? args.kind === draft && args.tool === name && Boolean(args.payload && typeof args.payload === 'object' && !Array.isArray(args.payload)) && typeof args.name === 'string' && args.name.trim().length > 0 && args.name.length <= 120
      && typeof args.description === 'string' && args.description.trim().length > 0 && args.description.length <= 4000
    : name === 'inspect_result' && typeof job === 'number' && Number.isSafeInteger(job) && job > 0
  const normalized = draft ? args : { job_id: job }
  return {
    tool_name: name, valid, requires_confirmation: Boolean(draft), side_effect: Boolean(draft), execution_enabled: valid,
    normalized_arguments: normalized, preview: normalized,
    warnings: draft ? ['Review the draft fields in the corresponding Explorer builder.'] : [],
    errors: valid ? [] : ['This tool or set of arguments is unavailable in Explorer.'],
  }
}

export async function createAssistantConfirmation(data: {
  action: string; payload: Record<string, unknown>; conversation_id?: number | null; tool_call_id?: number | null
}): Promise<AssistantConfirmation> {
  const chat = chatById(data.conversation_id ?? 0)
  const call = chat.calls.find(call => call.id === data.tool_call_id)
  if (!call || !draftTool(call.tool_name) || data.action !== call.tool_name || call.status !== 'proposed'
      || !sameArguments(call.arguments, data.payload)) return unavailable()
  const confirmation = {
    id: id(), conversation_id: data.conversation_id ?? null, tool_call_id: call.id, payload: data.payload,
    action: data.action, status: 'pending', note: '', created_at: now(), resolved_at: '',
  }
  chat.confirmations.unshift(confirmation)
  persist()
  return confirmation
}

export async function resolveAssistantConfirmation(id: number, data: { status: string; note?: string }) {
  const record = chats.flatMap(chat => chat.confirmations).find(row => row.id === id)
  if (!record || record.status !== 'pending' || !['approved', 'rejected'].includes(data.status)) return unavailable()
  Object.assign(record, { status: data.status, note: data.note ?? '', resolved_at: now() })
  persist()
  return { ...record }
}

export async function executeAssistantTool(name: string, data: ToolRequest & {
  conversation_id?: number | null; confirmation_id?: number | null
}): Promise<AssistantToolExecution> {
  const preview = await previewAssistantTool(name, data)
  if (!preview.valid) return unavailable()
  let result: Record<string, unknown>
  let callId: number | null = null
  if (name === 'inspect_result') {
    const job = Number(preview.normalized_arguments.job_id)
    const [metadata, series] = await Promise.all([
      fetchJSON<Record<string, unknown>>(`/jobs/${job}`),
      fetchJSON<Record<string, unknown>>(`/jobs/${job}/timeseries`),
    ])
    result = { job: metadata, summary: series.summary, links: [{ label: 'Open published result', path: `/results/${job}` }] }
  } else {
    const chat = chatById(data.conversation_id ?? 0)
    const confirmation = chat.confirmations.find(item => item.id === data.confirmation_id)
    const proposal = chat.calls.find(item => item.id === confirmation?.tool_call_id)
    const { name: title, payload } = preview.normalized_arguments
    const kind = draftTool(name)
    if (!kind || !confirmation || !proposal || proposal.status !== 'proposed' || confirmation.status !== 'approved'
        || confirmation.action !== name || !sameArguments(confirmation.payload, preview.normalized_arguments)) return unavailable()
    confirmation.status = 'saving'
    try {
      const saved = await saveDraft(kind, String(title), payload as Record<string, unknown>)
      const builder = kind === 'experiment' ? '/experiments/new' : '/environment-builder'
      result = { draft_id: saved.id, status: 'draft',
        links: [{ label: 'Open browser draft', path: `${builder}?draft=${saved.id}` }] }
      callId = id()
      confirmation.status = 'used'
      confirmation.note = `Used by assistant tool call ${callId}`
      proposal.status = 'executed'
      chat.calls.unshift({ ...proposal, id: callId, result, status: 'executed' })
      persist()
    } catch (error) {
      confirmation.status = 'approved'
      throw error
    }
  }
  return {
    tool_name: name, executed: true, status: 'executed', requires_confirmation: preview.requires_confirmation,
    confirmation_id: data.confirmation_id ?? null, tool_call_id: callId, provenance_id: null,
    normalized_arguments: preview.normalized_arguments, result, warnings: [], errors: [],
  }
}

export async function dismissAssistantToolCall(id: number, status: 'executed' | 'rejected') {
  const call = chats.flatMap(chat => chat.calls).find(row => row.id === id)
  if (!call) return unavailable()
  call.status = status
  call.updated_at = now()
  persist()
  return call
}
