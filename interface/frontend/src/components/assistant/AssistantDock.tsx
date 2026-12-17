import { useEffect, useRef, useState } from 'react'
import type { CSSProperties } from 'react'
import { useLocation } from 'react-router-dom'
import { useAssistant } from './AssistantProvider'
import { AssistantWorkbench } from './AssistantWorkbench'
import { useAssistantFocus } from './AssistantUI'

const WIDTH_KEY = 'wcecoli-explorer-assistant-width'
const DEFAULT_WIDTH = 440
const MIN_WIDTH = 340

function storedWidth() {
  try {
    const width = Number(localStorage.getItem(WIDTH_KEY))
    return Number.isFinite(width) && width >= MIN_WIDTH ? width : DEFAULT_WIDTH
  } catch { return DEFAULT_WIDTH }
}

export function AssistantDock({ besideWorkspace = false, maxWidth }: { besideWorkspace?: boolean; maxWidth?: number }) {
  const [chosenWidth, setChosenWidth] = useState(storedWidth)
  const drag = useRef<{ startX: number; startWidth: number; latestWidth: number } | null>(null)
  const maximum = Math.max(MIN_WIDTH, maxWidth ?? DEFAULT_WIDTH)
  const limit = (width: number) => Math.min(maximum, Math.max(MIN_WIDTH, Math.round(width)))
  const width = limit(chosenWidth)
  const resizable = maxWidth !== undefined && maximum > MIN_WIDTH
  const persist = (width: number) => {
    try { localStorage.setItem(WIDTH_KEY, String(width)) } catch { /* The current dock still resizes. */ }
  }
  const a = useAssistant()
  const location = useLocation()
  const onAssistantRoute = location.pathname === '/assistant'
  const wasOpen = useRef(false)
  useEffect(() => {
    if (wasOpen.current && !a.isOpen && !onAssistantRoute) requestAnimationFrame(() => document.querySelector<HTMLButtonElement>('[data-testid="assistant-dock-toggle"]')?.focus())
    wasOpen.current = a.isOpen && !onAssistantRoute
  }, [a.isOpen, onAssistantRoute])
  const panel = useRef<HTMLElement>(null)
  useAssistantFocus(panel, a.isOpen && !onAssistantRoute, a.closeAssistant, !besideWorkspace)
  useEffect(() => {
    const onKey = (event: KeyboardEvent) => {
      if (event.defaultPrevented) return
      if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === 'j' && !onAssistantRoute) { event.preventDefault(); if (a.isOpen) a.closeAssistant(); else a.openAssistant() }
      if (event.altKey && !event.ctrlKey && !event.metaKey && event.key.toLowerCase() === 'n' && !a.sending) { event.preventDefault(); if (!a.isOpen && !onAssistantRoute) a.openAssistant(); const newChat = document.querySelector<HTMLButtonElement>('.assistant-toolbar button[aria-label="New chat"]'); if (newChat) newChat.click(); else void a.startNewChat() }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [a.isOpen, a.sending, onAssistantRoute, a.closeAssistant, a.openAssistant, a.startNewChat])
  if (onAssistantRoute) return null
  return <>
    <button hidden={a.isOpen} type="button" data-testid="assistant-dock-toggle" className="assistant-launcher" aria-label="Open assistant (Ctrl+J)" onClick={() => a.openAssistant()}><span aria-hidden="true">✦</span> Assistant</button>
    {a.isOpen && <>
      {resizable && !besideWorkspace && <div className="assistant-dock-backdrop" aria-hidden="true" onClick={a.closeAssistant} />}
      <aside ref={panel} tabIndex={-1} id="assistant-dock" data-testid="assistant-dock"
        className={`${besideWorkspace ? 'assistant-side-panel' : 'assistant-modal-panel'}${resizable ? ' assistant-dock-resizable' : ''}`}
        style={resizable ? { '--assistant-dock-width': `${width}px` } as CSSProperties : undefined}
        role={besideWorkspace ? 'complementary' : 'dialog'} aria-modal={besideWorkspace ? undefined : true} aria-label="Assistant">
        {resizable && <div className="assistant-dock-resize" tabIndex={0} role="separator" aria-orientation="vertical"
          aria-label="Resize assistant width" title="Drag to resize, or use the arrow keys"
          aria-controls="assistant-dock-content" aria-valuemin={MIN_WIDTH} aria-valuemax={maximum}
          aria-valuenow={width} aria-valuetext={`${width} pixels`}
          onPointerDown={event => {
            if (event.button !== 0 || !event.isPrimary) return
            event.currentTarget.setPointerCapture(event.pointerId)
            drag.current = { startX: event.clientX, startWidth: width, latestWidth: width }
          }}
          onPointerMove={event => {
            if (!drag.current || !event.currentTarget.hasPointerCapture(event.pointerId)) return
            drag.current.latestWidth = limit(drag.current.startWidth + drag.current.startX - event.clientX)
            setChosenWidth(drag.current.latestWidth)
          }}
          onLostPointerCapture={() => {
            if (drag.current) persist(drag.current.latestWidth)
            drag.current = null
          }}
          onDoubleClick={() => { setChosenWidth(DEFAULT_WIDTH); persist(DEFAULT_WIDTH) }}
          onKeyDown={event => {
            const step = event.shiftKey ? 64 : 16
            const next = { ArrowLeft: width + step, ArrowRight: width - step, Home: MIN_WIDTH, End: maximum }[event.key]
            if (next === undefined) return
            event.preventDefault()
            setChosenWidth(limit(next))
            persist(limit(next))
          }} />}
        <div className="assistant-dock-content" id="assistant-dock-content">
          <AssistantWorkbench dock onClose={a.closeAssistant} />
        </div>
      </aside>
    </>}
  </>
}
