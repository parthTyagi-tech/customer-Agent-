import assert from 'node:assert/strict'
import type { AddressInfo } from 'node:net'
import test from 'node:test'

import { createBridgeServer } from './server.js'

test('bridge server handles health, auth, direct-chat check, and reply spacing', async () => {
  const sendTimestamps: number[] = []
  const sentPayloads: Array<{ chatId: string; text: string }> = []

  const server = createBridgeServer({
    host: '127.0.0.1',
    port: 0,
    sharedSecret: 'secret-value',
    sendMinIntervalMs: 80,
    getConnectionState: () => 'open',
    sendTextMessage: async (chatId, text) => {
      sendTimestamps.push(Date.now())
      sentPayloads.push({ chatId, text })
      return `SENT-${sentPayloads.length}`
    },
  })

  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', () => resolve()))
  const { port } = server.address() as AddressInfo
  const baseUrl = `http://127.0.0.1:${port}`

  try {
    // Health endpoint
    const healthRes = await fetch(`${baseUrl}/health`)
    assert.equal(healthRes.status, 200)
    const health = await healthRes.json()
    assert.deepEqual(health, { status: 'ok', connection: 'open', connected: true })

    // Wrong secret rejected
    const badSecretRes = await fetch(`${baseUrl}/send`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Bridge-Secret': 'wrong' },
      body: JSON.stringify({ chat_id: '919876543210@s.whatsapp.net', text: 'hello' }),
    })
    assert.equal(badSecretRes.status, 401)

    // Group target rejected
    const groupRes = await fetch(`${baseUrl}/send`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', 'X-Bridge-Secret': 'secret-value' },
      body: JSON.stringify({ chat_id: '120363000000000000@g.us', text: 'hello' }),
    })
    assert.equal(groupRes.status, 400)

    // Two concurrent valid sends are spaced sequentially
    const [res1, res2] = await Promise.all([
      fetch(`${baseUrl}/send`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Bridge-Secret': 'secret-value' },
        body: JSON.stringify({ chat_id: '919876543210@s.whatsapp.net', text: 'first' }),
      }),
      fetch(`${baseUrl}/send`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Bridge-Secret': 'secret-value' },
        body: JSON.stringify({ chat_id: '919876543210@s.whatsapp.net', text: 'second' }),
      }),
    ])
    assert.equal(res1.status, 200)
    assert.equal(res2.status, 200)
    assert.equal(sentPayloads.length, 2)
    assert.ok(sendTimestamps[1] - sendTimestamps[0] >= 70)
  } finally {
    await new Promise<void>((resolve, reject) =>
      server.close((err) => (err ? reject(err) : resolve())),
    )
  }
})
