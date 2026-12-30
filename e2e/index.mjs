#!/usr/bin/env node
/**
 * key-router end-to-end suite.
 *
 * Runs the real proxy (uvicorn) against an in-process fake OpenAI-compatible and
 * fake Anthropic-native upstream, using only Node built-ins. No API keys or
 * external services are needed.
 */
import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { cpSync, existsSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import http from 'node:http'
import net from 'node:net'
import os from 'node:os'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const TINY_PNG = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='

function pickPython() {
  const candidates = [
    process.env.PYTHON,
    path.join(ROOT, 'venv', 'bin', 'python'),
    path.join(ROOT, 'venv', 'Scripts', 'python.exe'),
    'python3',
    'python',
  ].filter(Boolean)
  for (const candidate of candidates) {
    if (candidate.includes(path.sep) && !existsSync(candidate)) continue
    if (candidate === 'python3' || candidate === 'python') return candidate
    return candidate
  }
  return 'python'
}

const PYTHON = pickPython()

function getFreePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer()
    server.on('error', reject)
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address()
      server.close(() => resolve(port))
    })
  })
}

function parseSse(text) {
  const events = []
  let current = { event: null, data: [] }
  const flush = () => {
    if (current.event !== null || current.data.length > 0) {
      events.push({ event: current.event, data: current.data.join('\n') })
    }
    current = { event: null, data: [] }
  }
  for (const line of text.replace(/\r\n/g, '\n').split('\n')) {
    if (line === '') {
      flush()
      continue
    }
    if (line.startsWith('event:')) current.event = line.slice(6).trim()
    else if (line.startsWith('data:')) current.data.push(line.slice(5).trimStart())
  }
  flush()
  return events
}

function jsonSseData(events) {
  return events
    .map(ev => ({ ...ev, json: (() => { try { return JSON.parse(ev.data) } catch { return null } })() }))
}

function contentOf(body) {
  if (typeof body === 'string') return [{ type: 'text', text: body }]
  if (!Array.isArray(body)) return []
  return body
}

function countImagesInAnthropicBody(body) {
  let count = 0
  for (const message of body.messages || []) {
    for (const block of contentOf(message.content)) {
      if (block?.type === 'image') count += 1
      if (block?.type === 'tool_result' && Array.isArray(block.content)) {
        count += block.content.filter(part => part?.type === 'image').length
      }
    }
  }
  return count
}

async function readBody(req) {
  const chunks = []
  for await (const chunk of req) chunks.push(chunk)
  const raw = Buffer.concat(chunks).toString('utf-8')
  if (!raw) return {}
  try { return JSON.parse(raw) } catch { return { _raw: raw } }
}

function startFakeUpstream(captured) {
  return new Promise(resolve => {
    const sendJson = (res, status, payload) => {
      res.writeHead(status, { 'Content-Type': 'application/json' })
      res.end(JSON.stringify(payload))
    }
    const sendSseOpenAI = (res, lines) => {
      res.writeHead(200, {
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-cache',
        Connection: 'keep-alive',
      })
      for (const line of lines) res.write(`data: ${JSON.stringify(line)}\n\n`)
      res.write('data: [DONE]\n\n')
      res.end()
    }
    const sendSseAnthropic = (res, events) => {
      res.writeHead(200, {
        'Content-Type': 'text/event-stream',
        'Cache-Control': 'no-cache',
        Connection: 'keep-alive',
      })
      for (const { event, data } of events) {
        res.write(`event: ${event}\ndata: ${JSON.stringify(data)}\n\n`)
      }
      res.end()
    }

    const server = http.createServer(async (req, res) => {
      const body = await readBody(req)
      captured.push({ path: req.url, headers: req.headers, body })

      if (req.method === 'GET' && req.url?.endsWith('/models')) {
        return sendJson(res, 200, {
          object: 'list',
          data: [{ id: 'text' }, { id: 'stream-text' }, { id: 'tool' }, { id: 'thinking' }, { id: 'stream-thinking' }],
        })
      }

      if (req.url === '/v1/messages') {
        return handleAnthropic(req, res, body, sendJson, sendSseAnthropic)
      }
      if (req.url === '/v1/chat/completions') {
        return handleOpenAI(req, res, body, sendJson, sendSseOpenAI)
      }
      sendJson(res, 404, { error: { message: `fake upstream: unknown path ${req.url}` } })
    })

    server.listen(0, '127.0.0.1', () => {
      resolve({ server, port: server.address().port })
    })
  })
}

