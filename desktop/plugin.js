/**
 * Hermes Mobile Panel — Hermes Desktop & Webapp plugin (Phases 1–4).
 *
 * Plain ESM loaded uncompiled by Hermes Desktop & Hermes Webapp.
 * Allowed imports ONLY: @hermes/plugin-sdk, react, react/jsx-runtime.
 */

import {
  Badge,
  Button,
  Codicon,
  cn,
  GlyphSpinner,
  haptic,
  host,
  KEYBINDS_AREA,
  PALETTE_AREA,
  resolveSiblingWsUrl,
  StatusDot,
  Tip,
  TRANSCRIPT_DIRECTIVE_AREA,
  useValue
} from '@hermes/plugin-sdk'
import { useCallback, useEffect, useRef, useState } from 'react'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'hermes-mobile-panel'
const PANE_LOCAL_ID = 'pane'
const PANE_FULL_ID = `${ID}:${PANE_LOCAL_ID}`
const HANDOVER_DIRECTIVE = `${ID}-handover`

const FLAG_CONFIG = 1
const FLAG_KEYFRAME = 2

const QUALITY_PRESETS = {
  low: { label: '720p · 24fps', maxSize: 720, maxFps: 24, videoBitRate: 2000000 },
  balanced: { label: '1280p · 30fps', maxSize: 1280, maxFps: 30, videoBitRate: 4000000 },
  high: { label: '1600p · 60fps', maxSize: 1600, maxFps: 60, videoBitRate: 8000000 },
  native: { label: 'Native · 60fps', maxSize: 0, maxFps: 60, videoBitRate: 12000000 }
}

// Browser KeyboardEvent.key -> Android KeyEvent keycode
const SPECIAL_KEYCODES = {
  Backspace: 67,
  Enter: 66,
  Tab: 61,
  Escape: 111,
  Delete: 112,
  ArrowUp: 19,
  ArrowDown: 20,
  ArrowLeft: 21,
  ArrowRight: 22,
  Home: 122,
  End: 123,
  PageUp: 92,
  PageDown: 93
}

const META_SHIFT_ON = 1
const META_ALT_ON = 2
const META_CTRL_ON = 4096

function toHex2(n) {
  return (n & 0xff).toString(16).padStart(2, '0')
}

function formatDuration(sec) {
  const s = Math.max(0, Math.floor(sec || 0))
  const h = Math.floor(s / 3600)
  const m = Math.floor((s % 3600) / 60)
  const rem = s % 60
  if (h > 0) return `${h}:${String(m).padStart(2, '0')}:${String(rem).padStart(2, '0')}`
  return `${m}:${String(rem).padStart(2, '0')}`
}

/** Extract `avc1.PPCCLL` codec string from an Annex-B H.264 SPS NAL unit. */
function extractAvcCodecFromAnnexB(bytes) {
  for (let i = 0; i + 4 < bytes.length; i += 1) {
    let startLen = 0
    if (bytes[i] === 0 && bytes[i + 1] === 0 && bytes[i + 2] === 1) {
      startLen = 3
    } else if (
      i + 5 < bytes.length &&
      bytes[i] === 0 &&
      bytes[i + 1] === 0 &&
      bytes[i + 2] === 0 &&
      bytes[i + 3] === 1
    ) {
      startLen = 4
    }
    if (startLen > 0) {
      const nalIdx = i + startLen
      if (nalIdx + 3 < bytes.length) {
        const nalType = bytes[nalIdx] & 0x1f
        if (nalType === 7) {
          const profile = toHex2(bytes[nalIdx + 1])
          const compat = toHex2(bytes[nalIdx + 2])
          const level = toHex2(bytes[nalIdx + 3])
          return `avc1.${profile}${compat}${level}`
        }
      }
      i = nalIdx
    }
  }
  return 'avc1.42e01f'
}

function concatUint8(a, b) {
  if (!a || a.length === 0) return b
  const out = new Uint8Array(a.length + b.length)
  out.set(a, 0)
  out.set(b, a.length)
  return out
}

function readUint64BeNumber(view, offset) {
  const hi = view.getUint32(offset, false)
  const lo = view.getUint32(offset + 4, false)
  return hi * 4294967296 + lo
}

async function resolveSupportedDecoderConfig(codec) {
  const modes = ['prefer-hardware', 'no-preference', 'prefer-software']
  for (const hardwareAcceleration of modes) {
    const candidate = {
      codec,
      optimizeForLatency: true,
      hardwareAcceleration
    }
    try {
      const support = await VideoDecoder.isConfigSupported(candidate)
      if (support && support.supported) {
        return candidate
      }
    } catch {
      // Try next preference
    }
  }
  return { codec, optimizeForLatency: true }
}

/** Shared lightweight pub/sub so the status chip, side panel, settings, keybinds, and chat cards stay in sync. */
const statusListeners = new Set()
const openRequestListeners = new Set()
const closeRequestListeners = new Set()
const stateEventListeners = new Set()
const actionCommandListeners = new Set()

let sharedStatus = { connState: 'disconnected', mode: 'agent', pendingHandover: false }
let pendingOpenIntent = null

function publishSharedStatus(patch) {
  const next = { ...sharedStatus, ...patch }
  if (
    next.connState === sharedStatus.connState &&
    next.mode === sharedStatus.mode &&
    next.pendingHandover === sharedStatus.pendingHandover
  ) {
    return
  }
  sharedStatus = next
  statusListeners.forEach(fn => fn(next))
}

function useSharedStatus() {
  const [state, setState] = useState(sharedStatus)
  useEffect(() => {
    statusListeners.add(setState)
    setState(sharedStatus)
    return () => {
      statusListeners.delete(setState)
    }
  }, [])
  return state
}

function dispatchOpenIntent(payload) {
  pendingOpenIntent = payload || {}
  if (typeof host.revealPane === 'function') {
    host.revealPane(PANE_FULL_ID)
  }
  openRequestListeners.forEach(fn => fn(pendingOpenIntent))
}

function dispatchCloseIntent(payload) {
  closeRequestListeners.forEach(fn => fn(payload || {}))
}

function dispatchStateChanged(payload) {
  stateEventListeners.forEach(fn => fn(payload || {}))
}

function dispatchPanelAction(action) {
  actionCommandListeners.forEach(fn => fn(action))
}

function statusToneFor(connState, mode) {
  if (mode === 'private') return 'busy'
  if (connState === 'live') return 'ok'
  if (connState === 'connecting') return 'busy'
  if (connState === 'error') return 'err'
  return 'idle'
}

function statusLabelFor(connState) {
  if (connState === 'live') return 'Live'
  if (connState === 'connecting') return 'Connecting'
  if (connState === 'error') return 'Error'
  return 'Disconnected'
}

function modeLabelFor(mode) {
  if (mode === 'private') return 'Private'
  if (mode === 'takeover') return 'Takeover'
  return 'Agent'
}

const MODE_PRIORITY = { agent: 0, takeover: 1, private: 2 }

function listLockedDevices(snapshot) {
  const devices = snapshot?.devices || {}
  return Object.entries(devices)
    .filter(([, entry]) => entry && (entry.mode === 'private' || entry.mode === 'takeover'))
    .map(([serial, entry]) => ({ ...entry, serial: entry.serial || serial }))
    .sort((a, b) => (MODE_PRIORITY[b.mode] || 0) - (MODE_PRIORITY[a.mode] || 0) || a.serial.localeCompare(b.serial))
}

function formatDeviceLabel(serial, readyDevices) {
  if (!serial || serial === '__default__') return 'Default device (__default__)'
  const online = (readyDevices || []).find(d => d.serial === serial)
  if (online) return online.model ? `${online.model} (${online.serial})` : online.serial
  return `${serial} (offline)`
}

function resolveDeviceControlFromSnapshot(snapshot, serial) {
  const devices = snapshot?.devices || {}
  const handovers = snapshot?.handovers || {}
  const locked = listLockedDevices(snapshot)
  const devEntry = serial && devices[serial] ? devices[serial] : null
  const defEntry = devices.__default__ || null
  const hid = devEntry?.active_handover_id || defEntry?.active_handover_id || null
  let activeHandover = hid && handovers[hid] ? handovers[hid] : null
  if (!activeHandover || activeHandover.status !== 'pending') {
    activeHandover =
      Object.values(handovers).find(
        h => h && h.status === 'pending' && (!serial || h.serial === serial || h.serial === '__default__')
      ) || null
  }
  const candidates = [devEntry?.mode, defEntry?.mode, activeHandover?.mode].filter(m => m in MODE_PRIORITY)
  const strictestMode =
    candidates.sort((a, b) => (MODE_PRIORITY[b] || 0) - (MODE_PRIORITY[a] || 0))[0] || 'agent'
  const globalStrictestMode =
    [strictestMode, ...locked.map(d => d.mode)].sort((a, b) => (MODE_PRIORITY[b] || 0) - (MODE_PRIORITY[a] || 0))[0] ||
    'agent'
  const base = devEntry || defEntry || locked[0] || { active_handover_id: null }
  return { entry: { ...base, mode: strictestMode }, globalMode: globalStrictestMode, activeHandover, locked }
}

function submitToChat(sessionId, message) {
  if (!host.composer || typeof host.composer.submit !== 'function') return false
  if (sessionId && host.composer.submit(sessionId, message)) return true
  return Boolean(host.composer.submit(null, message))
}

// ---------------------------------------------------------------------------
// Main Right-Hand Mobile Panel (with Fullscreen & Floating Pop-Out support)
// ---------------------------------------------------------------------------

