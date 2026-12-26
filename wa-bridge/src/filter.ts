import {
  isHostedLidUser,
  isJidBot,
  isJidBroadcast,
  isJidGroup,
  isJidMetaAI,
  isJidNewsletter,
  isJidStatusBroadcast,
  isLidUser,
  jidNormalizedUser,
  type WAMessage,
  type WAMessageContent,
  type WAMessageKey,
} from '@whiskeysockets/baileys'

export type InboundMessageType = 'text' | 'audio' | 'image' | 'document' | 'location' | 'interactive' | 'other'

export interface ExtractedContent {
  type: InboundMessageType
  text: string | null
  mediaMimeType: string | null
  needsMediaDownload: boolean
}

export interface ResolvedSender {
  chatId: string
  phone: string
}

export type LidToPnLookup = (lid: string) => Promise<string | null>

export function isDirectChatJid(jid: string | null | undefined): boolean {
  if (!jid || !jid.trim()) return false
  const raw = jid.trim()
  if (isJidMetaAI(raw) || isJidBot(raw)) return false
  const normalized = jidNormalizedUser(raw)
  if (!normalized) return false
  if (isJidGroup(normalized)) return false
  if (isJidStatusBroadcast(normalized)) return false
  if (isJidBroadcast(normalized)) return false
  if (isJidNewsletter(normalized)) return false
  if (isJidMetaAI(normalized)) return false
  if (isJidBot(normalized)) return false
  return true
}

export function isAnyLidJid(jid: string): boolean {
  return Boolean(isLidUser(jid) || isHostedLidUser(jid))
}

function isAllAsciiDigits(value: string): boolean {
  if (!value.length) return false
  for (let i = 0; i < value.length; i += 1) {
    const code = value.charCodeAt(i)
    if (code < 48 || code > 57) return false
  }
  return true
}

export function pnJidToE164(pnJid: string): string | null {
  const normalized = jidNormalizedUser(pnJid.trim())
  if (!normalized || isAnyLidJid(normalized) || !isDirectChatJid(normalized)) {
    return null
  }
  const atIdx = normalized.indexOf('@')
  if (atIdx <= 0) return null
  const userPart = normalized.slice(0, atIdx)
  if (!isAllAsciiDigits(userPart)) return null
  if (userPart.length < 7 || userPart.length > 15) return null
  return `+${userPart}`
}

export function shouldProcessUpsert(upsertType: string, msg: WAMessage): boolean {
  if (upsertType !== 'notify') return false
  if (!msg.key || msg.key.fromMe === true) return false
  if (msg.isGroupStatus === true) return false
  return isDirectChatJid(msg.key.remoteJid)
}

export async function resolveSenderPhone(
  key: WAMessageKey,
  getPNForLID: LidToPnLookup,
): Promise<ResolvedSender | null> {
  if (!key.remoteJid || !isDirectChatJid(key.remoteJid)) {
    return null
  }
  const normalizedRemote = jidNormalizedUser(key.remoteJid)

  if (!isAnyLidJid(normalizedRemote)) {
    const phone = pnJidToE164(normalizedRemote)
    if (!phone) return null
    return { chatId: normalizedRemote, phone }
  }

  // Baileys 7.x provides alternate PN JID directly on DMs when available.
  if (key.remoteJidAlt) {
    const altPhone = pnJidToE164(key.remoteJidAlt)
    if (altPhone) {
      return { chatId: normalizedRemote, phone: altPhone }
    }
  }

  const mappedPn = await getPNForLID(normalizedRemote)
  if (!mappedPn) return null
  const phone = pnJidToE164(mappedPn)
  if (!phone) return null
  return { chatId: normalizedRemote, phone }
}

function unwrapMessageContent(content: WAMessageContent | null | undefined): WAMessageContent | null {
  let current: WAMessageContent | null | undefined = content
  for (let depth = 0; depth < 4 && current; depth += 1) {
    if (current.ephemeralMessage?.message) {
      current = current.ephemeralMessage.message
      continue
    }
    if (current.viewOnceMessage?.message) {
      current = current.viewOnceMessage.message
      continue
    }
    if (current.viewOnceMessageV2?.message) {
      current = current.viewOnceMessageV2.message
      continue
    }
    if (current.viewOnceMessageV2Extension?.message) {
      current = current.viewOnceMessageV2Extension.message
      continue
    }
    break
  }
  return current ?? null
}

function stripMimeParameters(mimeType: string | null | undefined, fallback: string): string {
  if (!mimeType || !mimeType.trim()) return fallback
  const trimmed = mimeType.trim()
  const semiIdx = trimmed.indexOf(';')
  const base = semiIdx >= 0 ? trimmed.slice(0, semiIdx).trim() : trimmed
  return base || fallback
}

function nonEmptyOrNull(value: string | null | undefined): string | null {
  if (!value) return null
  const trimmed = value.trim()
  return trimmed.length > 0 ? trimmed : null
}

export function extractMessageContent(rawContent: WAMessageContent | null | undefined): ExtractedContent | null {
  const msg = unwrapMessageContent(rawContent)
  if (!msg) return null

  if (typeof msg.conversation === 'string') {
    const text = nonEmptyOrNull(msg.conversation)
    if (!text) return null
    return { type: 'text', text, mediaMimeType: null, needsMediaDownload: false }
  }

  if (msg.extendedTextMessage?.text) {
    const text = nonEmptyOrNull(msg.extendedTextMessage.text)
    if (!text) return null
    return { type: 'text', text, mediaMimeType: null, needsMediaDownload: false }
  }

  if (msg.audioMessage) {
    return {
      type: 'audio',
      text: null,
      mediaMimeType: stripMimeParameters(msg.audioMessage.mimetype, 'audio/ogg'),
      needsMediaDownload: true,
    }
  }

  if (msg.imageMessage) {
    return {
      type: 'image',
      text: nonEmptyOrNull(msg.imageMessage.caption),
      mediaMimeType: stripMimeParameters(msg.imageMessage.mimetype, 'image/jpeg'),
      needsMediaDownload: true,
    }
  }

  if (msg.documentMessage) {
    return {
      type: 'document',
      text: nonEmptyOrNull(msg.documentMessage.caption),
      mediaMimeType: stripMimeParameters(msg.documentMessage.mimetype, 'application/octet-stream'),
      needsMediaDownload: true,
    }
  }

  if (msg.locationMessage) {
    const lat = msg.locationMessage.degreesLatitude
    const lng = msg.locationMessage.degreesLongitude
    const label = nonEmptyOrNull(msg.locationMessage.name)
    const summary = label ? `${label} (${lat}, ${lng})` : `${lat}, ${lng}`
    return { type: 'location', text: summary, mediaMimeType: null, needsMediaDownload: false }
  }

  return { type: 'other', text: null, mediaMimeType: null, needsMediaDownload: false }
}

export function toIsoTimestamp(timestamp: unknown): string {
  if (typeof timestamp === 'number' && Number.isFinite(timestamp) && timestamp > 0) {
    return new Date(timestamp * 1000).toISOString()
  }
  if (typeof timestamp === 'bigint') {
    return new Date(Number(timestamp) * 1000).toISOString()
  }
  if (timestamp && typeof timestamp === 'object' && 'toNumber' in timestamp) {
    const maybeLong = timestamp as { toNumber: () => number }
    const seconds = maybeLong.toNumber()
    if (Number.isFinite(seconds) && seconds > 0) {
      return new Date(seconds * 1000).toISOString()
    }
  }
  return new Date().toISOString()
}
