#!/usr/bin/env node
/**
 * JS / UI 冒烟测试（不启动 DSH、不联网、不启动 Python worker）。
 * 运行：node tests/js_smoke.mjs
 * 覆盖：设置归一化、HTTP 同源/本机守卫、检索低置信渲染、宿主注册、设置页注册。
 */
import assert from 'node:assert/strict'
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, dirname } from 'node:path'
import { fileURLToPath } from 'node:url'
import { apply, __test as T } from '../index.js'

const ROOT = dirname(dirname(fileURLToPath(import.meta.url)))
let passed = 0

function test(name, fn) {
  return Promise.resolve().then(fn).then(() => {
    passed += 1
    console.log(`ok - ${name}`)
  })
}

await test('设置归一化与默认值', () => {
  const settings = T.mergeSettings(
    { ...T.DEFAULTS, watch: { ...T.DEFAULTS.watch } },
    T.sanitizePartial({
      alpha: 5,
      snippetChars: 1,
      exclude: ['./same/', 'same', 'C:\\tmp\\*'],
      watch: { enabled: 'yes', intervalSec: 1, silenceSec: 99999 },
    }),
  )
  assert.equal(settings.alpha, 1)
  assert.equal(settings.snippetChars, 50)
  assert.deepEqual(settings.exclude, ['same', 'C:/tmp/*'])
  assert.equal(settings.watch.enabled, true)
  assert.equal(settings.watch.intervalSec, 5)
  assert.equal(settings.watch.silenceSec, 3600)
  assert.equal(T.DEFAULTS.watch.intervalSec, 30)
})

await test('HTTP 守卫只允许本机 Host 与同源 Origin', () => {
  const req = (headers) => ({ headers })
  assert.equal(T.hostAllowed(req({ host: '127.0.0.1:62557' })), true)
  assert.equal(T.hostAllowed(req({ host: 'localhost:62557' })), true)
  assert.equal(T.hostAllowed(req({ host: 'evil.example' })), false)
  assert.equal(T.hostAllowed(req({})), false)
  assert.equal(T.sameOrigin(req({
    host: '127.0.0.1:62557', origin: 'http://127.0.0.1:62557',
  })), true)
  assert.equal(T.sameOrigin(req({
    host: '127.0.0.1:62557', origin: 'http://127.0.0.1:9999',
  })), false)
  assert.equal(T.sameOrigin(req({
    host: '127.0.0.1:62557', origin: 'http://127.0.0.1:62557',
    'sec-fetch-site': 'cross-site',
  })), false)
  assert.equal(T.sameOrigin(req({ host: 'evil.example', origin: 'http://evil.example' })), false)
  // 无 Origin 的本机命令行客户端允许，但非本机 Host 仍拒绝
  assert.equal(T.sameOrigin(req({ host: 'localhost:62557' })), true)
})

await test('检索渲染：1.0 只叫排序分，低置信显示警告', () => {
  const low = T.renderSearch({ query: '差旅报销流程是什么' }, {
    ok: true,
    query: '差旅报销流程是什么',
    confidence: 'low',
    warning: '低置信提示：score 是候选集内 min-max 归一化排序分，Top1=1.0 不等于高置信。',
    results: [{
      source: 'Desktop', path: 'sample.docx', offset: 0,
      score: 1, similarity: 0.64, snippet: '一段无关内容',
    }],
  })
  assert.match(low, /启发式置信：低/)
  assert.match(low, /低置信提示/)
  assert.match(low, /排序分 1（归一化）/)
  assert.match(low, /原始余弦 0\.64/)
  assert.doesNotMatch(low, /分数 1，相似度/)
  const high = T.renderSearch({ query: '生活费补助' }, {
    ok: true, query: '生活费补助', confidence: 'high',
    results: [{
      source: 'Documents', path: 'notice.pdf', offset: 0,
      score: 1, similarity: 0.79, snippet: '生活费补助通知',
    }],
  })
  assert.match(high, /启发式置信：高/)
  assert.doesNotMatch(high, /注意：低置信/)
  assert.match(high, /原始余弦 0\.79/)
})