function MobilePanelPane({ ctx }) {
  const gatewayState = useValue(host.state.gateway)

  const [connState, setConnState] = useState('disconnected')
  const [errorMsg, setErrorMsg] = useState('')
  const [statusData, setStatusData] = useState(null)
  const [statusLoading, setStatusLoading] = useState(true)
  const [selectedSerial, setSelectedSerial] = useState(() => ctx.storage.get('selectedSerial', ''))
  const [qualityKey, setQualityKey] = useState(() => ctx.storage.get('quality', 'balanced'))

  const [controlMode, setControlMode] = useState('agent')
  const [controlSnapshot, setControlSnapshot] = useState(null)
  const [activeHandover, setActiveHandover] = useState(null)
  const [modeBusy, setModeBusy] = useState(false)

  const [deviceInfo, setDeviceInfo] = useState({ name: '', model: '', codec: '', width: 0, height: 0 })
  const [health, setHealth] = useState(null)
  const [showHealth, setShowHealth] = useState(false)
  const [displayPower, setDisplayPower] = useState(true)
  const [kbdFocused, setKbdFocused] = useState(false)
  const [isFullscreen, setIsFullscreen] = useState(false)
  const [isPoppedOut, setIsPoppedOut] = useState(false)
  const [popPos, setPopPos] = useState(() => ctx.storage.get('popPos', { x: 80, y: 60 }))
  const [sessionElapsedSec, setSessionElapsedSec] = useState(0)
  const [metrics, setMetrics] = useState({ fps: 0, rttMs: null, kbps: 0, hwAccel: '' })

  const panelRootRef = useRef(null)
  const stageRef = useRef(null)
  const canvasRef = useRef(null)
  const kbdSinkRef = useRef(null)
  const wsRef = useRef(null)
  const decoderRef = useRef(null)
  const sessionGenRef = useRef(0)
  const configPacketRef = useRef(null)
  const sawKeyframeRef = useRef(false)
  const pendingFramesRef = useRef([])
  const configuringRef = useRef(false)
  const statsRef = useRef({ frames: 0, bytes: 0, lastTick: 0, rttMs: null, hwAccel: '', connectedAt: 0 })
  const pingTimerRef = useRef(null)
  const statsTimerRef = useRef(null)
  const reconnectTimerRef = useRef(null)
  const reconnectAttemptRef = useRef(0)
  const userDisconnectedRef = useRef(false)
  const pointerDownRef = useRef(false)
  const popDragRef = useRef(null)
  const composingRef = useRef(false)
  const selectedSerialRef = useRef(selectedSerial)
  const connStateRef = useRef(connState)
  const controlModeRef = useRef(controlMode)
  const displayPowerRef = useRef(displayPower)

  selectedSerialRef.current = selectedSerial
  connStateRef.current = connState
  controlModeRef.current = controlMode
  displayPowerRef.current = displayPower

  const focusKeyboardSink = useCallback(() => {
    const sink = kbdSinkRef.current
    if (sink) {
      try {
        sink.focus({ preventScroll: true })
      } catch {
        sink.focus()
      }
    }
  }, [])

  const syncControlSnapshot = useCallback((snapshot, serial) => {
    if (!snapshot) return
    setControlSnapshot(snapshot)
    const { entry, globalMode, activeHandover: ho } = resolveDeviceControlFromSnapshot(snapshot, serial)
    const mode = entry?.mode || 'agent'
    setControlMode(mode)
    setActiveHandover(ho && ho.status === 'pending' ? ho : null)
    publishSharedStatus({ mode: globalMode || mode, pendingHandover: Boolean(ho && ho.status === 'pending') })
  }, [])

  const updateConnState = useCallback(next => {
    setConnState(next)
    publishSharedStatus({ connState: next })
  }, [])

  const stopTimers = useCallback(() => {
    if (pingTimerRef.current !== null) {
      window.clearInterval(pingTimerRef.current)
      pingTimerRef.current = null
    }
    if (statsTimerRef.current !== null) {
      window.clearInterval(statsTimerRef.current)
      statsTimerRef.current = null
    }
    if (reconnectTimerRef.current !== null) {
      window.clearTimeout(reconnectTimerRef.current)
      reconnectTimerRef.current = null
    }
  }, [])

  const sendWsJson = useCallback(obj => {
    const ws = wsRef.current
    if (!ws || ws.readyState !== WebSocket.OPEN) return false
    try {
      ws.send(JSON.stringify(obj))
      return true
    } catch {
      return false
    }
  }, [])

  const teardownStream = useCallback(
    (nextState = 'disconnected', nextError = '', { userInitiated = false } = {}) => {
      if (userInitiated) {
        userDisconnectedRef.current = true
        reconnectAttemptRef.current = 0
      }
      sessionGenRef.current += 1
      stopTimers()
      configuringRef.current = false
      pendingFramesRef.current = []
      configPacketRef.current = null
      sawKeyframeRef.current = false
      pointerDownRef.current = false
      statsRef.current.connectedAt = 0

      const ws = wsRef.current
      wsRef.current = null
      if (ws) {
        try {
          if (ws.readyState === WebSocket.OPEN) {
            ws.send(JSON.stringify({ type: 'disconnect' }))
          }
        } catch {
          // ignore
        }
        try {
          ws.close(1000, 'user_disconnect')
        } catch {
          // ignore
        }
      }

      const dec = decoderRef.current
      decoderRef.current = null
      if (dec) {
        try {
          if (dec.state !== 'closed') dec.close()
        } catch {
          // ignore
        }
      }

      setSessionElapsedSec(0)
      setMetrics({ fps: 0, rttMs: null, kbps: 0, hwAccel: '' })
      setErrorMsg(nextError)
      updateConnState(nextState)
    },
    [stopTimers, updateConnState]
  )

  const refreshStatus = useCallback(async () => {
    setStatusLoading(true)
    try {
      const data = await ctx.rest('/status', { timeoutMs: 10000 })
      setStatusData(data)
      const readyDevices = (data.devices || []).filter(d => d.state === 'device')
      const lockedDevices = data.controlState ? listLockedDevices(data.controlState) : []
      let resolvedSerial = selectedSerialRef.current
      const isCurrentlyLockedTarget = lockedDevices.some(d => d.serial === resolvedSerial)
      if (readyDevices.length > 0) {
        if (!resolvedSerial || (!readyDevices.some(d => d.serial === resolvedSerial) && !isCurrentlyLockedTarget)) {
          resolvedSerial =
            data.defaultSerial && readyDevices.some(d => d.serial === data.defaultSerial)
              ? data.defaultSerial
              : readyDevices[0].serial
          setSelectedSerial(resolvedSerial)
          ctx.storage.set('selectedSerial', resolvedSerial)
        }
      } else if (lockedDevices.length > 0 && !isCurrentlyLockedTarget) {
        resolvedSerial = lockedDevices[0].serial
        setSelectedSerial(resolvedSerial)
        ctx.storage.set('selectedSerial', resolvedSerial)
      }
      if (data.controlState) {
        syncControlSnapshot(data.controlState, resolvedSerial)
      }
      return data
    } catch (err) {
      setErrorMsg(err instanceof Error ? err.message : String(err))
      return null
    } finally {
      setStatusLoading(false)
    }
  }, [ctx, syncControlSnapshot])

  const refreshHealth = useCallback(
    async serialOverride => {
      const target = serialOverride ?? selectedSerialRef.current
      if (!target) return
      try {
        const q = `?serial=${encodeURIComponent(target)}`
        const info = await ctx.rest(`/device-info${q}`, { timeoutMs: 8000 })
        setHealth(info)
      } catch {
        // Non-fatal telemetry read
      }
    },
    [ctx]
  )

  const drawFrame = useCallback(frame => {
    try {
      const canvas = canvasRef.current
      if (!canvas) return
      const w = frame.displayWidth || frame.codedWidth
      const h = frame.displayHeight || frame.codedHeight
      if (w > 0 && h > 0 && (canvas.width !== w || canvas.height !== h)) {
        canvas.width = w
        canvas.height = h
      }
      const ctx2d = canvas.getContext('2d')
      if (ctx2d) {
        ctx2d.drawImage(frame, 0, 0, canvas.width, canvas.height)
      }
      statsRef.current.frames += 1
    } finally {
      frame.close()
    }
  }, [])

  const feedPacket = useCallback((flags, ptsUs, payload, gen) => {
    if (gen !== sessionGenRef.current) return
    const dec = decoderRef.current
    if (!dec || dec.state !== 'configured') return

    const isKeyframe = (flags & FLAG_KEYFRAME) !== 0
    if (!sawKeyframeRef.current) {
      if (!isKeyframe) return
      sawKeyframeRef.current = true
    }

    if (!isKeyframe && dec.decodeQueueSize > 6) {
      return
    }

    const chunkData = isKeyframe ? concatUint8(configPacketRef.current, payload) : payload
    try {
      dec.decode(
        new EncodedVideoChunk({
          type: isKeyframe ? 'key' : 'delta',
          timestamp: ptsUs,
          data: chunkData
        })
      )
    } catch (err) {
      if (gen === sessionGenRef.current) {
        setErrorMsg(`Decode error: ${err instanceof Error ? err.message : String(err)}`)
      }
    }
  }, [])

  const configureDecoderFromConfig = useCallback(
    async (configBytes, gen) => {
      configPacketRef.current = configBytes
      sawKeyframeRef.current = false
      const codec = extractAvcCodecFromAnnexB(configBytes)
      configuringRef.current = true
      try {
        const config = await resolveSupportedDecoderConfig(codec)
        if (gen !== sessionGenRef.current) return

        const prev = decoderRef.current
        if (prev && prev.state !== 'closed') {
          try {
            prev.close()
          } catch {
            // ignore
          }
        }

        const dec = new VideoDecoder({
          output: frame => drawFrame(frame),
          error: err => {
            if (gen === sessionGenRef.current) {
              setErrorMsg(`VideoDecoder error: ${err?.message || String(err)}`)
            }
          }
        })
        dec.configure(config)
        decoderRef.current = dec
        statsRef.current.hwAccel = config.hardwareAcceleration || 'auto'
        setDeviceInfo(prevInfo => ({ ...prevInfo, codec }))

        const queued = pendingFramesRef.current
        pendingFramesRef.current = []
        for (const item of queued) {
          feedPacket(item.flags, item.ptsUs, item.payload, gen)
        }
      } catch (err) {
        if (gen === sessionGenRef.current) {
          teardownStream('error', `WebCodecs init failed: ${err instanceof Error ? err.message : String(err)}`)
        }
      } finally {
        if (gen === sessionGenRef.current) {
          configuringRef.current = false
        }
      }
    },
    [drawFrame, feedPacket, teardownStream]
  )

  const connectRef = useRef(null)

  const connect = useCallback(
    async (overrideSerial, overrideQuality) => {
      if (typeof VideoDecoder === 'undefined') {
        teardownStream('error', 'WebCodecs VideoDecoder is unavailable in this runtime.')
        return
      }

      userDisconnectedRef.current = false
      teardownStream('connecting', '')
      const gen = sessionGenRef.current
      const targetSerial = overrideSerial ?? selectedSerialRef.current
      const preset = QUALITY_PRESETS[overrideQuality ?? qualityKey] || QUALITY_PRESETS.balanced
      const defaultScreenOff = Boolean(ctx.storage.get('defaultScreenOff', false))

      try {
        const ticketRes = await ctx.rest('/stream/ticket', {
          method: 'POST',
          body: targetSerial ? { serial: targetSerial } : {},
          timeoutMs: 15000
        })
        if (gen !== sessionGenRef.current) return

        const device = ticketRes.device || {}
        if (device.serial && device.serial !== selectedSerialRef.current) {
          setSelectedSerial(device.serial)
          ctx.storage.set('selectedSerial', device.serial)
        }

        const connectionId =
          typeof host.activeConnectionId === 'function'
            ? host.activeConnectionId()
            : host.state.connectionId?.get?.() ?? null
        const profile = host.state.profile?.get?.() ?? null
        const baseWsUrl = await resolveSiblingWsUrl(
          { connectionId, profile },
          ticketRes.wsPath || `/api/plugins/${ID}/stream`,
          { stripGatewayCredential: true }
        )
        if (gen !== sessionGenRef.current) return

        const url = new URL(baseWsUrl)
        if (device.serial) url.searchParams.set('serial', device.serial)
        if (preset.maxSize > 0) url.searchParams.set('max_size', String(preset.maxSize))
        url.searchParams.set('max_fps', String(preset.maxFps))
        url.searchParams.set('video_bit_rate', String(preset.videoBitRate))
        if (defaultScreenOff) url.searchParams.set('turn_screen_off', 'true')

        const protocols =
          Array.isArray(ticketRes.protocols) && ticketRes.protocols.length > 0
            ? ticketRes.protocols
            : ticketRes.subprotocol
              ? ['hermes-plugin-v1', ticketRes.subprotocol]
              : undefined
        const ws = protocols ? new WebSocket(url.toString(), protocols) : new WebSocket(url.toString())
        ws.binaryType = 'arraybuffer'
        wsRef.current = ws

        const nowMs = performance.now()
        statsRef.current = { frames: 0, bytes: 0, lastTick: nowMs, rttMs: null, hwAccel: '', connectedAt: Date.now() }

        ws.onopen = () => {
          if (gen !== sessionGenRef.current) {
            ws.close()
            return
          }
          reconnectAttemptRef.current = 0
          pingTimerRef.current = window.setInterval(() => {
            if (ws.readyState === WebSocket.OPEN) {
              try {
                ws.send(JSON.stringify({ type: 'ping', t: performance.now() }))
              } catch {
                // ignore
              }
            }
          }, 2500)

          statsTimerRef.current = window.setInterval(() => {
            const now = performance.now()
            const dtSec = Math.max(0.1, (now - statsRef.current.lastTick) / 1000)
            const fps = Math.round(statsRef.current.frames / dtSec)
            const kbps = Math.round((statsRef.current.bytes * 8) / 1000 / dtSec)
            statsRef.current.frames = 0
            statsRef.current.bytes = 0
            statsRef.current.lastTick = now
            if (statsRef.current.connectedAt > 0) {
              setSessionElapsedSec(Math.floor((Date.now() - statsRef.current.connectedAt) / 1000))
            }
            setMetrics({
              fps,
              kbps,
              rttMs: statsRef.current.rttMs,
              hwAccel: statsRef.current.hwAccel
            })
          }, 1000)
        }

        ws.onmessage = event => {
          if (gen !== sessionGenRef.current) return
          if (typeof event.data === 'string') {
            try {
              const msg = JSON.parse(event.data)
              if (msg.type === 'ready') {
                setDeviceInfo(prev => ({
                  ...prev,
                  name: msg.deviceName || msg.model || msg.serial || '',
                  model: msg.model || '',
                  codec: msg.codec || 'h264'
                }))
                setDisplayPower(msg.displayPower !== false)
                if (msg.controlState?.device) {
                  setControlMode(msg.controlState.device.mode || 'agent')
                  const ho = msg.controlState.activeHandover
                  setActiveHandover(ho && ho.status === 'pending' ? ho : null)
                  publishSharedStatus({
                    mode: msg.controlState.device.mode || 'agent',
                    pendingHandover: Boolean(ho && ho.status === 'pending')
                  })
                }
                updateConnState('live')
                void refreshHealth(msg.serial)
              } else if (msg.type === 'session') {
                setDeviceInfo(prev => ({
                  ...prev,
                  width: msg.width || prev.width,
                  height: msg.height || prev.height
                }))
              } else if (msg.type === 'display_power') {
                setDisplayPower(Boolean(msg.on))
              } else if (msg.type === 'pong' && typeof msg.t === 'number') {
                statsRef.current.rttMs = Math.max(0, Math.round(performance.now() - msg.t))
              } else if (msg.type === 'error') {
                teardownStream('error', msg.message || 'Stream error from backend')
              }
            } catch {
              // ignore non-JSON text
            }
            return
          }

          if (event.data instanceof ArrayBuffer) {
            const buf = event.data
            if (buf.byteLength <= 9) return
            statsRef.current.bytes += buf.byteLength
            const view = new DataView(buf)
            const flags = view.getUint8(0)
            const ptsUs = readUint64BeNumber(view, 1)
            const payload = new Uint8Array(buf, 9)

            if ((flags & FLAG_CONFIG) !== 0) {
              void configureDecoderFromConfig(payload, gen)
              return
            }

            if (configuringRef.current || !decoderRef.current || decoderRef.current.state !== 'configured') {
              if (pendingFramesRef.current.length < 16) {
                pendingFramesRef.current.push({ flags, ptsUs, payload })
              }
              return
            }

            feedPacket(flags, ptsUs, payload, gen)
          }
        }

        ws.onerror = () => {
          if (gen === sessionGenRef.current) {
            setErrorMsg('WebSocket transport error')
          }
        }

        ws.onclose = event => {
          if (gen !== sessionGenRef.current) return
          if (event.code === 1000 || userDisconnectedRef.current) {
            teardownStream('disconnected', '')
            return
          }
          if (event.code === 4000) {
            teardownStream('disconnected', 'Session moved to another viewer window.')
            return
          }
          const reason = event.reason ? ` (${event.reason})` : ''
          teardownStream('error', `Stream closed: code ${event.code}${reason}`)

          const allowAutoReconnect = ctx.storage.get('autoReconnect', true) !== false
          if (allowAutoReconnect && reconnectAttemptRef.current < 4) {
            const delayMs = Math.min(12000, 1200 * Math.pow(2, reconnectAttemptRef.current))
            reconnectAttemptRef.current += 1
            reconnectTimerRef.current = window.setTimeout(() => {
              if (!userDisconnectedRef.current && connectRef.current) {
                void connectRef.current()
              }
            }, delayMs)
          }
        }
      } catch (err) {
        if (gen === sessionGenRef.current) {
          teardownStream('error', err instanceof Error ? err.message : String(err))
        }
      }
    },
    [configureDecoderFromConfig, ctx, feedPacket, qualityKey, refreshHealth, teardownStream, updateConnState]
  )

  connectRef.current = connect

  const switchMode = useCallback(
    async (nextMode, targetSerialOverride, options = {}) => {
      setModeBusy(true)
      const targetSerial =
        targetSerialOverride !== undefined ? targetSerialOverride : selectedSerialRef.current
      try {
        const res = await ctx.rest('/mode', {
          method: 'POST',
          body: {
            serial: targetSerial,
            mode: nextMode,
            releaseAll: Boolean(options?.releaseAll)
          }
        })
        if (res?.snapshot) {
          syncControlSnapshot(res.snapshot, selectedSerialRef.current)
        } else {
          setControlMode(nextMode)
        }
      } catch (err) {
        host.notify({
          kind: 'error',
          message: `Mode change failed: ${err instanceof Error ? err.message : String(err)}`
        })
      } finally {
        setModeBusy(false)
      }
    },
    [ctx, syncControlSnapshot]
  )

  const resolveActiveHandover = useCallback(
    async action => {
      if (!activeHandover?.id) return
      setModeBusy(true)
      try {
        const res = await ctx.rest(`/handover/${encodeURIComponent(activeHandover.id)}/${action}`, {
          method: 'POST',
          body: { returnToAgent: action === 'complete' }
        })
        if (res?.snapshot) {
          syncControlSnapshot(res.snapshot, selectedSerialRef.current)
        }
        const targetSession = activeHandover.session_id || null
        if (action === 'complete') {
          const msg = `I've completed the handover (${activeHandover.id}). Control is returned to Hermes — please continue.`
          submitToChat(targetSession, msg)
        }
      } catch (err) {
        host.notify({ kind: 'error', message: err instanceof Error ? err.message : String(err) })
      } finally {
        setModeBusy(false)
      }
    },
    [activeHandover, ctx, syncControlSnapshot]
  )

  const toggleFullscreen = useCallback(async () => {
    const el = stageRef.current || panelRootRef.current
    if (!el) return
    try {
      if (document.fullscreenElement) {
        await document.exitFullscreen()
      } else if (typeof el.requestFullscreen === 'function') {
        await el.requestFullscreen()
      }
    } catch {
      // Fullscreen unavailable in this environment
    }
  }, [])

  // Fullscreen change listener
  useEffect(() => {
    const onFsChange = () => {
      setIsFullscreen(Boolean(document.fullscreenElement))
    }
    document.addEventListener('fullscreenchange', onFsChange)
    return () => {
      document.removeEventListener('fullscreenchange', onFsChange)
    }
  }, [])

  // Lifecycle, gateway events & shortcut commands
  useEffect(() => {
    void refreshStatus().then(data => {
      const hasReady = (data?.devices || []).some(d => d.state === 'device')
      if (pendingOpenIntent) {
        const intent = pendingOpenIntent
        pendingOpenIntent = null
        if (intent.autoConnect && connStateRef.current !== 'live' && connStateRef.current !== 'connecting') {
          void connectRef.current?.(intent.serial || undefined)
        }
      } else if (hasReady && ctx.storage.get('autoConnectOnOpen', false) && connStateRef.current === 'disconnected') {
        void connectRef.current?.()
      }
    })

    const onOpen = intent => {
      pendingOpenIntent = null
      void refreshStatus()
      if (intent?.autoConnect && connStateRef.current !== 'live' && connStateRef.current !== 'connecting') {
        void connectRef.current?.(intent.serial || undefined)
      }
    }
    const onClose = () => {
      teardownStream('disconnected', '', { userInitiated: true })
    }
    const onState = payload => {
      if (payload?.state) {
        syncControlSnapshot(payload.state, selectedSerialRef.current)
      } else {
        void refreshStatus()
      }
    }
    const onCommand = cmd => {
      if (cmd === 'toggle-private') {
        const next = controlModeRef.current === 'private' ? 'agent' : 'private'
        void switchMode(next)
      } else if (cmd === 'toggle-oled' && connStateRef.current === 'live') {
        sendWsJson({ type: 'display_power', on: !displayPowerRef.current })
      }
    }

    openRequestListeners.add(onOpen)
    closeRequestListeners.add(onClose)
    stateEventListeners.add(onState)
    actionCommandListeners.add(onCommand)

    const healthTimer = window.setInterval(() => {
      if (connStateRef.current === 'live') {
        void refreshHealth()
      }
    }, 30000)

    return () => {
      window.clearInterval(healthTimer)
      openRequestListeners.delete(onOpen)
      closeRequestListeners.delete(onClose)
      stateEventListeners.delete(onState)
      actionCommandListeners.delete(onCommand)
      teardownStream('disconnected', '', { userInitiated: true })
    }
  }, [ctx, refreshHealth, refreshStatus, sendWsJson, switchMode, syncControlSnapshot, teardownStream])

  // Floating pop-out drag handlers
  const onPopDragStart = useCallback(
    e => {
      if (!isPoppedOut || e.button !== 0) return
      e.preventDefault()
      const startX = e.clientX - popPos.x
      const startY = e.clientY - popPos.y
      const onMove = ev => {
        const nx = Math.max(8, Math.min(window.innerWidth - 220, ev.clientX - startX))
        const ny = Math.max(8, Math.min(window.innerHeight - 160, ev.clientY - startY))
        setPopPos({ x: nx, y: ny })
      }
      const onUp = () => {
        window.removeEventListener('pointermove', onMove)
        window.removeEventListener('pointerup', onUp)
        popDragRef.current = null
      }
      popDragRef.current = { onMove, onUp }
      window.addEventListener('pointermove', onMove)
      window.addEventListener('pointerup', onUp)
    },
    [isPoppedOut, popPos.x, popPos.y]
  )

  useEffect(() => {
    if (isPoppedOut) {
      ctx.storage.set('popPos', popPos)
    }
  }, [ctx, isPoppedOut, popPos])

  // Canvas pointer helpers
  const normalizedPoint = useCallback(e => {
    const canvas = canvasRef.current
    if (!canvas) return null
    const rect = canvas.getBoundingClientRect()
    if (rect.width <= 0 || rect.height <= 0) return null
    const nx = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width))
    const ny = Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height))
    return { x: nx, y: ny }
  }, [])

  const onCanvasPointerDown = useCallback(
    e => {
      if (connState !== 'live') return
      focusKeyboardSink()
      if (e.button === 2) {
        e.preventDefault()
        sendWsJson({ type: 'nav', action: 'back' })
        return
      }
      if (e.button !== 0) return
      const pt = normalizedPoint(e)
      if (!pt) return
      e.preventDefault()
      pointerDownRef.current = true
      try {
        e.currentTarget.setPointerCapture(e.pointerId)
      } catch {
        // ignore
      }
      sendWsJson({ type: 'touch', action: 'down', x: pt.x, y: pt.y, pressure: 1.0 })
    },
    [connState, focusKeyboardSink, normalizedPoint, sendWsJson]
  )

  const onCanvasPointerMove = useCallback(
    e => {
      if (!pointerDownRef.current || connState !== 'live') return
      const pt = normalizedPoint(e)
      if (!pt) return
      sendWsJson({ type: 'touch', action: 'move', x: pt.x, y: pt.y, pressure: 1.0 })
    },
    [connState, normalizedPoint, sendWsJson]
  )

  const onCanvasPointerUp = useCallback(
    e => {
      if (!pointerDownRef.current) return
      pointerDownRef.current = false
      const pt = normalizedPoint(e)
      try {
        if (e.currentTarget.hasPointerCapture(e.pointerId)) {
          e.currentTarget.releasePointerCapture(e.pointerId)
        }
      } catch {
        // ignore
      }
      if (pt) {
        sendWsJson({ type: 'touch', action: 'up', x: pt.x, y: pt.y, pressure: 0.0 })
      }
      focusKeyboardSink()
    },
    [focusKeyboardSink, normalizedPoint, sendWsJson]
  )

  const onCanvasWheel = useCallback(
    e => {
      if (connState !== 'live') return
      const pt = normalizedPoint(e)
      if (!pt) return
      e.preventDefault()
      const hScroll = Math.max(-16, Math.min(16, -(e.deltaX / 100) * 2))
      const vScroll = Math.max(-16, Math.min(16, -(e.deltaY / 100) * 2))
      sendWsJson({ type: 'scroll', x: pt.x, y: pt.y, hScroll, vScroll })
    },
    [connState, normalizedPoint, sendWsJson]
  )

  // Isolated keyboard sink handlers (blocks Hermes global type-to-focus & chat composer leakage!)
  const stopEventCompletely = e => {
    e.preventDefault()
    e.stopPropagation()
    if (e.nativeEvent && typeof e.nativeEvent.stopImmediatePropagation === 'function') {
      e.nativeEvent.stopImmediatePropagation()
    }
  }

  const onSinkKeyDown = useCallback(
    e => {
      if (connState !== 'live') return
      // Keep Command Palette (Ctrl/Cmd+K) and DevTools (F12) accessible
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') return
      if (e.key === 'F12') return

      if (composingRef.current || e.isComposing) {
        e.stopPropagation()
        return
      }

      const metaState =
        (e.shiftKey ? META_SHIFT_ON : 0) |
        (e.altKey ? META_ALT_ON : 0) |
        (e.ctrlKey || e.metaKey ? META_CTRL_ON : 0)

      if (e.key in SPECIAL_KEYCODES) {
        stopEventCompletely(e)
        if (e.key === 'Escape') {
          if (document.fullscreenElement) {
            void document.exitFullscreen()
          } else {
            sendWsJson({ type: 'nav', action: 'back' })
          }
        } else {
          sendWsJson({ type: 'key', keycode: SPECIAL_KEYCODES[e.key], metaState })
        }
        return
      }

      // Printable single characters: handle directly so they never sit in DOM or bubble to chat
      if (!e.ctrlKey && !e.metaKey && !e.altKey && e.key.length === 1) {
        stopEventCompletely(e)
        sendWsJson({ type: 'text', text: e.key })
        return
      }

      // Stop non-shortcut keys from leaking out of the focused sink
      if (!e.ctrlKey && !e.metaKey) {
        e.stopPropagation()
      }
    },
    [connState, sendWsJson]
  )

  const onSinkInput = useCallback(
    e => {
      if (composingRef.current) return
      const val = e.target.value
      e.target.value = ''
      if (val && connState === 'live') {
        sendWsJson({ type: 'text', text: val })
      }
    },
    [connState, sendWsJson]
  )

  const onSinkCompositionEnd = useCallback(
    e => {
      composingRef.current = false
      const val = e.data || e.target.value
      e.target.value = ''
      if (val && connState === 'live') {
        sendWsJson({ type: 'text', text: val })
      }
    },
    [connState, sendWsJson]
  )

  const onSinkPaste = useCallback(
    e => {
      if (connState !== 'live') return
      stopEventCompletely(e)
      const text = e.clipboardData?.getData('text/plain') || ''
      if (text) {
        sendWsJson({ type: 'text', text })
      }
    },
    [connState, sendWsJson]
  )

  const readyDevices = (statusData?.devices || []).filter(d => d.state === 'device')
  const hasDevice = readyDevices.length > 0
  const lockedDevices = listLockedDevices(controlSnapshot)
  const extraLockedDevices = lockedDevices.filter(
    ld => !readyDevices.some(d => d.serial === ld.serial)
  )
  const hasSelectableDevices = readyDevices.length > 0 || extraLockedDevices.length > 0
  const aspectStyle =
    deviceInfo.width > 0 && deviceInfo.height > 0 ? `${deviceInfo.width} / ${deviceInfo.height}` : '9 / 19.5'

  const panelBody = jsxs('div', {
    ref: panelRootRef,
    'data-terminal': 'true',
    className: cn(
      'flex flex-col overflow-hidden text-xs select-none',
      isPoppedOut
        ? 'fixed z-40 rounded-xl border border-(--ui-stroke-secondary) bg-(--ui-surface-primary,var(--background)) shadow-2xl'
        : 'h-full'
    ),
    style: isPoppedOut
      ? {
          left: `${popPos.x}px`,
          top: `${popPos.y}px`,
          width: '380px',
          height: '760px',
          maxWidth: '92vw',
          maxHeight: '90vh',
          resize: 'both'
        }
      : undefined,
    children: [
      // Visually-hidden editable keyboard sink (guarantees isEditableTarget === true in Hermes Desktop)
      jsx('textarea', {
        ref: kbdSinkRef,
        'aria-label': 'Android keyboard input',
        autoComplete: 'off',
        autoCorrect: 'off',
        autoCapitalize: 'off',
        spellCheck: false,
        tabIndex: -1,
        onFocus: () => setKbdFocused(true),
        onBlur: () => setKbdFocused(false),
        onKeyDown: onSinkKeyDown,
        onInput: onSinkInput,
        onCompositionStart: () => {
          composingRef.current = true
        },
        onCompositionEnd: onSinkCompositionEnd,
        onPaste: onSinkPaste,
        style: {
          position: 'fixed',
          left: '-9999px',
          top: '0px',
          width: '1px',
          height: '1px',
          opacity: 0,
          pointerEvents: 'none'
        }
      }),

      // Header bar (acts as drag handle when popped out)
      jsxs('div', {
        onPointerDown: isPoppedOut ? onPopDragStart : undefined,
        className: cn(
          'flex items-center justify-between gap-1.5 border-b border-(--ui-stroke-secondary) px-3 py-2',
          isPoppedOut && 'cursor-move'
        ),
        children: [
          jsxs('div', {
            className: 'flex min-w-0 items-center gap-2',
            children: [
              jsx(StatusDot, { tone: statusToneFor(connState, controlMode) }),
              jsx('span', {
                className: 'truncate font-medium text-foreground',
                children: deviceInfo.name || 'Android Device'
              }),
              jsx(Badge, {
                variant: connState === 'live' ? 'default' : 'secondary',
                className: 'px-1.5 py-0 text-[10px]',
                children: statusLabelFor(connState)
              })
            ]
          }),
          jsxs('div', {
            className: 'flex items-center gap-0.5',
            onPointerDown: e => e.stopPropagation(),
            children: [
              health &&
                typeof health.batteryLevel === 'number' &&
                jsx(Tip, {
                  label: `Device health (${health.batteryLevel}%${health.charging ? ' charging' : ''})`,
                  children: jsx(Button, {
                    size: 'sm',
                    variant: showHealth ? 'secondary' : 'ghost',
                    className: 'h-6 px-1.5 text-[10px]',
                    onClick: () => {
                      haptic('tap')
                      setShowHealth(v => !v)
                      void refreshHealth()
                    },
                    children: `${health.batteryLevel}%${health.charging ? '⚡' : ''}`
                  })
                }),
              !health &&
                jsx(Tip, {
                  label: 'Device health',
                  children: jsx(Button, {
                    size: 'sm',
                    variant: showHealth ? 'secondary' : 'ghost',
                    className: 'h-6 w-6 p-0',
                    onClick: () => {
                      haptic('tap')
                      setShowHealth(v => !v)
                      void refreshHealth()
                    },
                    children: jsx(Codicon, { name: 'pulse' })
                  })
                }),
              jsx(Tip, {
                label: isPoppedOut ? 'Dock back into side panel' : 'Pop out floating viewer',
                children: jsx(Button, {
                  size: 'sm',
                  variant: isPoppedOut ? 'secondary' : 'ghost',
                  className: 'h-6 w-6 p-0',
                  onClick: () => {
                    haptic('tap')
                    setIsPoppedOut(v => !v)
                  },
                  children: jsx(Codicon, { name: isPoppedOut ? 'pinned' : 'link-external' })
                })
              }),
              jsx(Tip, {
                label: isFullscreen ? 'Exit fullscreen' : 'Fullscreen viewer',
                children: jsx(Button, {
                  size: 'sm',
                  variant: 'ghost',
                  className: 'h-6 w-6 p-0',
                  onClick: () => {
                    haptic('tap')
                    void toggleFullscreen()
                  },
                  children: jsx(Codicon, { name: isFullscreen ? 'screen-normal' : 'screen-full' })
                })
              }),
              jsx(Tip, {
                label: 'Refresh ADB devices',
                children: jsx(Button, {
                  size: 'sm',
                  variant: 'ghost',
                  className: 'h-6 w-6 p-0',
                  onClick: () => {
                    haptic('tap')
                    void refreshStatus()
                  },
                  children: jsx(Codicon, { name: 'refresh' })
                })
              }),
              connState === 'live' || connState === 'connecting'
                ? jsx(Button, {
                    size: 'sm',
                    variant: 'outline',
                    className: 'ml-1 h-6 px-2 text-[11px]',
                    onClick: () => {
                      haptic('tap')
                      teardownStream('disconnected', '', { userInitiated: true })
                    },
                    children: 'Disconnect'
                  })
                : jsx(Button, {
                    size: 'sm',
                    variant: 'default',
                    className: 'ml-1 h-6 px-2 text-[11px]',
                    disabled: !hasDevice || statusLoading,
                    onClick: () => {
                      haptic('tap')
                      void connect()
                    },
                    children: connState === 'error' ? 'Reconnect' : 'Connect'
                  })
            ]
          })
        ]
      }),

      // Collapsible Device Health Drawer
      showHealth &&
        jsxs('div', {
          className:
            'grid grid-cols-2 gap-x-3 gap-y-1 border-b border-(--ui-stroke-secondary) px-3 py-2 text-[10px] text-(--ui-text-tertiary)',
          children: [
            jsx('div', {
              children: `Battery: ${
                typeof health?.batteryLevel === 'number'
                  ? `${health.batteryLevel}%${health.charging ? ' (charging)' : ''}`
                  : '—'
              }`
            }),
            jsx('div', {
              children: `Temp: ${typeof health?.batteryTempC === 'number' ? `${health.batteryTempC}°C` : '—'}`
            }),
            jsx('div', {
              children: `Android: ${health?.androidVersion ? `Android ${health.androidVersion}` : '—'}`
            }),
            jsx('div', {
              children: `Wi-Fi: ${
                health?.wifiSsid
                  ? health.wifiSsid
                  : typeof health?.wifiConnected === 'boolean'
                    ? health.wifiConnected
                      ? 'Connected'
                      : 'Off'
                    : '—'
              }`
            }),
            jsx('div', {
              children: `Phone Harness: ${
                typeof health?.phoneHarnessAvailable === 'boolean'
                  ? health.phoneHarnessAvailable
                    ? 'Installed'
                    : 'Not installed'
                  : '—'
              }`
            }),
            jsx('div', {
              children: `Session: ${connState === 'live' ? formatDuration(sessionElapsedSec) : 'Idle'}`
            }),
            jsx('div', {
              className: 'col-span-2 truncate',
              children: health?.privateMode
                ? 'Foreground app: hidden in Private Mode'
                : `Foreground app: ${health?.foregroundApp || '—'}`
            }),
            jsx('div', {
              className: 'col-span-2 truncate',
              children: `Decoder: ${deviceInfo.codec || 'h264'} (${metrics.hwAccel || 'auto'})`
            })
          ]
        }),

      // Device & quality row
      jsxs('div', {
        className: 'flex items-center gap-2 border-b border-(--ui-stroke-secondary) px-3 py-1.5',
        children: [
          jsx('select', {
            'aria-label': 'Android device',
            value: selectedSerial,
            disabled: connState === 'connecting' || !hasSelectableDevices,
            onChange: e => {
              const next = e.target.value
              setSelectedSerial(next)
              ctx.storage.set('selectedSerial', next)
              if (controlSnapshot) syncControlSnapshot(controlSnapshot, next)
              const isReady = readyDevices.some(d => d.serial === next)
              if (connState === 'live' && isReady) void connect(next, qualityKey)
            },
            className:
              'min-w-0 flex-1 rounded border border-(--ui-stroke-secondary) bg-transparent px-1.5 py-0.5 text-[11px] text-foreground focus:outline-none',
            children: !hasSelectableDevices
              ? jsx('option', { value: '', children: statusLoading ? 'Scanning ADB…' : 'No ready device' })
              : [
                  ...readyDevices.map(d =>
                    jsx(
                      'option',
                      { value: d.serial, children: d.model ? `${d.model} (${d.serial})` : d.serial },
                      d.serial
                    )
                  ),
                  ...extraLockedDevices.map(ld =>
                    jsx(
                      'option',
                      {
                        value: ld.serial,
                        children: `${formatDeviceLabel(ld.serial, readyDevices)} · ${modeLabelFor(ld.mode)}`
                      },
                      `locked:${ld.serial}`
                    )
                  )
                ]
          }),
          jsx('select', {
            'aria-label': 'Stream quality',
            value: qualityKey,
            disabled: connState === 'connecting',
            onChange: e => {
              const next = e.target.value
              setQualityKey(next)
              ctx.storage.set('quality', next)
              if (connState === 'live') void connect(selectedSerial, next)
            },
            className:
              'rounded border border-(--ui-stroke-secondary) bg-transparent px-1.5 py-0.5 text-[11px] text-foreground focus:outline-none',
            children: Object.entries(QUALITY_PRESETS).map(([k, v]) =>
              jsx('option', { value: k, children: v.label }, k)
            )
          })
        ]
      }),

      // Operating mode bar (Agent | Takeover | Private)
      jsxs('div', {
        className: 'flex items-center justify-between gap-2 border-b border-(--ui-stroke-secondary) px-3 py-1.5',
        children: [
          jsx('span', { className: 'text-[10px] font-medium text-(--ui-text-tertiary)', children: 'Control' }),
          jsxs('div', {
            className: 'flex items-center gap-1',
            children: ['agent', 'takeover', 'private'].map(m =>
              jsx(
                Button,
                {
                  size: 'sm',
                  variant: controlMode === m ? 'default' : 'ghost',
                  disabled: modeBusy,
                  className: 'h-5 px-2 text-[10px]',
                  onClick: () => {
                    haptic('tap')
                    void switchMode(m)
                  },
                  children: m === 'private' ? '🔒 Private' : modeLabelFor(m)
                },
                m
              )
            )
          })
        ]
      }),

      // Active locks list (surfaces EVERY locked device, including offline and __default__ locks)
      lockedDevices.length > 0 &&
        jsxs('div', {
          className:
            'flex flex-col gap-1 border-b border-(--ui-stroke-secondary) bg-(--ui-surface-secondary,transparent) px-3 py-1.5 text-[11px]',
          children: [
            jsxs('div', {
              className: 'flex items-center justify-between gap-2',
              children: [
                jsx('span', {
                  className: 'text-[10px] font-medium text-foreground',
                  children: `Active Locks (${lockedDevices.length})`
                }),
                lockedDevices.length > 1 &&
                  jsx(Button, {
                    size: 'sm',
                    variant: 'ghost',
                    disabled: modeBusy,
                    className: 'h-5 px-1.5 text-[10px]',
                    onClick: () => {
                      haptic('tap')
                      void switchMode('agent', '', { releaseAll: true })
                    },
                    children: 'Release all'
                  })
              ]
            }),
            ...lockedDevices.map(ld =>
              jsxs(
                'div',
                {
                  className: 'flex items-center justify-between gap-2 text-[10px]',
                  children: [
                    jsxs('div', {
                      className: 'flex min-w-0 items-center gap-1.5',
                      children: [
                        jsx(Badge, {
                          variant: ld.mode === 'private' ? 'default' : 'secondary',
                          className: 'shrink-0 px-1 py-0 text-[9px]',
                          children: ld.mode === 'private' ? '🔒 Private' : '✋ Takeover'
                        }),
                        jsx('span', {
                          className: 'truncate text-(--ui-text-tertiary)',
                          title: ld.serial,
                          children: formatDeviceLabel(ld.serial, readyDevices)
                        })
                      ]
                    }),
                    jsx(Button, {
                      size: 'sm',
                      variant: 'outline',
                      disabled: modeBusy,
                      className: 'h-5 shrink-0 px-1.5 text-[10px]',
                      onClick: () => {
                        haptic('tap')
                        void switchMode('agent', ld.serial)
                      },
                      children: 'Release'
                    })
                  ]
                },
                `lock-row:${ld.serial}`
              )
            )
          ]
        }),

      // Private / Takeover / Active Handover banner
      (controlMode !== 'agent' || activeHandover) &&
        jsxs('div', {
          className:
            'flex flex-col gap-1.5 border-b border-(--ui-stroke-secondary) bg-(--ui-surface-secondary,transparent) px-3 py-2 text-[11px]',
          children: [
            jsxs('div', {
              className: 'flex items-center justify-between gap-2',
              children: [
                jsx('span', {
                  className: 'font-medium text-foreground',
                  children:
                    controlMode === 'private'
                      ? '🔒 Private Mode — Agent locked out'
                      : '✋ Human Takeover — Agent paused'
                }),
                activeHandover &&
                  jsx(Badge, { variant: 'secondary', className: 'px-1.5 py-0 text-[9px]', children: 'Handover' })
              ]
            }),
            jsx('div', {
              className: 'text-[10px] leading-snug text-(--ui-text-tertiary)',
              children: activeHandover?.reason
                ? activeHandover.reason
                : controlMode === 'private'
                  ? 'Agent phone input, screenshots, accessibility reads, browser Python execution, and shell/code execution are blocked. Keyboard input is isolated from chat. Android secure screens render black by design — use the physical device if needed.'
                  : 'Agent phone control is paused while you operate the device manually.'
            }),
            jsxs('div', {
              className: 'flex items-center gap-1.5 pt-0.5',
              children: [
                activeHandover
                  ? jsx(Button, {
                      size: 'sm',
                      variant: 'default',
                      disabled: modeBusy,
                      className: 'h-6 px-2 text-[10px]',
                      onClick: () => {
                        haptic('tap')
                        void resolveActiveHandover('complete')
                      },
                      children: "I've finished · Return control"
                    })
                  : jsx(Button, {
                      size: 'sm',
                      variant: 'default',
                      disabled: modeBusy,
                      className: 'h-6 px-2 text-[10px]',
                      onClick: () => {
                        haptic('tap')
                        void switchMode('agent', selectedSerialRef.current || lockedDevices[0]?.serial || '')
                      },
                      children: 'Return control to Hermes'
                    }),
                activeHandover &&
                  jsx(Button, {
                    size: 'sm',
                    variant: 'ghost',
                    disabled: modeBusy,
                    className: 'h-6 px-2 text-[10px]',
                    onClick: () => {
                      haptic('tap')
                      void resolveActiveHandover('cancel')
                    },
                    children: 'Cancel'
                  })
              ]
            })
          ]
        }),

      // Fullscreen-capable interactive stage (canvas + Android nav bar)
      jsxs('div', {
        ref: stageRef,
        'data-terminal': 'true',
        className: 'flex min-h-0 flex-1 flex-col overflow-hidden bg-(--ui-surface-primary,transparent)',
        children: [
          jsxs('div', {
            className: 'relative flex min-h-0 flex-1 items-center justify-center overflow-hidden p-2',
            children: [
              jsx('canvas', {
                ref: canvasRef,
                onPointerDown: onCanvasPointerDown,
                onPointerMove: onCanvasPointerMove,
                onPointerUp: onCanvasPointerUp,
                onPointerCancel: onCanvasPointerUp,
                onWheel: onCanvasWheel,
                onContextMenu: e => e.preventDefault(),
                className: cn(
                  'max-h-full max-w-full cursor-pointer rounded-lg border shadow-sm outline-none transition-shadow',
                  kbdFocused ? 'border-(--ui-accent,var(--foreground))' : 'border-(--ui-stroke-secondary)',
                  connState !== 'live' && 'hidden'
                ),
                style: {
                  aspectRatio: aspectStyle,
                  objectFit: 'contain',
                  touchAction: 'none'
                }
              }),

              connState === 'connecting' &&
                jsxs('div', {
                  className: 'flex flex-col items-center gap-2 text-(--ui-text-tertiary)',
                  children: [jsx(GlyphSpinner, {}), jsx('div', { children: 'Starting scrcpy stream…' })]
                }),

              connState === 'disconnected' &&
                jsxs('div', {
                  className: 'flex max-w-[240px] flex-col items-center gap-2.5 text-center text-(--ui-text-tertiary)',
                  children: [
                    jsx(Codicon, { name: 'device-mobile', className: 'text-2xl opacity-70' }),
                    jsx('div', {
                      className: 'font-medium text-foreground',
                      children: hasDevice ? 'Ready to mirror' : 'No Android device detected'
                    }),
                    jsx('div', {
                      className: 'text-[11px] leading-relaxed',
                      children: hasDevice
                        ? 'Start a live interactive H.264 stream over your encrypted Hermes gateway.'
                        : statusData?.adbError ||
                          'Connect an Android device with USB debugging enabled on the Hermes host.'
                    }),
                    hasDevice &&
                      jsx(Button, {
                        size: 'sm',
                        variant: 'default',
                        onClick: () => {
                          haptic('tap')
                          void connect()
                        },
                        children: 'Connect live view'
                      })
                  ]
                }),

              connState === 'error' &&
                jsxs('div', {
                  className: 'flex max-w-[260px] flex-col items-center gap-2.5 text-center',
                  children: [
                    jsx(Codicon, { name: 'warning', className: 'text-xl text-(--ui-text-tertiary)' }),
                    jsx('div', { className: 'font-medium text-foreground', children: 'Connection interrupted' }),
                    jsx('div', {
                      className: 'break-words text-[11px] text-(--ui-text-tertiary)',
                      children: errorMsg || 'Unable to stream from the Android device.'
                    }),
                    jsx(Button, {
                      size: 'sm',
                      variant: 'default',
                      onClick: () => {
                        haptic('tap')
                        void connect()
                      },
                      children: 'Reconnect'
                    })
                  ]
                })
            ]
          }),

          // Android navigation & hardware control bar
          connState === 'live' &&
            jsxs('div', {
              className:
                'flex flex-wrap items-center justify-center gap-1 border-t border-(--ui-stroke-secondary) px-2 py-1.5',
              children: [
                jsx(Tip, {
                  label: 'Back (or right-click / Esc)',
                  children: jsx(Button, {
                    size: 'sm',
                    variant: 'ghost',
                    className: 'h-6 px-2 text-[11px]',
                    onClick: () => {
                      haptic('tap')
                      sendWsJson({ type: 'nav', action: 'back' })
                      focusKeyboardSink()
                    },
                    children: jsx(Codicon, { name: 'arrow-left' })
                  })
                }),
                jsx(Tip, {
                  label: 'Home',
                  children: jsx(Button, {
                    size: 'sm',
                    variant: 'ghost',
                    className: 'h-6 px-2 text-[11px]',
                    onClick: () => {
                      haptic('tap')
                      sendWsJson({ type: 'nav', action: 'home' })
                      focusKeyboardSink()
                    },
                    children: jsx(Codicon, { name: 'home' })
                  })
                }),
                jsx(Tip, {
                  label: 'Recent Apps',
                  children: jsx(Button, {
                    size: 'sm',
                    variant: 'ghost',
                    className: 'h-6 px-2 text-[11px]',
                    onClick: () => {
                      haptic('tap')
                      sendWsJson({ type: 'nav', action: 'recents' })
                      focusKeyboardSink()
                    },
                    children: jsx(Codicon, { name: 'layers' })
                  })
                }),
                jsx(Tip, {
                  label: 'Rotate display',
                  children: jsx(Button, {
                    size: 'sm',
                    variant: 'ghost',
                    className: 'h-6 px-2 text-[11px]',
                    onClick: () => {
                      haptic('tap')
                      sendWsJson({ type: 'nav', action: 'rotate' })
                      focusKeyboardSink()
                    },
                    children: jsx(Codicon, { name: 'sync' })
                  })
                }),
                jsx(Tip, {
                  label: displayPower
                    ? 'Turn physical phone screen off (keep mirroring)'
                    : 'Turn physical phone screen back on',
                  children: jsx(Button, {
                    size: 'sm',
                    variant: displayPower ? 'ghost' : 'secondary',
                    className: 'h-6 px-2 text-[10px]',
                    onClick: () => {
                      haptic('tap')
                      sendWsJson({ type: 'display_power', on: !displayPower })
                      focusKeyboardSink()
                    },
                    children: displayPower ? 'OLED On' : 'OLED Off'
                  })
                }),
                jsx(Tip, {
                  label: 'Wake / Power button',
                  children: jsx(Button, {
                    size: 'sm',
                    variant: 'ghost',
                    className: 'h-6 px-2 text-[11px]',
                    onClick: () => {
                      haptic('tap')
                      sendWsJson({ type: 'nav', action: 'power' })
                      focusKeyboardSink()
                    },
                    children: jsx(Codicon, { name: 'debug-start' })
                  })
                }),
                jsx(Tip, {
                  label: 'Notifications shade',
                  children: jsx(Button, {
                    size: 'sm',
                    variant: 'ghost',
                    className: 'h-6 px-2 text-[11px]',
                    onClick: () => {
                      haptic('tap')
                      sendWsJson({ type: 'nav', action: 'notifications' })
                      focusKeyboardSink()
                    },
                    children: jsx(Codicon, { name: 'bell' })
                  })
                }),
                jsx(Tip, {
                  label: 'Volume Down',
                  children: jsx(Button, {
                    size: 'sm',
                    variant: 'ghost',
                    className: 'h-6 px-1.5 text-[10px]',
                    onClick: () => {
                      haptic('tap')
                      sendWsJson({ type: 'nav', action: 'vol_down' })
                      focusKeyboardSink()
                    },
                    children: 'Vol-'
                  })
                }),
                jsx(Tip, {
                  label: 'Volume Up',
                  children: jsx(Button, {
                    size: 'sm',
                    variant: 'ghost',
                    className: 'h-6 px-1.5 text-[10px]',
                    onClick: () => {
                      haptic('tap')
                      sendWsJson({ type: 'nav', action: 'vol_up' })
                      focusKeyboardSink()
                    },
                    children: 'Vol+'
                  })
                })
              ]
            })
        ]
      }),

      // Telemetry footer
      jsxs('div', {
        className:
          'flex items-center justify-between gap-2 border-t border-(--ui-stroke-secondary) px-3 py-1.5 text-[10px] text-(--ui-text-tertiary)',
        children: [
          jsx('span', {
            className: 'truncate',
            children:
              connState === 'live'
                ? `${deviceInfo.width || '?'}×${deviceInfo.height || '?'} · ${metrics.fps} fps · ${metrics.kbps} kbps${
                    kbdFocused ? ' · ⌨ locked' : ''
                  }`
                : `gateway: ${gatewayState}`
          }),
          jsx('span', {
            className: 'shrink-0',
            children:
              connState === 'live'
                ? `${metrics.rttMs !== null ? `${metrics.rttMs} ms` : '…'} · ${formatDuration(sessionElapsedSec)}`
                : statusData?.scrcpyVersion
                  ? `scrcpy v${statusData.scrcpyVersion}`
                  : 'Mobile Panel'
          })
        ]
      })
    ]
  })

  if (!isPoppedOut) {
    return panelBody
  }

  // While popped out, leave a neat dock placeholder in the right-hand pane
  return jsxs('div', {
    className: 'flex h-full flex-col items-center justify-center gap-3 p-4 text-center text-xs text-(--ui-text-tertiary)',
    children: [
      jsx(Codicon, { name: 'link-external', className: 'text-xl opacity-70' }),
      jsx('div', { className: 'font-medium text-foreground', children: 'Mobile Panel is popped out' }),
      jsx('div', { className: 'text-[11px]', children: 'Drag the floating header to move it, or dock it back here.' }),
      jsx(Button, {
        size: 'sm',
        variant: 'outline',
        onClick: () => {
          haptic('tap')
          setIsPoppedOut(false)
        },
        children: 'Dock back into panel'
      }),
      panelBody
    ]
  })
}

