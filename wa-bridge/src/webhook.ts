import type { InboundMessageType } from './filter.js'

export interface InboundWebhookPayload {
  message_id: string
  phone: string
  chat_id: string
  type: InboundMessageType
  text: string | null
  media_base64: string | null
  media_content_type: string | null
  received_at: string
}

export interface WebhookRetryConfig {
  maxRetries: number
  baseDelayMs: number
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => {
    setTimeout(resolve, ms)
  })
}

export async function postInboundMessage(
  backendUrl: string,
  sharedSecret: string,
  payload: InboundWebhookPayload,
  retry: WebhookRetryConfig,
): Promise<{ status: number; body: string }> {
  const endpoint = `${backendUrl}/webhook`
  const encoded = JSON.stringify(payload)

  let attempt = 0
  while (true) {
    try {
      const response = await fetch(endpoint, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Bridge-Secret': sharedSecret,
        },
        body: encoded,
      })

      const body = await response.text()
      if (response.ok) {
        return { status: response.status, body }
      }

      const retryable = response.status === 429 || response.status >= 500
      if (!retryable || attempt >= retry.maxRetries) {
        throw new Error(`Backend webhook rejected message ${payload.message_id}: HTTP ${response.status} ${body}`)
      }
    } catch (error) {
      if (error instanceof Error && error.message.startsWith('Backend webhook rejected message ')) {
        throw error
      }
      if (attempt >= retry.maxRetries) {
        throw error
      }
    }

    const expDelay = retry.baseDelayMs * 2 ** attempt
    const jitter = Math.floor(Math.random() * Math.max(1, Math.floor(retry.baseDelayMs / 2)))
    attempt += 1
    await sleep(expDelay + jitter)
  }
}
