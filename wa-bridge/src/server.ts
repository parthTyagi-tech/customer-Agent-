import crypto from 'node:crypto'
import http, { type IncomingMessage, type ServerResponse } from 'node:http'

import { isDirectChatJid } from './filter.js'
import { renderQrSvg } from './qr.js'

export type ConnectionState = 'connecting' | 'open' | 'close' | 'logged_out'

export interface QrState {
  qr: string | null
  updatedAt: string | null
}

export interface BridgeServerOptions {
  host: string
  port: number
  sharedSecret: string
  sendMinIntervalMs: number
  getConnectionState: () => ConnectionState
  getQrState?: () => QrState
  sendTextMessage: (chatId: string, text: string) => Promise<string | null>
}

function secretsEqual(provided: string | undefined, expected: string): boolean {
  if (!provided) return false
  const a = Buffer.from(provided, 'utf-8')
  const b = Buffer.from(expected, 'utf-8')
  if (a.length !== b.length) return false
  return crypto.timingSafeEqual(a, b)
}

function sendJson(res: ServerResponse, statusCode: number, data: Record<string, unknown>): void {
  const payload = JSON.stringify(data)
  res.writeHead(statusCode, {
    'Content-Type': 'application/json',
    'Content-Length': Buffer.byteLength(payload),
  })
  res.end(payload)
}

async function readJsonBody(req: IncomingMessage): Promise<unknown> {
  const chunks: Buffer[] = []
  for await (const chunk of req) {
    chunks.push(Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk))
  }
  const raw = Buffer.concat(chunks).toString('utf-8')
  if (!raw.trim()) {
    throw new Error('empty body')
  }
  return JSON.parse(raw)
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms)
  })
}

export class SerialRateSpacer {
  private chain: Promise<void> = Promise.resolve()
  private lastFinishedAt = 0

  constructor(private readonly minIntervalMs: number) {}

  schedule<T>(task: () => Promise<T>): Promise<T> {
    const run = async (): Promise<T> => {
      if (this.lastFinishedAt > 0 && this.minIntervalMs > 0) {
        const elapsed = Date.now() - this.lastFinishedAt
        const waitMs = this.minIntervalMs - elapsed
        if (waitMs > 0) {
          await sleep(waitMs)
        }
      }
      try {
        return await task()
      } finally {
        this.lastFinishedAt = Date.now()
      }
    }

    const result = this.chain.then(run, run)
    this.chain = result.then(
      () => undefined,
      () => undefined,
    )
    return result
  }
}

export function createBridgeServer(options: BridgeServerOptions): http.Server {
  const spacer = new SerialRateSpacer(options.sendMinIntervalMs)

  return http.createServer(async (req, res) => {
    const urlPath = req.url?.split('?', 1)[0] ?? ''

    if (req.method === 'GET' && urlPath === '/health') {
      const connection = options.getConnectionState()
      sendJson(res, 200, {
        status: 'ok',
        connection,
        connected: connection === 'open',
      })
      return
    }

    if (req.method === 'GET' && urlPath === '/qr') {
      const rawHeader = req.headers['x-bridge-secret']
      const provided = Array.isArray(rawHeader) ? rawHeader[0] : rawHeader
      if (!secretsEqual(provided, options.sharedSecret)) {
        sendJson(res, 401, { error: 'unauthorized' })
        return
      }
      const connection = options.getConnectionState()
      const qrState = options.getQrState?.() ?? { qr: null, updatedAt: null }
      const qrSvg = connection === 'open' || !qrState.qr ? null : renderQrSvg(qrState.qr)
      sendJson(res, 200, {
        status: 'ok',
        connection,
        connected: connection === 'open',
        has_qr: qrSvg !== null,
        qr_svg: qrSvg,
        updated_at: qrSvg !== null ? qrState.updatedAt : null,
      })
      return
    }

    if (req.method === 'POST' && urlPath === '/send') {
      const rawHeader = req.headers['x-bridge-secret']
      const provided = Array.isArray(rawHeader) ? rawHeader[0] : rawHeader
      if (!secretsEqual(provided, options.sharedSecret)) {
        sendJson(res, 401, { error: 'unauthorized' })
        return
      }

      let parsed: unknown
      try {
        parsed = await readJsonBody(req)
      } catch {
        sendJson(res, 400, { error: 'invalid_json' })
        return
      }

      if (!parsed || typeof parsed !== 'object') {
        sendJson(res, 400, { error: 'invalid_payload' })
        return
      }

      const body = parsed as Record<string, unknown>
      const chatId = typeof body.chat_id === 'string' ? body.chat_id.trim() : ''
      const text = typeof body.text === 'string' ? body.text.trim() : ''
      if (!chatId || !text) {
        sendJson(res, 400, { error: 'chat_id_and_text_required' })
        return
      }
      if (!isDirectChatJid(chatId)) {
        sendJson(res, 400, { error: 'direct_chat_only' })
        return
      }
      if (options.getConnectionState() !== 'open') {
        sendJson(res, 503, { error: 'whatsapp_not_connected' })
        return
      }

      try {
        const messageId = await spacer.schedule(() => options.sendTextMessage(chatId, text))
        sendJson(res, 200, { status: 'sent', message_id: messageId })
      } catch {
        sendJson(res, 502, { error: 'send_failed' })
      }
      return
    }

    sendJson(res, 404, { error: 'not_found' })
  })
}