// ---------------------------------------------------------------------------
// Settings Page (Settings -> Plugins -> Mobile Panel)
// ---------------------------------------------------------------------------

function MobilePanelSettings({ ctx }) {
  const [quality, setQuality] = useState(() => ctx.storage.get('quality', 'balanced'))
  const [autoConnect, setAutoConnect] = useState(() => Boolean(ctx.storage.get('autoConnectOnOpen', false)))
  const [defaultScreenOff, setDefaultScreenOff] = useState(() => Boolean(ctx.storage.get('defaultScreenOff', false)))
  const [autoReconnect, setAutoReconnect] = useState(() => ctx.storage.get('autoReconnect', true) !== false)
  const [status, setStatus] = useState(null)
  const [loading, setLoading] = useState(true)

  const refresh = useCallback(async () => {
    setLoading(true)
    try {
      const data = await ctx.rest('/status', { timeoutMs: 10000 })
      setStatus(data)
    } catch {
      setStatus(null)
    } finally {
      setLoading(false)
    }
  }, [ctx])

  useEffect(() => {
    void refresh()
  }, [refresh])

  return jsxs('div', {
    className: 'flex max-w-xl flex-col gap-5 p-4 text-sm',
    children: [
      jsxs('div', {
        className: 'flex flex-col gap-1',
        children: [
          jsx('h2', { className: 'text-base font-semibold text-foreground', children: 'Mobile Panel' }),
          jsx('p', {
            className: 'text-xs text-(--ui-text-tertiary)',
            children:
              'Client viewer preferences for live Android mirroring inside Hermes Desktop and Webapp. Server-side ADB and scrcpy defaults live under Agent settings.'
          })
        ]
      }),

      jsxs('div', {
        className: 'flex flex-col gap-3 rounded-lg border border-(--ui-stroke-secondary) p-3 text-xs',
        children: [
          jsxs('label', {
            className: 'flex items-center justify-between gap-4',
            children: [
              jsxs('div', {
                children: [
                  jsx('div', { className: 'font-medium text-foreground', children: 'Default quality profile' }),
                  jsx('div', {
                    className: 'text-[11px] text-(--ui-text-tertiary)',
                    children: 'Resolution, frame rate, and target H.264 bitrate for new streams.'
                  })
                ]
              }),
              jsx('select', {
                value: quality,
                onChange: e => {
                  const next = e.target.value
                  setQuality(next)
                  ctx.storage.set('quality', next)
                },
                className: 'rounded border border-(--ui-stroke-secondary) bg-transparent px-2 py-1 text-xs text-foreground',
                children: Object.entries(QUALITY_PRESETS).map(([k, v]) =>
                  jsx('option', { value: k, children: v.label }, k)
                )
              })
            ]
          }),

          jsxs('label', {
            className: 'flex cursor-pointer items-center justify-between gap-4 border-t border-(--ui-stroke-secondary) pt-3',
            children: [
              jsxs('div', {
                children: [
                  jsx('div', { className: 'font-medium text-foreground', children: 'Auto-connect when panel opens' }),
                  jsx('div', {
                    className: 'text-[11px] text-(--ui-text-tertiary)',
                    children: 'Start streaming immediately whenever a ready Android device is detected.'
                  })
                ]
              }),
              jsx('input', {
                type: 'checkbox',
                checked: autoConnect,
                onChange: e => {
                  setAutoConnect(e.target.checked)
                  ctx.storage.set('autoConnectOnOpen', e.target.checked)
                }
              })
            ]
          }),

          jsxs('label', {
            className: 'flex cursor-pointer items-center justify-between gap-4 border-t border-(--ui-stroke-secondary) pt-3',
            children: [
              jsxs('div', {
                children: [
                  jsx('div', {
                    className: 'font-medium text-foreground',
                    children: 'Start with physical screen off (OLED Off)'
                  }),
                  jsx('div', {
                    className: 'text-[11px] text-(--ui-text-tertiary)',
                    children: 'Powers off the phone display immediately after connecting while keeping live mirroring active.'
                  })
                ]
              }),
              jsx('input', {
                type: 'checkbox',
                checked: defaultScreenOff,
                onChange: e => {
                  setDefaultScreenOff(e.target.checked)
                  ctx.storage.set('defaultScreenOff', e.target.checked)
                }
              })
            ]
          }),

          jsxs('label', {
            className: 'flex cursor-pointer items-center justify-between gap-4 border-t border-(--ui-stroke-secondary) pt-3',
            children: [
              jsxs('div', {
                children: [
                  jsx('div', { className: 'font-medium text-foreground', children: 'Auto-reconnect on network drop' }),
                  jsx('div', {
                    className: 'text-[11px] text-(--ui-text-tertiary)',
                    children: 'Retry with exponential backoff after unexpected WebSocket interruptions.'
                  })
                ]
              }),
              jsx('input', {
                type: 'checkbox',
                checked: autoReconnect,
                onChange: e => {
                  setAutoReconnect(e.target.checked)
                  ctx.storage.set('autoReconnect', e.target.checked)
                }
              })
            ]
          })
        ]
      }),

      jsxs('div', {
        className: 'flex flex-col gap-2 rounded-lg border border-(--ui-stroke-secondary) p-3 text-xs',
        children: [
          jsxs('div', {
            className: 'flex items-center justify-between',
            children: [
              jsx('span', { className: 'font-medium text-foreground', children: 'Host Diagnostics' }),
              jsxs('div', {
                className: 'flex items-center gap-1.5',
                children: [
                  jsx(Button, {
                    size: 'sm',
                    variant: 'ghost',
                    onClick: () => void refresh(),
                    children: 'Refresh'
                  }),
                  jsx(Button, {
                    size: 'sm',
                    variant: 'default',
                    onClick: () => dispatchOpenIntent({ autoConnect: false }),
                    children: 'Open Mobile Panel'
                  })
                ]
              })
            ]
          }),
          loading
            ? jsx('div', { className: 'text-(--ui-text-tertiary)', children: 'Checking Hermes host…' })
            : status
              ? jsxs('div', {
                  className: 'grid grid-cols-2 gap-1.5 text-[11px] text-(--ui-text-tertiary)',
                  children: [
                    jsx('div', { children: `Backend: v${status.version || '?'}` }),
                    jsx('div', { children: `scrcpy-server: v${status.scrcpyVersion || '?'}` }),
                    jsx('div', { children: `ADB: ${status.adbAvailable ? 'Ready' : 'Not found'}` }),
                    jsx('div', {
                      children: `Devices: ${(status.devices || []).filter(d => d.state === 'device').length} ready`
                    })
                  ]
                })
              : jsx('div', {
                  className: 'text-[11px] text-(--ui-text-tertiary)',
                  children: 'Unable to reach /api/plugins/hermes-mobile-panel/status on the active gateway.'
                })
        ]
      })
    ]
  })
}

