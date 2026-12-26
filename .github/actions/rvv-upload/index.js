// Copyright 2026 Two Sigma Open Source, LLC
// SPDX-License-Identifier: Apache-2.0

// The upload action exposes no failure code to a subsequent workflow step.
// Run its pinned distribution as a child so only its final transport error
// can authorize another upload. Never run a shell or a test in this loop.
const {spawnSync} = require('node:child_process')
const {createHash} = require('node:crypto')
const fs = require('node:fs')
const path = require('node:path')

// actions/upload-artifact v7.0.2, dist/upload/index.js (ES module).
const revision = 'cf430e030ddbb5b0abf93d22962f4752f3646cd9'
const checksum = 'c0e58b240360573e6d6c82ea1bb22deff4f85883e00211a52bd27822c3a22617'
const clientUrl = `https://raw.githubusercontent.com/actions/upload-artifact/${revision}/dist/upload/index.js`
const downloadDelays = [5000, 10000, 20000, 40000, 80000]
const retryStatuses = new Set([408, 429, 500, 502, 503, 504])
const retryCurlExits = new Set([5, 6, 7, 18, 28, 35, 52, 55, 56, 92])

function wait(milliseconds) {
  return new Promise(resolve => setTimeout(resolve, milliseconds))
}

function verify(file, expected) {
  const actual = createHash('sha256').update(fs.readFileSync(file)).digest('hex')
  if (actual !== expected) throw new Error(`SHA-256 mismatch for ${file}`)
}

async function downloadClient(file, url, expected, sleep) {
  for (let attempt = 0; ; attempt++) {
    const result = spawnSync('curl', [
      '--disable', '-fsS', '--connect-timeout', '10', '--max-time', '20',
      '--write-out', '%{http_code}', '-o', file, url,
    ], {encoding: 'utf8', stdio: ['ignore', 'pipe', 'pipe']})
    if (result.error) throw new Error(`Cannot run curl for the pinned upload-artifact client: ${result.error.message}`)

    const http = Number(result.stdout)
    if (result.status === 0 && http === 200) {
      verify(file, expected)
      return
    }
    const retry = retryCurlExits.has(result.status) ||
      (result.status === 22 && retryStatuses.has(http))
    if (!retry || attempt === downloadDelays.length) {
      const reason = result.stderr.trim().replace(/\s+/g, ' ') ||
        (http ? `HTTP ${http}` : `curl exit ${result.status}`)
      throw new Error(`Pinned upload-artifact client download failed after ${attempt + 1} attempt(s): ${reason}`)
    }
    await sleep(downloadDelays[attempt])
  }
}

function transientCode(log) {
  const errors = log.split(/\r?\n/).filter(line => line.startsWith('::error'))
  if (errors.length !== 1) return
  const message = errors[0].replace(/^::error\s*::/, '').split('%0A')[0]
  const network = /^(?:Failed to (?:Create|Finalize)Artifact: )?Unable to make request: (ECONNRESET|ETIMEDOUT|EAI_AGAIN|EHOSTUNREACH|ECONNREFUSED)$/
  const http = /^Failed to (?:Create|Finalize)Artifact: Failed to make request after \d+ attempts: Failed request: \((408|429|500|502|503|504)\)/
  return network.exec(message)?.[1] || http.exec(message)?.[1]
}

async function upload(client, temp) {
  const file = process.env.INPUT_PATH
  const output = path.join(temp, 'outputs')
  const env = {
    ...process.env,
    INPUT_NAME: path.basename(file),
    INPUT_ARCHIVE: 'false',
    INPUT_OVERWRITE: 'true',
    'INPUT_INCLUDE-HIDDEN-FILES': 'false',
    'INPUT_IF-NO-FILES-FOUND': 'error',
    GITHUB_OUTPUT: output,
  }
  for (let attempt = 1; attempt <= 2; attempt++) {
    verify(file, process.env.INPUT_SHA256)
    fs.writeFileSync(output, '')
    const result = spawnSync(process.execPath, [client], {
      // The uploader can spend 120 seconds on HTTP backoff alone.
      env, timeout: 140000, encoding: 'utf8', stdio: ['ignore', 'pipe', 'inherit'],
    })
    if (result.error) {
      if (result.stdout) process.stdout.write(result.stdout)
      throw result.error
    }
    const code = result.status === 1 && transientCode(result.stdout)
    if (attempt === 1 && code) {
      console.warn(`::warning::Artifact transfer failed (${code}). Retrying the same ZIP in five seconds.`)
      await wait(5000)
      continue
    }
    process.stdout.write(result.stdout)
    if (result.status !== 0) throw new Error('Required vector upload failed')
    fs.appendFileSync(process.env.GITHUB_OUTPUT, fs.readFileSync(output))
    return
  }
}

async function main({url = clientUrl, expected = checksum, sleep = wait} = {}) {
  const temp = fs.mkdtempSync(path.join(process.env.RUNNER_TEMP, 'rvv-upload-'))
  try {
    const client = path.join(temp, 'upload.mjs')
    await downloadClient(client, url, expected, sleep)
    await upload(client, temp)
  } finally {
    fs.rmSync(temp, {recursive: true, force: true})
  }
}

if (require.main === module) main().catch(error => {
  console.error(error.message)
  process.exitCode = 1
})
module.exports = {main, upload}
