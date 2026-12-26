import assert from 'node:assert/strict'
import test from 'node:test'

import type { WAMessage } from '@whiskeysockets/baileys'

import {
  extractMessageContent,
  isDirectChatJid,
  resolveSenderPhone,
  shouldProcessUpsert,
} from './filter.js'

test('isDirectChatJid drops groups, status, broadcasts, newsletters and bots', () => {
  assert.equal(isDirectChatJid('919876543210@s.whatsapp.net'), true)
  assert.equal(isDirectChatJid('219743428550712@lid'), true)
  assert.equal(isDirectChatJid('120363000000000000@g.us'), false)
  assert.equal(isDirectChatJid('status@broadcast'), false)
  assert.equal(isDirectChatJid('123456@broadcast'), false)
  assert.equal(isDirectChatJid('120363200000000000@newsletter'), false)
  assert.equal(isDirectChatJid('13135550002@c.us'), false)
  assert.equal(isDirectChatJid(''), false)
})

test('shouldProcessUpsert enforces notify, not fromMe, and direct chats', () => {
  const directMsg = {
    key: { id: 'M1', remoteJid: '919876543210@s.whatsapp.net', fromMe: false },
  } as WAMessage

  assert.equal(shouldProcessUpsert('notify', directMsg), true)
  assert.equal(shouldProcessUpsert('append', directMsg), false)

  const ownMsg = {
    key: { id: 'M2', remoteJid: '919876543210@s.whatsapp.net', fromMe: true },
  } as WAMessage
  assert.equal(shouldProcessUpsert('notify', ownMsg), false)

  const groupMsg = {
    key: { id: 'M3', remoteJid: '120363000000000000@g.us', fromMe: false },
  } as WAMessage
  assert.equal(shouldProcessUpsert('notify', groupMsg), false)

  const statusMsg = {
    key: { id: 'M4', remoteJid: 'status@broadcast', fromMe: false },
  } as WAMessage
  assert.equal(shouldProcessUpsert('notify', statusMsg), false)
})

test('resolveSenderPhone resolves PN JID and LID via remoteJidAlt and lidMapping', async () => {
  const pnSender = await resolveSenderPhone(
    { remoteJid: '919876543210:4@s.whatsapp.net' },
    async () => null,
  )
  assert.deepEqual(pnSender, {
    chatId: '919876543210@s.whatsapp.net',
    phone: '+919876543210',
  })

  const altSender = await resolveSenderPhone(
    {
      remoteJid: '219743428550712@lid',
      remoteJidAlt: '919876543211@s.whatsapp.net',
    },
    async () => null,
  )
  assert.deepEqual(altSender, {
    chatId: '219743428550712@lid',
    phone: '+919876543211',
  })

  const mappedSender = await resolveSenderPhone(
    { remoteJid: '219743428550712@lid' },
    async (lid) => (lid === '219743428550712@lid' ? '919876543212@s.whatsapp.net' : null),
  )
  assert.deepEqual(mappedSender, {
    chatId: '219743428550712@lid',
    phone: '+919876543212',
  })

  const unknownLid = await resolveSenderPhone(
    { remoteJid: '999999999999999@lid' },
    async () => null,
  )
  assert.equal(unknownLid, null)
})

test('extractMessageContent unwraps ephemeral messages and strips mime params', () => {
  const text = extractMessageContent({
    ephemeralMessage: { message: { conversation: '  5 cases cola  ' } },
  })
  assert.deepEqual(text, {
    type: 'text',
    text: '5 cases cola',
    mediaMimeType: null,
    needsMediaDownload: false,
  })

  const audio = extractMessageContent({
    audioMessage: { mimetype: 'audio/ogg; codecs=opus' },
  })
  assert.deepEqual(audio, {
    type: 'audio',
    text: null,
    mediaMimeType: 'audio/ogg',
    needsMediaDownload: true,
  })

  const image = extractMessageContent({
    imageMessage: { mimetype: 'image/jpeg', caption: 'order list' },
  })
  assert.deepEqual(image, {
    type: 'image',
    text: 'order list',
    mediaMimeType: 'image/jpeg',
    needsMediaDownload: true,
  })
})