// ---------------------------------------------------------------------------
// Interactive Chat Transcript Handover Card (::hermes-mobile-panel-handover{id="..."})
// ---------------------------------------------------------------------------

function HandoverCard({ ctx, handoverId, sessionId }) {
  const [handover, setHandover] = useState(null)
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [err, setErr] = useState('')

  const load = useCallback(async () => {
    if (!handoverId || !/^ho_[a-f0-9]+$/i.test(handoverId)) {
      setLoading(false)
      return
    }
    try {
      const res = await ctx.rest(`/handover/${encodeURIComponent(handoverId)}`, { timeoutMs: 10000 })
      if (res?.handover) setHandover(res.handover)
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e))
    } finally {
      setLoading(false)
    }
  }, [ctx, handoverId])

  useEffect(() => {
    void load()
    const onState = payload => {
      if (payload?.handover && payload.handover.id === handoverId) {
        setHandover(payload.handover)
      } else if (payload?.state?.handovers?.[handoverId]) {
        setHandover(payload.state.handovers[handoverId])
      } else if (payload?.lockState) {
        void load()
      }
    }
    stateEventListeners.add(onState)
    return () => {
      stateEventListeners.delete(onState)
    }
  }, [handoverId, load])

  if (!handoverId || !/^ho_[a-f0-9]+$/i.test(handoverId)) {
    return null
  }

  const handleAction = async action => {
    setBusy(true)
    setErr('')
    try {
      const res = await ctx.rest(`/handover/${encodeURIComponent(handoverId)}/${action}`, {
        method: 'POST',
        body: { returnToAgent: action === 'complete' }
      })
      if (res?.handover) setHandover(res.handover)

      const targetSession = sessionId ?? handover?.session_id ?? null
      const msg =
        action === 'complete'
          ? `I've completed the handover (${handoverId}). You have control of the phone again — please continue.`
          : `I cancelled the handover (${handoverId}). Keep phone control paused until I say otherwise.`
      const sent = submitToChat(targetSession, msg)
      if (!sent && action === 'complete') {
        host.notify({ kind: 'info', message: 'Control returned to Hermes. Open the chat to continue.' })
      }
    } catch (e) {
      setErr(e instanceof Error ? e.message : String(e))
    } finally {
      setBusy(false)
    }
  }

  if (loading) {
    return jsxs('div', {
      className:
        'my-2 flex items-center gap-2 rounded-lg border border-(--ui-stroke-secondary) px-3 py-2 text-xs text-(--ui-text-tertiary)',
      children: [jsx(GlyphSpinner, {}), jsx('span', { children: 'Loading phone handover…' })]
    })
  }

  if (!handover) {
    return jsx('div', {
      className:
        'my-2 rounded-lg border border-(--ui-stroke-secondary) px-3 py-2 text-xs text-(--ui-text-tertiary)',
      children: err || `Handover ${handoverId} is no longer active.`
    })
  }

  const isPending = handover.status === 'pending'
  const isPrivate = handover.mode === 'private'

  return jsxs('div', {
    className:
      'my-2 flex max-w-md flex-col gap-2 rounded-lg border border-(--ui-stroke-secondary) p-3 text-xs',
    children: [
      jsxs('div', {
        className: 'flex items-center justify-between gap-2',
        children: [
          jsx('span', {
            className: 'font-semibold text-foreground',
            children: isPrivate ? '🔒 Your input is needed' : '✋ Manual phone control requested'
          }),
          jsx(Badge, {
            variant: isPending ? 'default' : 'secondary',
            className: 'px-1.5 py-0 text-[10px]',
            children:
              handover.status === 'pending'
                ? isPrivate
                  ? 'Private Mode'
                  : 'Takeover'
                : handover.status === 'completed'
                  ? 'Completed'
                  : handover.status === 'timed_out'
                    ? 'Timed out (paused)'
                    : 'Cancelled'
          })
        ]
      }),
      jsx('div', { className: 'text-foreground', children: handover.reason }),
      handover.instructions &&
        jsx('div', { className: 'text-[11px] text-(--ui-text-tertiary)', children: handover.instructions }),
      isPending &&
        jsx('div', {
          className: 'text-[11px] text-(--ui-text-tertiary)',
          children: isPrivate
            ? 'Agent phone interaction, screenshots, accessibility reads, and shell/code tools are locked while Private Mode is active.'
            : 'Agent phone interaction is paused while you have manual control.'
        }),
      err && jsx('div', { className: 'text-[11px] text-(--ui-text-tertiary)', children: err }),
      isPending
        ? jsxs('div', {
            className: 'flex flex-wrap items-center gap-2 pt-1',
            children: [
              jsx(Button, {
                size: 'sm',
                variant: 'default',
                disabled: busy,
                onClick: () => {
                  haptic('tap')
                  void handleAction('complete')
                },
                children: isPrivate ? "I've logged in · Return control" : 'Return control to Hermes'
              }),
              jsx(Button, {
                size: 'sm',
                variant: 'outline',
                disabled: busy,
                onClick: () => {
                  haptic('tap')
                  dispatchOpenIntent({ serial: handover.serial === '__default__' ? '' : handover.serial, autoConnect: true })
                },
                children: 'Open Phone Panel'
              }),
              jsx(Button, {
                size: 'sm',
                variant: 'ghost',
                disabled: busy,
                onClick: () => {
                  haptic('tap')
                  void handleAction('cancel')
                },
                children: 'Cancel'
              })
            ]
          })
        : jsx('div', {
            className: 'text-[11px] text-(--ui-text-tertiary)',
            children:
              handover.status === 'completed'
                ? 'Control returned to Hermes.'
                : 'Control remains safely paused in the Mobile Panel until you explicitly return it.'
          })
    ]
  })
}

