import { Boom } from '@hapi/boom'
import makeWASocket, {
  DisconnectReason,
  downloadMediaMessage,
  fetchLatestBaileysVersion,
  useMultiFileAuthState,
  type WASocket,
} from '@whiskeysockets/baileys'
import pino from 'pino'
import qrcode from 'qrcode-terminal'

import { loadConfig } from './config.js'
import {
  extractMessageContent,
  resolveSenderPhone,
  shouldProcessUpsert,
  toIsoTimestamp,
} from './filter.js'
import { createBridgeServer, type ConnectionState } from './server.js'
import { postInboundMessage } from './webhook.js'

const config = loadConfig()
const logger = pino({
  level: process.env.LOG_LEVEL?.trim() || 'info',
  redact: {
    paths: [
      'req.headers["x-bridge-secret"]',
      'headers["X-Bridge-Secret"]',
      'headers["x-bridge-secret"]',
      'bridgeSharedSecret',
      'sharedSecret',
      'secret',
      'token',
    ],
    censor: '[REDACTED]',
  },
})

let connectionState: ConnectionState = 'connecting'
let activeSocket: WASocket | null = null
let latestQr: string | null = null
let latestQrAt: string | null = null
let reconnectAttempt = 0
let shuttingDown = false
let reconnectTimer: ReturnType<typeof setTimeout> | null = null

function scheduleReconnect(): void {
  if (shuttingDown || connectionState === 'logged_out') return
  const expDelay = config.reconnectBaseMs * 2 ** reconnectAttempt
  const delayMs = Math.min(config.reconnectMaxMs, expDelay)
  reconnectAttempt += 1
  logger.warn({ delayMs, attempt: reconnectAttempt }, 'Scheduling WhatsApp reconnect')
  reconnectTimer = setTimeout(() => {
    void startSocket()
  }, delayMs)
}

async function startSocket(): Promise<void> {
  if (shuttingDown) return
  connectionState = 'connecting'

  const { state, saveCreds } = await useMultiFileAuthState(config.sessionDir)
  const { version } = await fetchLatestBaileysVersion()

  const sock = makeWASocket({
    version,
    auth: state,
    logger: logger.child({ module: 'baileys' }),
    syncFullHistory: false,
    shouldSyncHistoryMessage: () => false,
    markOnlineOnConnect: false,
  })
  activeSocket = sock

  sock.ev.on('creds.update', saveCreds)

  // Drop history sync payloads explicitly before reading anything.
  sock.ev.on('messaging-history.set', () => {
    logger.debug('Ignored messaging-history.set sync payload')
  })

  sock.ev.on('connection.update', (update) => {
    const { connection, lastDisconnect, qr } = update

    if (qr) {
      latestQr = qr
      latestQrAt = new Date().toISOString()
      logger.info('Scan QR code below to link WhatsApp (or open /staff/wa-qr):')
      qrcode.generate(qr, { small: true })
    }

    if (connection === 'open') {
      connectionState = 'open'
      latestQr = null
      latestQrAt = null
      reconnectAttempt = 0
      logger.info('WhatsApp bridge connected')
    }

    if (connection === 'close') {
      const statusCode = (lastDisconnect?.error as Boom | undefined)?.output?.statusCode
      if (statusCode === DisconnectReason.loggedOut) {
        connectionState = 'logged_out'
        activeSocket = null
        latestQr = null
        latestQrAt = null
        logger.error('WhatsApp session logged out. Stopping reconnect; delete SESSION_DIR and re-link.')
        return
      }
      connectionState = 'close'
      activeSocket = null
      logger.warn({ statusCode }, 'WhatsApp connection closed')
      scheduleReconnect()
    }
  })

  sock.ev.on('messages.upsert', async ({ messages, type }) => {
    for (const msg of messages) {
      if (!shouldProcessUpsert(type, msg)) {
        continue
      }
      const messageId = msg.key.id
      if (!messageId) continue

      const sender = await resolveSenderPhone(
        msg.key,
        (lid) => sock.signalRepository.lidMapping.getPNForLID(lid),
      )
      if (!sender) {
        logger.error(
          { messageId, remoteJid: msg.key.remoteJid },
          'Unable to resolve sender LID/JID to E.164 phone number',
        )
        continue
      }

      const content = extractMessageContent(msg.message)
      if (!content) {
        continue
      }

      let mediaBase64: string | null = null
      if (content.needsMediaDownload) {
        try {
          const buffer = await downloadMediaMessage(
            msg,
            'buffer',
            {},
            {
              logger: sock.logger,
              reuploadRequest: sock.updateMediaMessage,
            },
          )
          mediaBase64 = buffer.toString('base64')
        } catch (err) {
          logger.error({ err, messageId, type: content.type }, 'Failed to download inbound media')
          continue
        }
      }

      try {
        await postInboundMessage(
          config.backendUrl,
          config.bridgeSharedSecret,
          {
            message_id: messageId,
            phone: sender.phone,
            chat_id: sender.chatId,
            type: content.type,
            text: content.text,
            media_base64: mediaBase64,
            media_content_type: content.mediaMimeType,
            received_at: toIsoTimestamp(msg.messageTimestamp),
          },
          {
            maxRetries: config.webhookMaxRetries,
            baseDelayMs: config.webhookRetryBaseMs,
          },
        )
      } catch (err) {
        logger.error({ err, messageId }, 'Failed to deliver inbound message to backend webhook')
      }
    }
  })
}

const server = createBridgeServer({
  host: config.bridgeHost,
  port: config.bridgePort,
  sharedSecret: config.bridgeSharedSecret,
  sendMinIntervalMs: config.sendMinIntervalMs,
  getConnectionState: () => connectionState,
  getQrState: () => ({ qr: latestQr, updatedAt: latestQrAt }),
  sendTextMessage: async (chatId: string, text: string) => {
    if (!activeSocket) {
      throw new Error('Socket not connected')
    }
    const sent = await activeSocket.sendMessage(chatId, { text })
    return sent?.key?.id ?? null
  },
})

server.listen(config.bridgePort, config.bridgeHost, () => {
  logger.info(
    { host: config.bridgeHost, port: config.bridgePort, backendUrl: config.backendUrl },
    'WhatsApp bridge HTTP server listening (local only)',
  )
  void startSocket()
})

function shutdown(signal: string): void {
  if (shuttingDown) return
  shuttingDown = true
  logger.info({ signal }, 'Shutting down WhatsApp bridge')
  if (reconnectTimer) {
    clearTimeout(reconnectTimer)
  }
  activeSocket?.end(undefined)
  server.close(() => {
    process.exit(0)
  })
}

process.on('SIGINT', () => shutdown('SIGINT'))
process.on('SIGTERM', () => shutdown('SIGTERM'))
