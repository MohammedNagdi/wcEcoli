import { useLayoutEffect, useRef } from 'react'
import { useAssistant } from './AssistantProvider'
import { IS_EXPLORER } from '../../explorer/mode'
import { ModelPill } from './AssistantModelPicker'
import { AssistantIcon, AssistantNotice } from './AssistantUI'

export function AssistantComposer() {
  const a = useAssistant()
  const region = useRef<HTMLDivElement>(null)
  useLayoutEffect(() => { const el = region.current; if (!el) return; const observer = new ResizeObserver(() => el.closest<HTMLElement>('.assistant-chat')?.style.setProperty('--assistant-composer-height', `${el.offsetHeight}px`)); observer.observe(el); return () => observer.disconnect() }, [])
  const inputRef = useRef<HTMLTextAreaElement>(null)
  useLayoutEffect(() => {
    const input = inputRef.current
    if (!input) return
    input.style.height = '0px'
    input.style.height = `${Math.min(160, Math.max(48, input.scrollHeight))}px`
    input.style.overflowY = input.scrollHeight > 160 ? 'auto' : 'hidden'
  }, [a.input])
  const disabled = a.runtimeChanging || !a.input.trim() || !a.selectionAvailable || a.messageLoading || Boolean(a.messageError) || Boolean(a.interruptedTurn && !a.interruptedTurn.reconciled)
  return <div className="assistant-composer-region" ref={region}>
    {a.error && <AssistantNotice>{a.error}</AssistantNotice>}
    <form className="assistant-composer" onSubmit={e => { e.preventDefault(); void a.sendMessage() }}>
      <label htmlFor="assistant-chat-input" className="sr-only">Assistant message</label>
      <textarea ref={inputRef} id="assistant-chat-input" data-testid="assistant-input" rows={1} value={a.input} placeholder="Ask about a gene, experiment, or result…" onChange={e => a.setInput(e.target.value)} onKeyDown={e => {
        if (e.key === 'Enter' && !e.nativeEvent.isComposing && (!e.shiftKey || e.ctrlKey || e.metaKey)) { e.preventDefault(); void a.sendMessage() }
      }} />
      <div className="assistant-composer-controls">
        {IS_EXPLORER ? <ExplorerModelControls /> : <ModelPill options={a.providerModelOptions} providerId={a.selectedProviderId} model={a.selectedModel} available={a.selectionAvailable} disabled={a.sending || a.runtimeChanging} onSelect={(provider, model) => void a.selectConversationRuntime(provider, model)} />}
        {a.sending ? <button type="button" data-testid="assistant-stop" className="assistant-button" onClick={a.stopStreaming}><span aria-hidden="true">■</span> Stop response</button> : <button data-testid="assistant-send" className="assistant-button assistant-button--primary" disabled={disabled}><AssistantIcon name="arrow" size={16} /> Send</button>}
      </div>
    </form>
    {!IS_EXPLORER && <div className="assistant-composer-help">Enter to send · Shift+Enter for a new line</div>}
  </div>
}

function ExplorerModelControls() {
  const a = useAssistant()
  const models = [...(a.status?.providers.explorer_models ?? [])].sort((left, right) =>
    Number(right.available) - Number(left.available) || (left.retryAt ?? Infinity) - (right.retryAt ?? Infinity))
  const selected = models.find(model => model.id === a.preferredModel)
  const disabled = a.sending || a.runtimeChanging
  const choose = (model: string, variant = '') => void a.selectConversationRuntime('opencode', model, variant)
  return <div className="explorer-model-controls">
    <select className={a.preferredModel ? undefined : 'is-auto'} aria-label="Free model" value={a.preferredModel} disabled={disabled}
      title={selected?.name ?? 'Automatically rotate free models for new chats'}
      onChange={e => choose(e.target.value)}>
      <option value="">Auto</option>
      {a.preferredModel && !selected && <option value={a.preferredModel} disabled>{a.preferredModel} · Unavailable</option>}
      {models.map(model => {
        const retry = model.reset_known && model.retryAt
          ? new Date(model.retryAt).toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' }) : ''
        return <option key={model.id} value={model.id} disabled={!model.available}>
          {model.name.replace(/[-\s]+free$/i, '')} · {model.available ? 'Free' : retry ? 'Retry ' + retry : 'Unavailable'}
        </option>
      })}
    </select>
    {Boolean(selected?.variants.length || a.thinkingVariant) && <select aria-label="Thinking level" title="Thinking level"
      value={a.thinkingVariant} disabled={disabled || !selected?.available}
      onChange={e => choose(a.preferredModel, e.target.value)}>
      <option value="">Default thinking</option>
      {a.thinkingVariant && !selected?.variants.includes(a.thinkingVariant) &&
        <option value={a.thinkingVariant} disabled>Level unavailable</option>}
      {selected?.variants.map(level => <option key={level} value={level}>
        {level === 'xhigh' ? 'Extra high' : level[0].toUpperCase() + level.slice(1)}
      </option>)}
    </select>}
  </div>
}