// ---------------------------------------------------------------------------
// Status Bar Chip
// ---------------------------------------------------------------------------

function MobileStatusChip() {
  const { connState, mode, pendingHandover } = useSharedStatus()
  return jsx(Tip, {
    label: `Mobile Panel: ${statusLabelFor(connState)} · ${modeLabelFor(mode)} mode`,
    children: jsxs('button', {
      type: 'button',
      className: cn(
        'inline-flex h-full items-center gap-1.5 px-1.5 text-[0.6875rem] transition-colors',
        'text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground'
      ),
      onClick: () => {
        haptic('tap')
        if (typeof host.revealPane === 'function') {
          host.revealPane(PANE_FULL_ID)
        }
      },
      children: [
        jsx(StatusDot, { tone: statusToneFor(connState, mode) }),
        jsx('span', { children: mode === 'private' ? 'Phone 🔒' : pendingHandover ? 'Phone •' : 'Phone' })
      ]
    })
  })
}

export default {
  id: ID,
  name: 'Mobile Panel',
  description: 'Live Android screen mirroring, interactive control, and human-agent handover',
  register(ctx) {
    // Subscribe to backend events (panel open/close and live mode/handover updates)
    ctx.onEvent(`plugin.${ID}.panel.open`, ({ payload }) => {
      dispatchOpenIntent(payload)
    })
    ctx.onEvent(`plugin.${ID}.panel.close`, ({ payload }) => {
      dispatchCloseIntent(payload)
    })
    ctx.onEvent(`plugin.${ID}.state.changed`, ({ payload }) => {
      dispatchStateChanged(payload)
    })

    // Right-hand Mobile Panel
    ctx.register({
      id: PANE_LOCAL_ID,
      area: 'panes',
      title: 'Mobile Panel',
      data: { placement: 'right', width: '360px' },
      render: () => jsx(MobilePanelPane, { ctx })
    })

    // Status bar chip
    ctx.register({
      id: 'chip',
      area: 'statusBar.right',
      order: 135,
      render: () => jsx(MobileStatusChip, {})
    })

    // Settings -> Plugins -> Mobile Panel
    if (typeof ctx.registerSettingsPage === 'function') {
      ctx.registerSettingsPage({
        id: 'preferences',
        title: 'Mobile Panel',
        icon: 'device-mobile',
        render: () => jsx(MobilePanelSettings, { ctx })
      })
    }

    // Command palette actions
    if (PALETTE_AREA) {
      ctx.registerMany([
        {
          id: 'open-panel',
          area: PALETTE_AREA,
          data: {
            id: `${ID}:open`,
            label: 'Open Mobile Panel',
            category: 'Mobile Panel',
            onSelect: () => dispatchOpenIntent({ autoConnect: false })
          }
        },
        {
          id: 'toggle-private',
          area: PALETTE_AREA,
          data: {
            id: `${ID}:toggle-private`,
            label: 'Toggle Private Mode',
            category: 'Mobile Panel',
            onSelect: () => dispatchPanelAction('toggle-private')
          }
        },
        {
          id: 'toggle-oled',
          area: PALETTE_AREA,
          data: {
            id: `${ID}:toggle-oled`,
            label: 'Toggle Physical Phone Screen (OLED)',
            category: 'Mobile Panel',
            onSelect: () => dispatchPanelAction('toggle-oled')
          }
        }
      ])
    }

    // Native rebindable keyboard shortcuts
    if (KEYBINDS_AREA) {
      ctx.registerMany([
        {
          id: 'kb-open-panel',
          area: KEYBINDS_AREA,
          data: {
            id: `${ID}:open-panel`,
            category: 'view',
            defaults: ['mod+shift+m'],
            label: 'Open Mobile Panel',
            run: () => dispatchOpenIntent({ autoConnect: false })
          }
        },
        {
          id: 'kb-toggle-private',
          area: KEYBINDS_AREA,
          data: {
            id: `${ID}:toggle-private`,
            category: 'view',
            defaults: [],
            label: 'Mobile Panel: Toggle Private Mode',
            run: () => dispatchPanelAction('toggle-private')
          }
        },
        {
          id: 'kb-toggle-oled',
          area: KEYBINDS_AREA,
          data: {
            id: `${ID}:toggle-oled`,
            category: 'view',
            defaults: [],
            label: 'Mobile Panel: Toggle Physical Phone Screen (OLED)',
            run: () => dispatchPanelAction('toggle-oled')
          }
        }
      ])
    }

    // Inline interactive handover chat card
    if (TRANSCRIPT_DIRECTIVE_AREA) {
      ctx.register({
        id: 'handover-card',
        area: TRANSCRIPT_DIRECTIVE_AREA,
        data: {
          name: HANDOVER_DIRECTIVE,
          render: ({ attrs, sessionId }) =>
            jsx(HandoverCard, { ctx, handoverId: attrs?.id || '', sessionId })
        }
      })
    }
  }
}