function handleOpenAI(req, res, body, sendJson, sendSseOpenAI) {
  const model = String(body.model || '')
  const id = `chatcmpl-${Date.now()}-${Math.random().toString(16).slice(2, 8)}`
  const created = Math.floor(Date.now() / 1000)
  const usage = { prompt_tokens: 12, completion_tokens: 5, total_tokens: 17 }

  if (model === 'error') {
    return sendJson(res, 400, {
      error: { message: 'fake upstream 400', type: 'invalid_request_error', code: 'bad_request' },
    })
  }
  if (model === 'stream-error') {
    res.writeHead(200, { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' })
    res.write('data: {"error":{"message":"fake stream exploded","type":"server_error"}}\n\n')
    res.end()
    return
  }

  const isStream = Boolean(body.stream)
  if (isStream) {
    if (model === 'stream-tool') {
      return sendSseOpenAI(res, [
        { id, object: 'chat.completion.chunk', created, model, choices: [{ index: 0, delta: { role: 'assistant', tool_calls: [{ index: 0, id: 'call_upstream_1', type: 'function', function: { name: 'lookup', arguments: '' } }] }, finish_reason: null }] },
        { id, object: 'chat.completion.chunk', created, model, choices: [{ index: 0, delta: { tool_calls: [{ index: 0, function: { arguments: '{"q":"x"}' } }] }, finish_reason: null }] },
        { id, object: 'chat.completion.chunk', created, model, choices: [{ index: 0, delta: {}, finish_reason: 'tool_calls' }] },
        { id, object: 'chat.completion.chunk', created, model, choices: [], usage },
      ])
    }
    if (model === 'stream-thinking') {
      return sendSseOpenAI(res, [
        { id, object: 'chat.completion.chunk', created, model, choices: [{ index: 0, delta: { role: 'assistant', reasoning_content: 'thinking step ' }, finish_reason: null }] },
        { id, object: 'chat.completion.chunk', created, model, choices: [{ index: 0, delta: { content: 'streamed answer' }, finish_reason: null }] },
        { id, object: 'chat.completion.chunk', created, model, choices: [{ index: 0, delta: {}, finish_reason: 'stop' }] },
        { id, object: 'chat.completion.chunk', created, model, choices: [], usage },
      ])
    }
    return sendSseOpenAI(res, [
      { id, object: 'chat.completion.chunk', created, model, choices: [{ index: 0, delta: { role: 'assistant', content: 'streamed ' }, finish_reason: null }] },
      { id, object: 'chat.completion.chunk', created, model, choices: [{ index: 0, delta: { content: 'answer' }, finish_reason: null }] },
      { id, object: 'chat.completion.chunk', created, model, choices: [{ index: 0, delta: {}, finish_reason: 'stop' }] },
      { id, object: 'chat.completion.chunk', created, model, choices: [], usage },
    ])
  }

  if (model === 'tool') {
    return sendJson(res, 200, {
      id, object: 'chat.completion', created, model,
      choices: [{
        index: 0,
        message: {
          role: 'assistant',
          content: null,
          tool_calls: [{ id: 'call_upstream_1', type: 'function', function: { name: 'lookup', arguments: '{"q":"x"}' } }],
        },
        finish_reason: 'tool_calls',
      }],
      usage,
    })
  }
  if (model === 'thinking') {
    return sendJson(res, 200, {
      id, object: 'chat.completion', created, model,
      choices: [{
        index: 0,
        message: { role: 'assistant', content: 'answer from thinking', reasoning_content: 'thinking step' },
        finish_reason: 'stop',
      }],
      usage: { ...usage, completion_tokens_details: { reasoning_tokens: 3 } },
    })
  }
  return sendJson(res, 200, {
    id, object: 'chat.completion', created, model,
    choices: [{ index: 0, message: { role: 'assistant', content: 'openai reply' }, finish_reason: 'stop' }],
    usage,
  })
}

function handleAnthropic(req, res, body, sendJson, sendSseAnthropic) {
  const model = String(body.model || '')
  if (model === 'error') {
    return sendJson(res, 400, {
      type: 'error',
      error: { type: 'invalid_request_error', message: 'fake anthropic 400' },
    })
  }
  const isStream = Boolean(body.stream)
  const baseMessage = {
    id: 'msg_fake_1',
    type: 'message',
    role: 'assistant',
    model,
    content: [],
    stop_reason: 'end_turn',
    stop_sequence: null,
    usage: { input_tokens: 11, output_tokens: 4, cache_read_input_tokens: 0, cache_creation_input_tokens: 0 },
  }

  if (isStream) {
    const modelName = model
    if (modelName === 'stream-tool') {
      return sendSseAnthropic(res, [
        { event: 'message_start', data: { type: 'message_start', message: { ...baseMessage, model: modelName } } },
        { event: 'content_block_start', data: { type: 'content_block_start', index: 0, content_block: { type: 'tool_use', id: 'toolu_fake_1', name: 'lookup', input: {} } } },
        { event: 'content_block_delta', data: { type: 'content_block_delta', index: 0, delta: { type: 'input_json_delta', partial_json: '{"q":' } } },
        { event: 'content_block_delta', data: { type: 'content_block_delta', index: 0, delta: { type: 'input_json_delta', partial_json: '"x"}' } } },
        { event: 'content_block_stop', data: { type: 'content_block_stop', index: 0 } },
        { event: 'message_delta', data: { type: 'message_delta', delta: { stop_reason: 'tool_use', stop_sequence: null }, usage: { output_tokens: 4 } } },
        { event: 'message_stop', data: { type: 'message_stop' } },
      ])
    }
    if (modelName === 'stream-thinking') {
      return sendSseAnthropic(res, [
        { event: 'message_start', data: { type: 'message_start', message: { ...baseMessage, model: modelName } } },
        { event: 'content_block_start', data: { type: 'content_block_start', index: 0, content_block: { type: 'thinking', thinking: '', signature: '' } } },
        { event: 'content_block_delta', data: { type: 'content_block_delta', index: 0, delta: { type: 'thinking_delta', thinking: 'thinking step' } } },
        { event: 'content_block_delta', data: { type: 'content_block_delta', index: 0, delta: { type: 'signature_delta', signature: 'sig-fake' } } },
        { event: 'content_block_stop', data: { type: 'content_block_stop', index: 0 } },
        { event: 'content_block_start', data: { type: 'content_block_start', index: 1, content_block: { type: 'text', text: '' } } },
        { event: 'content_block_delta', data: { type: 'content_block_delta', index: 1, delta: { type: 'text_delta', text: 'streamed anthropic' } } },
        { event: 'content_block_stop', data: { type: 'content_block_stop', index: 1 } },
        { event: 'message_delta', data: { type: 'message_delta', delta: { stop_reason: 'end_turn', stop_sequence: null }, usage: { output_tokens: 4 } } },
        { event: 'message_stop', data: { type: 'message_stop' } },
      ])
    }
    return sendSseAnthropic(res, [
      { event: 'message_start', data: { type: 'message_start', message: { ...baseMessage, model: modelName } } },
      { event: 'content_block_start', data: { type: 'content_block_start', index: 0, content_block: { type: 'text', text: '' } } },
      { event: 'content_block_delta', data: { type: 'content_block_delta', index: 0, delta: { type: 'text_delta', text: 'streamed anthropic' } } },
      { event: 'content_block_stop', data: { type: 'content_block_stop', index: 0 } },
      { event: 'message_delta', data: { type: 'message_delta', delta: { stop_reason: 'end_turn', stop_sequence: null }, usage: { output_tokens: 4 } } },
      { event: 'message_stop', data: { type: 'message_stop' } },
    ])
  }

  if (model === 'tool') {
    return sendJson(res, 200, {
      ...baseMessage,
      content: [{ type: 'tool_use', id: 'toolu_fake_1', name: 'lookup', input: { q: 'x' } }],
      stop_reason: 'tool_use',
    })
  }
  if (model === 'thinking') {
    return sendJson(res, 200, {
      ...baseMessage,
      content: [
        { type: 'thinking', thinking: 'thinking step', signature: 'sig-fake' },
        { type: 'text', text: 'anthropic reply' },
      ],
    })
  }
  return sendJson(res, 200, {
    ...baseMessage,
    content: [{ type: 'text', text: 'anthropic reply' }],
  })
}

async function startProxy(workdir, fakePort, proxyPort) {
  const config = {
    client_models: { default_model: 'fakeopen/text', selected: ['fakeopen/text', 'fakeanth/text'] },
    custom_providers: {
      fakeopen: {
        id: 'fakeopen',
        display_name: 'Fake OpenAI',
        provider_api: 'openai_compatible',
        base_url: `http://127.0.0.1:${fakePort}/v1`,
        headers: { 'X-E2E': 'openai' },
        models: ['text', 'stream-text', 'tool', 'stream-tool', 'thinking', 'stream-thinking', 'error', 'stream-error'].map(id => ({
          id, name: id, reasoning: true, image: true,
        })),
      },
      fakeanth: {
        id: 'fakeanth',
        display_name: 'Fake Anthropic',
        provider_api: 'anthropic',
        base_url: `http://127.0.0.1:${fakePort}`,
        headers: { 'X-E2E': 'anthropic' },
        models: ['text', 'stream-text', 'tool', 'stream-tool', 'thinking', 'stream-thinking', 'error'].map(id => ({
          id, name: id, reasoning: true, image: true,
        })),
      },
    },
    runtime: { stream_mode: 'retry', rate_limit_rpm: 0, rate_limit_max_wait_sec: 120, codex_context_window: 0 },
    image_limits: { enable: true, max_images: 2, keep_recent: 1, placeholder: true, max_bytes: 28000000, routes: {} },
    notifications: { enabled: false, sound: 'default' },
  }
  writeFileSync(path.join(workdir, 'config.json'), JSON.stringify(config, null, 2))
  writeFileSync(path.join(workdir, 'secrets.json'), JSON.stringify({ keys: {}, custom_keys: { fakeopen: 'fake-openai-key', fakeanth: 'fake-anthropic-key' }, base_urls: {}, tool_keys: {} }))

  const child = spawn(PYTHON, [
    '-m', 'uvicorn', 'proxy.server:app',
    '--host', '127.0.0.1', '--port', String(proxyPort), '--log-level', 'warning',
  ], {
    cwd: workdir,
    env: { ...process.env, KEY_ROUTER_RELOAD: '0', PYTHONPATH: workdir },
    stdio: ['ignore', 'pipe', 'pipe'],
  })
  let output = ''
  child.stdout.on('data', chunk => { output += chunk.toString() })
  child.stderr.on('data', chunk => { output += chunk.toString() })

  const base = `http://127.0.0.1:${proxyPort}`
  const deadline = Date.now() + 20000
  while (Date.now() < deadline) {
    if (child.exitCode !== null) {
      throw new Error(`proxy exited early (${child.exitCode}):\n${output}`)
    }
    try {
      const res = await fetch(`${base}/api/health`)
      if (res.ok) return { child, base, getOutput: () => output }
    } catch {
      // not ready yet
    }
    await new Promise(resolve => setTimeout(resolve, 100))
  }
  child.kill('SIGKILL')
  throw new Error(`proxy did not start in time:\n${output}`)
}

function copyApp(workdir) {
  for (const dir of ['cli', 'config', 'models', 'provider', 'proxy']) {
    cpSync(path.join(ROOT, dir), path.join(workdir, dir), {
      recursive: true,
      filter: src => !src.includes(`${path.sep}__pycache__`) && !src.endsWith('.pyc'),
    })
  }
}

const results = []
async function test(name, fn) {
  try {
    await fn()
    results.push({ name, ok: true })
    console.log(`  ✓ ${name}`)
  } catch (err) {
    results.push({ name, ok: false, error: err })
    console.log(`  ✗ ${name}\n    ${String(err?.stack || err).split('\n').slice(0, 4).join('\n    ')}`)
  }
}

async function post(base, pathname, payload) {
  return fetch(`${base}${pathname}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
}

async function main() {
  const workdir = mkdtempSync(path.join(os.tmpdir(), 'key-router-e2e-'))
  copyApp(workdir)
  const captured = []
  const fake = await startFakeUpstream(captured)
  const proxyPort = await getFreePort()
  let proxy = null
  try {
    proxy = await startProxy(workdir, fake.port, proxyPort)
    const base = proxy.base

    console.log('OpenAI Chat ingress')

    await test('/v1/chat/completions non-stream text', async () => {
      captured.length = 0
      const res = await post(base, '/v1/chat/completions', {
        model: 'fakeopen/text',
        messages: [{ role: 'user', content: 'hello' }],
      })
      assert.equal(res.status, 200)
      const data = await res.json()
      assert.equal(data.choices[0].message.content, 'openai reply')
      const upstream = captured.find(c => c.path === '/v1/chat/completions')
      assert.ok(upstream, 'fake upstream was not called')
      assert.equal(upstream.body.model, 'text')
      assert.equal(upstream.headers['x-e2e'], 'openai')
    })

    await test('/v1/chat/completions stream text', async () => {
      const res = await post(base, '/v1/chat/completions', {
        model: 'fakeopen/stream-text',
        stream: true,
        messages: [{ role: 'user', content: 'hello' }],
      })
      assert.equal(res.status, 200)
      const events = parseSse(await res.text())
      const text = events
        .map(ev => { try { return JSON.parse(ev.data)?.choices?.[0]?.delta?.content || '' } catch { return '' } })
        .join('')
      assert.equal(text, 'streamed answer')
      assert.ok(events.some(ev => ev.data === '[DONE]'))
    })

    await test('/v1/chat/completions tool call', async () => {
      const res = await post(base, '/v1/chat/completions', {
        model: 'fakeopen/tool',
        messages: [{ role: 'user', content: 'lookup x' }],
        tools: [{ type: 'function', function: { name: 'lookup', description: 'Lookup', parameters: { type: 'object', properties: { q: { type: 'string' } }, required: ['q'] } } }],
      })
      assert.equal(res.status, 200)
      const data = await res.json()
      const call = data.choices[0].message.tool_calls[0]
      assert.equal(call.function.name, 'lookup')
      assert.deepEqual(JSON.parse(call.function.arguments), { q: 'x' })
    })

    await test('/v1/chat/completions tool result round-trip', async () => {
      captured.length = 0
      const res = await post(base, '/v1/chat/completions', {
        model: 'fakeopen/text',
        messages: [
          { role: 'user', content: 'find it' },
          {
            role: 'assistant',
            content: null,
            tool_calls: [{ id: 'call_1', type: 'function', function: { name: 'lookup', arguments: '{"q":"x"}' } }],
          },
          { role: 'tool', tool_call_id: 'call_1', content: 'found value' },
        ],
        tools: [{ type: 'function', function: { name: 'lookup', description: 'Lookup', parameters: { type: 'object', properties: { q: { type: 'string' } } } } }],
      })
      assert.equal(res.status, 200)
      const upstream = captured.find(c => c.path === '/v1/chat/completions')
      assert.ok(upstream, 'fake upstream was not called')
      const toolMsg = (upstream.body.messages || []).find(m => m.role === 'tool')
      assert.ok(toolMsg, 'tool result message missing upstream')
      assert.equal(toolMsg.tool_call_id, 'call_1')
      assert.match(String(toolMsg.content), /found value/)
    })

    console.log('Anthropic Messages ingress')

    await test('/v1/messages non-stream text', async () => {
      const res = await post(base, '/v1/messages', {
        model: 'fakeanth/text',
        max_tokens: 64,
        messages: [{ role: 'user', content: 'hello' }],
      })
      assert.equal(res.status, 200)
      const data = await res.json()
      assert.equal(data.content[0].type, 'text')
      assert.equal(data.content[0].text, 'anthropic reply')
    })

    await test('/v1/messages non-stream thinking + text', async () => {
      const res = await post(base, '/v1/messages', {
        model: 'fakeanth/thinking',
        max_tokens: 64,
        messages: [{ role: 'user', content: 'think' }],
      })
      assert.equal(res.status, 200)
      const data = await res.json()
      assert.deepEqual(data.content.map(b => b.type), ['thinking', 'text'])
      assert.equal(data.content[0].thinking, 'thinking step')
      assert.equal(data.content[1].text, 'anthropic reply')
    })

    await test('/v1/messages stream thinking + text', async () => {
      const res = await post(base, '/v1/messages', {
        model: 'fakeanth/stream-thinking',
        max_tokens: 64,
        stream: true,
        messages: [{ role: 'user', content: 'think' }],
      })
      assert.equal(res.status, 200)
      const events = jsonSseData(parseSse(await res.text()))
      const starts = events.filter(ev => ev.json?.type === 'content_block_start').map(ev => ev.json.content_block.type)
      assert.deepEqual(starts, ['thinking', 'text'])
      assert.ok(events.some(ev => ev.json?.type === 'message_stop'))
    })

    await test('/v1/messages tool call + tool result round-trip', async () => {
      captured.length = 0
      const tools = [{ name: 'lookup', description: 'Lookup', input_schema: { type: 'object', properties: { q: { type: 'string' } } } }]
      const toolRes = await post(base, '/v1/messages', {
        model: 'fakeanth/tool',
        max_tokens: 64,
        messages: [{ role: 'user', content: 'lookup x' }],
        tools,
      })
      assert.equal(toolRes.status, 200)
      const toolData = await toolRes.json()
      assert.equal(toolData.content[0].type, 'tool_use')
      assert.equal(toolData.content[0].name, 'lookup')

      captured.length = 0
      const res = await post(base, '/v1/messages', {
        model: 'fakeanth/text',
        max_tokens: 64,
        tools,
        messages: [
          { role: 'user', content: 'lookup x' },
          { role: 'assistant', content: [{ type: 'tool_use', id: 'toolu_1', name: 'lookup', input: { q: 'x' } }] },
          { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'toolu_1', content: 'found value' }] },
        ],
      })
      assert.equal(res.status, 200)
      const upstream = captured.find(c => c.path === '/v1/messages')
      assert.ok(upstream)
      const serialized = JSON.stringify(upstream.body.messages)
      assert.match(serialized, /tool_use/)
      assert.match(serialized, /tool_result/)
      assert.match(serialized, /found value/)
    })

    await test('/v1/messages image pruning', async () => {
      captured.length = 0
      const imageBlock = { type: 'image', source: { type: 'base64', media_type: 'image/png', data: TINY_PNG } }
      const res = await post(base, '/v1/messages', {
        model: 'fakeanth/text',
        max_tokens: 64,
        messages: [{
          role: 'user',
          content: [
            { type: 'text', text: 'compare these images' },
            imageBlock,
            imageBlock,
            imageBlock,
            imageBlock,
          ],
        }],
      })
      assert.equal(res.status, 200)
      const upstream = captured.find(c => c.path === '/v1/messages')
      assert.ok(upstream)
      assert.equal(countImagesInAnthropicBody(upstream.body), 2)
      assert.match(JSON.stringify(upstream.body), /image omitted/)
    })

    console.log('Responses ingress (Codex)')

    await test('/v1/responses non-stream text + reasoning item', async () => {
      const res = await post(base, '/v1/responses', {
        model: 'fakeopen/thinking',
        input: 'think and answer',
      })
      assert.equal(res.status, 200)
      const data = await res.json()
      const types = (data.output || []).map(item => item.type)
      assert.ok(types.includes('reasoning'), `missing reasoning item: ${JSON.stringify(types)}`)
      assert.ok(types.includes('message'), `missing message item: ${JSON.stringify(types)}`)
      const message = data.output.find(item => item.type === 'message')
      assert.match(JSON.stringify(message), /answer from thinking/)
    })

    await test('/v1/responses stream text', async () => {
      const res = await post(base, '/v1/responses', {
        model: 'fakeopen/stream-text',
        input: 'hello',
        stream: true,
      })
      assert.equal(res.status, 200)
      const events = jsonSseData(parseSse(await res.text()))
      const completed = events.find(ev => ev.json?.type === 'response.completed')
      assert.ok(completed, 'missing response.completed')
      const output = completed.json.response.output || []
      const message = output.find(item => item.type === 'message')
      assert.ok(message)
      assert.match(JSON.stringify(message), /streamed answer/)
    })

    await test('/v1/responses tool call', async () => {
      const res = await post(base, '/v1/responses', {
        model: 'fakeopen/tool',
        input: 'lookup x',
        tools: [{
          type: 'function',
          name: 'lookup',
          description: 'Lookup',
          parameters: { type: 'object', properties: { q: { type: 'string' } }, required: ['q'] },
        }],
      })
      assert.equal(res.status, 200)
      const data = await res.json()
      const call = (data.output || []).find(item => item.type === 'function_call')
      assert.ok(call, `missing function_call: ${JSON.stringify(data.output)}`)
      assert.equal(call.name, 'lookup')
      assert.deepEqual(JSON.parse(call.arguments), { q: 'x' })
    })

    console.log('Errors')

    await test('upstream HTTP 400 is surfaced as an error', async () => {
      const res = await post(base, '/v1/chat/completions', {
        model: 'fakeopen/error',
        messages: [{ role: 'user', content: 'fail please' }],
      })
      assert.equal(res.status, 400)
      const body = await res.text()
      assert.match(body, /fake upstream 400/)
    })

    await test('upstream error inside an HTTP 200 SSE stream is surfaced', async () => {
      const res = await post(base, '/v1/messages', {
        model: 'fakeopen/stream-error',
        max_tokens: 64,
        stream: true,
        messages: [{ role: 'user', content: 'fail stream please' }],
      })
      assert.equal(res.status, 200)
      const text = await res.text()
      assert.match(text, /event: error/)
      assert.match(text, /fake stream exploded/)
    })
  } finally {
    if (proxy?.child) {
      proxy.child.kill('SIGTERM')
      await new Promise(resolve => {
        const timer = setTimeout(() => { try { proxy.child.kill('SIGKILL') } catch {} ; resolve() }, 3000)
        proxy.child.once('exit', () => { clearTimeout(timer); resolve() })
      })
    }
    fake.server.close()
    rmSync(workdir, { recursive: true, force: true })
  }

  const failed = results.filter(r => !r.ok)
  console.log(`\nE2E summary: ${results.length - failed.length}/${results.length} passed`)
  if (failed.length > 0) {
    console.error(`Failed: ${failed.map(r => r.name).join(', ')}`)
    process.exit(1)
  }
}

main().catch(err => {
  console.error(err)
  process.exit(1)
})
