import fs from 'node:fs'
import path from 'node:path'

export interface BridgeConfig {
  bridgeSharedSecret: string
  backendUrl: string
  sessionDir: string
  bridgeHost: string
  bridgePort: number
  sendMinIntervalMs: number
  webhookMaxRetries: number
  webhookRetryBaseMs: number
  reconnectBaseMs: number
  reconnectMaxMs: number
}

function loadDotEnvIfPresent(envPath: string): void {
  if (!fs.existsSync(envPath)) return
  const raw = fs.readFileSync(envPath, 'utf-8')
  for (const line of raw.split('\n')) {
    const trimmed = line.trim()
    if (!trimmed || trimmed.startsWith('#')) continue
    const eqIndex = trimmed.indexOf('=')
    if (eqIndex <= 0) continue
    const key = trimmed.slice(0, eqIndex).trim()
    if (!key || process.env[key] !== undefined) continue
    let value = trimmed.slice(eqIndex + 1).trim()
    if (
      (value.startsWith('"') && value.endsWith('"') && value.length >= 2) ||
      (value.startsWith("'") && value.endsWith("'") && value.length >= 2)
    ) {
      value = value.slice(1, -1)
    }
    process.env[key] = value
  }
}

function requireNonEmpty(name: string): string {
  const value = process.env[name]?.trim()
  if (!value) {
    throw new Error(`Missing required environment variable: ${name}`)
  }
  return value
}

function parseNonNegativeInt(name: string, fallback: number): number {
  const raw = process.env[name]?.trim()
  if (!raw) return fallback
  const parsed = Number.parseInt(raw, 10)
  if (!Number.isFinite(parsed) || parsed < 0) {
    throw new Error(`${name} must be a non-negative integer`)
  }
  return parsed
}

function parsePort(bridgeUrlRaw: string | undefined, explicitPortRaw: string | undefined): number {
  if (explicitPortRaw && explicitPortRaw.trim()) {
    const port = Number.parseInt(explicitPortRaw.trim(), 10)
    if (!Number.isFinite(port) || port <= 0 || port > 65535) {
      throw new Error('BRIDGE_PORT must be a valid TCP port')
    }
    return port
  }
  if (bridgeUrlRaw && bridgeUrlRaw.trim()) {
    const parsed = new URL(bridgeUrlRaw.trim())
    if (parsed.port) {
      return Number.parseInt(parsed.port, 10)
    }
    return parsed.protocol === 'https:' ? 443 : 80
  }
  throw new Error('Either BRIDGE_PORT or BRIDGE_URL must be configured')
}

export function loadConfig(): BridgeConfig {
  const candidateEnvs = [
    path.resolve(process.cwd(), '.env'),
    path.resolve(process.cwd(), '..', '.env'),
  ]
  for (const envPath of candidateEnvs) {
    loadDotEnvIfPresent(envPath)
  }

  const backendUrl = requireNonEmpty('BACKEND_URL')
  const parsedBackend = new URL(backendUrl)
  if (parsedBackend.protocol !== 'http:' && parsedBackend.protocol !== 'https:') {
    throw new Error('BACKEND_URL must use http:// or https://')
  }

  return {
    bridgeSharedSecret: requireNonEmpty('BRIDGE_SHARED_SECRET'),
    backendUrl: backendUrl.endsWith('/') ? backendUrl.slice(0, -1) : backendUrl,
    sessionDir: requireNonEmpty('SESSION_DIR'),
    bridgeHost: process.env.BRIDGE_HOST?.trim() || '127.0.0.1',
    bridgePort: parsePort(process.env.BRIDGE_URL, process.env.BRIDGE_PORT),
    sendMinIntervalMs: parseNonNegativeInt('SEND_MIN_INTERVAL_MS', 1000),
    webhookMaxRetries: parseNonNegativeInt('WEBHOOK_MAX_RETRIES', 5),
    webhookRetryBaseMs: parseNonNegativeInt('WEBHOOK_RETRY_BASE_MS', 500),
    reconnectBaseMs: parseNonNegativeInt('RECONNECT_BASE_MS', 1000),
    reconnectMaxMs: parseNonNegativeInt('RECONNECT_MAX_MS', 30000),
  }
}
