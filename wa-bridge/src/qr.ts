import { createRequire } from 'node:module'

interface QRCodeInstance {
  addData(data: string): void
  make(): void
  getModuleCount(): number
  isDark(row: number, col: number): boolean
}

interface QRCodeConstructor {
  new (typeNumber: number, errorCorrectLevel: number): QRCodeInstance
}

interface QRErrorCorrectLevelMap {
  L: number
}

const require = createRequire(import.meta.url)
const QRCode = require('qrcode-terminal/vendor/QRCode/index.js') as QRCodeConstructor
const QRErrorCorrectLevel = require(
  'qrcode-terminal/vendor/QRCode/QRErrorCorrectLevel.js',
) as QRErrorCorrectLevelMap

/**
 * Render a QR payload as a standards-compliant black-on-white SVG with a 4-module quiet zone.
 * Uses only numeric coordinates so no untrusted text enters the SVG markup.
 */
export function renderQrSvg(data: string, marginModules = 4): string {
  const qr = new QRCode(-1, QRErrorCorrectLevel.L)
  qr.addData(data)
  qr.make()

  const count = qr.getModuleCount()
  const total = count + marginModules * 2
  const parts: string[] = [
    `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 ${total} ${total}" width="320" height="320" shape-rendering="crispEdges">`,
    `<rect width="${total}" height="${total}" fill="#ffffff"/>`,
    '<path fill="#000000" d="',
  ]

  for (let row = 0; row < count; row += 1) {
    const y = row + marginModules
    for (let col = 0; col < count; col += 1) {
      if (qr.isDark(row, col)) {
        const x = col + marginModules
        parts.push(`M${x},${y}h1v1h-1z`)
      }
    }
  }

  parts.push('"/></svg>')
  return parts.join('')
}