await test('宿主注册 3 个工具与 3 个路由，检索工具声明低置信字段', () => {
  const tmp = mkdtempSync(join(tmpdir(), 'dsh-local-index-js-'))
  const old = process.env.DSH_LOCAL_INDEX_SETTINGS
  const file = join(tmp, 'settings.json')
  writeFileSync(file, JSON.stringify({ dirs: [], watch: { enabled: false } }), 'utf8')
  process.env.DSH_LOCAL_INDEX_SETTINGS = file
  const tools = []
  const routes = []
  const disposers = []
  const ctx = {
    effect(fn) {
      const dispose = fn()
      if (typeof dispose === 'function') disposers.push(dispose)
      return dispose
    },
    tools: {
      register(def) { tools.push(def); return () => {} },
    },
    inject(deps, callback) {
      if (deps.includes('webServer')) {
        callback({
          webServer: {
            register(spec) { routes.push(spec); return () => {} },
          },
        })
      }
    },
  }
  try {
    apply(ctx, {})
    assert.deepEqual(tools.map((t) => t.name).sort(),
      ['local_index_search', 'local_index_status', 'local_index_update'])
    assert.deepEqual(routes.map((r) => r.path).sort(), [
      '/local-index/api/config',
      '/local-index/api/status',
      '/local-index/api/update',
    ])
    const search = tools.find((t) => t.name === 'local_index_search')
    assert.equal(search.output.schema.properties.confidence.enum.includes('low'), true)
    assert.equal('confidence_basis' in search.output.schema.properties, true)
    assert.match(search.description, /Top1=1\.0 不是置信度/)
  } finally {
    for (const dispose of disposers.reverse()) {
      try { dispose() } catch { /* cleanup */ }
    }
    if (old === undefined) delete process.env.DSH_LOCAL_INDEX_SETTINGS
    else process.env.DSH_LOCAL_INDEX_SETTINGS = old
    rmSync(tmp, { recursive: true, force: true })
  }
})

await test('设置页注册 settings.section 并登记中英文字典与生命周期清理', () => {
  let captured = null
  const fakeWindow = {
    __ModuleLoader__: { load(cfg) { captured = cfg } },
  }
  const source = readFileSync(join(ROOT, 'client.js'), 'utf8')
  // 浏览器端入口是普通脚本：用单独的 window 对象执行，不影响 Node 全局。
  // eslint-disable-next-line no-new-func
  new Function('window', source)(fakeWindow)
  assert.equal(captured.id, 'dsh-local-index')
  const plugin = captured.factory((id) => {
    assert.equal(id, 'react')
    return { createElement: (...args) => ({ args }) }
  })
  const locales = []
  let registered = null
  const disposers = []
  const ctx = {
    effect(fn) {
      const dispose = fn()
      if (typeof dispose === 'function') disposers.push(dispose)
      return dispose
    },
    locale: {
      register(...args) { locales.push(args); return () => {} },
      bind() { return (key) => key },
    },
    slots: {
      inject(name, fn) { assert.equal(name, 'settings.section'); return fn() },
      register(spec, component) { registered = { spec, component }; return () => {} },
    },
  }
  plugin.apply(ctx)
  assert.equal(plugin.inject.includes('slots'), true)
  assert.equal(plugin.inject.includes('locale'), true)
  assert.deepEqual(locales.map((x) => x[1]).sort(), ['en', 'zh'])
  assert.ok(registered)
  assert.equal(registered.spec.name, 'settings.section')
  assert.equal(registered.spec.id, 'local-index')
  assert.equal(typeof registered.component, 'function')
  for (const dispose of disposers.reverse()) {
    try { dispose() } catch { /* cleanup */ }
  }
})

console.log(`JS smoke: ${passed} passed`)
