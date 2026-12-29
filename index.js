/**
 * @dsh-plugin dsh-local-index — 本地文档语义索引：工具 + 常驻 worker + 后台监听 + 设置页路由
 *
 * 改动记录（v0.3.0）：
 * - 不再依赖本机绝对路径：已登记目录列表、Python 解释器等都在设置页里配置，
 *   默认值全部自适应；Python 优先用 DSH 运行时自带的 python，其次 PATH 上的 python/py。
 * - 常驻 Python worker（stdin/stdout 行协议），索引常驻内存；检索/状态不再每次冷启动。
 * - 监听器每轮只扫目录 + 读轻量 manifest.json，Ollama 不可用时退避，不再反复读几十 MB 索引。
 * - 只改设置页里改动的字段：检索参数热更新，只有目录/监听/Python 变化才重启监听器。
 * - 不再使用 ctx.subprocess（工具与监听统一走 node:child_process）。
 */
import { existsSync, readFileSync, writeFileSync, mkdirSync, renameSync, readdirSync, statSync } from 'node:fs'
import { spawn, spawnSync } from 'node:child_process'
import { dirname, join, resolve, basename, isAbsolute } from 'node:path'
import { fileURLToPath } from 'node:url'
import { homedir } from 'node:os'

export const name = 'local-index'
export const inject = ['tools']

const HERE = dirname(fileURLToPath(import.meta.url))
const BRIDGE = join(HERE, 'py', 'bridge.py')
const API = '/local-index/api'
const IS_WIN = process.platform === 'win32'

function settingsFile() {
  return process.env.DSH_LOCAL_INDEX_SETTINGS || join(homedir(), '.dsh', 'local-index', 'settings.json')
}

const DEFAULTS = {
  dirs: [],
  // 目录名 / 相对路径 / 通配符规则；.git、.rag、area 1、rag_eval、.pylibs 等在 Python 侧另有内置跳过。
  exclude: ['tests/fixtures'],
  python: '',
  alpha: 0.6,
  snippetChars: 300,
  runTimeoutMs: 900000,
  watch: { enabled: true, intervalSec: 30, silenceSec: 30 },
}

const clamp = (v, lo, hi, d) => {
  const n = Number(v)
  if (!Number.isFinite(n)) return d
  return Math.min(hi, Math.max(lo, n))
}

function normalizeDirs(list) {
  const out = []
  const seen = new Set()
  const usedNames = new Set()
  for (const item of Array.isArray(list) ? list : []) {
    const raw = typeof item === 'string' ? item : item && typeof item === 'object' ? item.path : ''
    const p = String(raw ?? '').trim().replace(/^"|"$/g, '')
    if (!p) continue
    const abs = resolve(p)
    const key = IS_WIN ? abs.toLowerCase() : abs
    if (seen.has(key)) continue
    seen.add(key)
    let nm = typeof item === 'object' && item && typeof item.name === 'string' && item.name.trim()
      ? item.name.trim()
      : basename(abs)
    const baseName = nm
    let suffix = 2
    while (usedNames.has(nm)) { nm = `${baseName} (${suffix++})` }
    usedNames.add(nm)
    out.push({ name: nm, path: abs })
  }
  return out
}

function normalizeExclude(input) {
  const raw = Array.isArray(input)
    ? input
    : typeof input === 'string'
      ? input.split(/[\r\n,]+/)
      : []
  const out = []
  const seen = new Set()
  for (const item of raw) {
    let pat = String(item ?? '').trim().replace(/\\/g, '/')
    pat = pat.replace(/^\.\//, '').replace(/^\/+|\/+$/g, '')
    if (!pat) continue
    if (pat.length > 500) pat = pat.slice(0, 500)
    const key = IS_WIN ? pat.toLowerCase() : pat
    if (seen.has(key)) continue
    seen.add(key)
    out.push(pat)
    if (out.length >= 200) break
  }
  return out
}

function sanitizePartial(input) {
  const patch = {}
  if (!input || typeof input !== 'object') return patch
  if (Array.isArray(input.dirs)) patch.dirs = normalizeDirs(input.dirs)
  if (input.exclude !== undefined) patch.exclude = normalizeExclude(input.exclude)
  if (typeof input.python === 'string') patch.python = input.python.trim()
  if (input.alpha !== undefined) patch.alpha = clamp(input.alpha, 0, 1, DEFAULTS.alpha)
  if (input.snippetChars !== undefined) patch.snippetChars = Math.trunc(clamp(input.snippetChars, 50, 2000, DEFAULTS.snippetChars))
  if (input.runTimeoutMs !== undefined) patch.runTimeoutMs = Math.trunc(clamp(input.runTimeoutMs, 5000, 3600000, DEFAULTS.runTimeoutMs))
  if (input.watch && typeof input.watch === 'object') {
    const w = {}
    if (input.watch.enabled !== undefined) w.enabled = Boolean(input.watch.enabled)
    if (input.watch.intervalSec !== undefined) w.intervalSec = clamp(input.watch.intervalSec, 5, 600, DEFAULTS.watch.intervalSec)
    if (input.watch.silenceSec !== undefined) w.silenceSec = clamp(input.watch.silenceSec, 0, 3600, DEFAULTS.watch.silenceSec)
    patch.watch = w
  }
  return patch
}

function mergeSettings(base, patch) {
  return {
    ...base,
    ...patch,
    dirs: patch.dirs !== undefined ? patch.dirs : base.dirs,
    watch: { ...base.watch, ...(patch.watch || {}) },
  }
}

function loadSettings(config) {
  let settings = mergeSettings({ ...DEFAULTS, watch: { ...DEFAULTS.watch } }, sanitizePartial(config || {}))
  // 旧版本 config.areaDir（指向 area 1，里面 index_center.json 存着目录列表）→ 迁移为 dirs
  if (config && typeof config.areaDir === 'string' && config.areaDir && !Array.isArray(config.dirs)) {
    try {
      const legacy = join(config.areaDir, 'index_center.json')
      if (existsSync(legacy)) {
        const data = JSON.parse(readFileSync(legacy, 'utf8'))
        const dirs = normalizeDirs(data.indexes || data.dirs || [])
        if (dirs.length && settings.dirs.length === 0) settings.dirs = dirs
      }
    } catch { /* 迁移失败不影响启动 */ }
  }
  const file = settingsFile()
  try {
    if (existsSync(file)) {
      const data = JSON.parse(readFileSync(file, 'utf8'))
      settings = mergeSettings(settings, sanitizePartial(data))
    }
  } catch (err) {
    console.error(`[local-index] 读取设置失败（${file}），使用默认值：${err?.message || err}`)
  }
  return settings
}

function saveSettings(settings) {
  const file = settingsFile()
  mkdirSync(dirname(file), { recursive: true })
  const payload = JSON.stringify({
    dirs: settings.dirs,
    exclude: settings.exclude,
    python: settings.python,
    alpha: settings.alpha,
    snippetChars: settings.snippetChars,
    runTimeoutMs: settings.runTimeoutMs,
    watch: settings.watch,
  }, null, 2)
  const tmp = `${file}.tmp`
  writeFileSync(tmp, payload, 'utf8')
  renameSync(tmp, file)
}

function publicConfig(settings) {
  return {
    dirs: settings.dirs,
    exclude: settings.exclude,
    python: settings.python,
    alpha: settings.alpha,
    snippetChars: settings.snippetChars,
    runTimeoutMs: settings.runTimeoutMs,
    watch: settings.watch,
    settingsFile: settingsFile(),
  }
}

const LOCAL_HOSTS = new Set(['127.0.0.1', 'localhost', '[::1]', '::1'])
function hostAllowed(req) {
  const host = req.headers.host
  if (!host) return false
  try {
    const u = new URL(`http://${host}`)
    return LOCAL_HOSTS.has(u.hostname)
  } catch {
    return false
  }
}
function sameOrigin(req) {
  if (!hostAllowed(req)) return false
  const origin = req.headers.origin
  const site = String(req.headers['sec-fetch-site'] || '').toLowerCase()
  if (site && site !== 'same-origin' && site !== 'none') return false
  if (!origin) return true
  try {
    const u = new URL(origin)
    const current = new URL(`http://${req.headers.host}`)
    return (u.protocol === 'http:' || u.protocol === 'https:')
      && u.hostname === current.hostname && u.port === current.port
  } catch {
    return false
  }
}

function findRegistered(dirs, dir) {
  if (!dir) return null
  const raw = String(dir).trim().replace(/^"|"$/g, '')
  let target
  try { target = resolve(raw) } catch { return null }
  const key = IS_WIN ? target.toLowerCase() : target
  for (const d of dirs) {
    const k = IS_WIN ? d.path.toLowerCase() : d.path
    if (k === key || d.name === raw) return d
  }
  return null
}

// ------------------------------------------------------------------ Python 探测

let pythonCache = { key: null, value: null }

function pythonCandidates(settings) {
  const out = []
  const override = String(settings.python || '').trim()
  if (override) {
    out.push({ cmd: override, prefix: [], label: override })
    return out
  }
  const envPy = String(process.env.DSH_PYTHON || '').trim()
  if (envPy) out.push({ cmd: envPy, prefix: [], label: envPy })
  const dshHome = process.env.DSH_HOME || join(homedir(), '.dsh')
  const runtimesDir = join(dshHome, 'dsh-runtimes')
  try {
    if (existsSync(runtimesDir)) {
      const names = readdirSync(runtimesDir, { withFileTypes: true })
        .filter((e) => e.isDirectory())
        .map((e) => e.name)
        .sort((a, b) => (a === 'dsh-primary-runtime' ? -1 : b === 'dsh-primary-runtime' ? 1 : b.localeCompare(a)))
      for (const n of names) {
        const base = join(runtimesDir, n, 'dependencies', 'python')
        for (const cand of IS_WIN ? ['python.exe'] : ['python3', 'python', join('bin', 'python3'), join('bin', 'python')]) {
          const p = join(base, cand)
          if (existsSync(p)) out.push({ cmd: p, prefix: [], label: p })
        }
      }
    }
  } catch { /* ignore */ }
  if (IS_WIN) {
    out.push({ cmd: 'python', prefix: [], label: 'python (PATH)' })
    out.push({ cmd: 'py', prefix: ['-3'], label: 'py -3 (PATH)' })
  } else {
    out.push({ cmd: 'python3', prefix: [], label: 'python3 (PATH)' })
    out.push({ cmd: 'python', prefix: [], label: 'python (PATH)' })
  }
  return out
}

function probePython(cand) {
  try {
    const vendor = join(HERE, 'py', '.pylibs')
    const code = [
      'import sys, os',
      `sys.path.insert(0, ${JSON.stringify(vendor)})`,
      'import numpy, docx, pptx, pypdf',
      'sys.exit(0 if sys.version_info >= (3, 9) else 1)',
    ].join('; ')
    const r = spawnSync(cand.cmd, [...cand.prefix, '-c', code], {
      timeout: 8000,
      windowsHide: true,
      encoding: 'utf8',
      stdio: ['ignore', 'ignore', 'ignore'],
    })
    return r.status === 0
  } catch {
    return false
  }
}

function resolvePython(settings) {
  const key = String(settings.python || '')
  if (pythonCache.key === key && pythonCache.value) return pythonCache.value
  const tried = []
  for (const cand of pythonCandidates(settings)) {
    tried.push(cand.label)
    if (probePython(cand)) {
      pythonCache = { key, value: cand }
      return cand
    }
  }
  throw new Error(
    `找不到可用的 Python（需要 3.9+，且能导入 numpy、python-docx、python-pptx、pypdf）。已尝试：${tried.join('、')}。`
    + '请在设置页「Python 解释器」填绝对路径，安装缺的依赖（pip install -r py/requirements.txt），或使用 DSH 自带运行时。')
}

function pythonEnv() {
  return { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' }
}

// ------------------------------------------------------------------ 常驻 worker

class BridgeWorker {
  constructor(getSettings) {
    this.getSettings = getSettings
    this.child = null
    this.nextId = 1
    this.pending = new Map()
    this.queue = []
    this.active = null
    this.closing = false
    this.buffer = ''
    this.stderr = ''
    this.idleTimer = null
  }

  _spawn() {
    if (this.child && this.child.exitCode === null) return this.child
    const py = resolvePython(this.getSettings())
    const child = spawn(py.cmd, [...py.prefix, BRIDGE, 'serve'], {
      cwd: HERE,
      env: pythonEnv(),
      stdio: ['pipe', 'pipe', 'pipe'],
      windowsHide: true,
    })
    this.child = child
    this.buffer = ''
    this.stderr = ''
    child.stdout.setEncoding('utf8')
    child.stdout.on('data', (chunk) => {
      this.buffer += chunk
      let idx
      while ((idx = this.buffer.indexOf('\n')) >= 0) {
        const line = this.buffer.slice(0, idx).trim()
        this.buffer = this.buffer.slice(idx + 1)
        if (!line) continue
        let msg
        try { msg = JSON.parse(line) } catch { continue }
        const task = this.pending.get(msg.id)
        if (!task) continue
        const { id: _id, ...payload } = msg
        this._settle(task, null, payload)
      }
    })
    child.stderr.setEncoding('utf8')
    child.stderr.on('data', (chunk) => {
      this.stderr = (this.stderr + chunk).slice(-4000)
    })
    const onGone = (reason) => {
      if (this.child !== child) return
      this.child = null
      const err = new Error(`Python worker 已退出（${reason}）${this.stderr ? `：${this.stderr.slice(-500)}` : ''}`)
      for (const [id, task] of [...this.pending]) {
        this.pending.delete(id)
        this._settle(task, err)
      }
      this._pump()
    }
    child.on('error', (err) => onGone(err?.message || String(err)))
    child.on('exit', (code, signal) => onGone(signal ? `signal ${signal}` : `exit ${code}`))
    child.stdin.on('error', () => { /* worker 退出时的 EPIPE，交给 exit 处理 */ })
    return child
  }

  _timeoutMessage(task) {
    return `本地索引请求超时（${task.cmd}，${Math.round(task.timeoutMs / 1000)}s）`
  }

  _settle(task, err, payload) {
    if (task.settled) return
    task.settled = true
    clearTimeout(task.timer)
    if (task.signal && task.onAbort) task.signal.removeEventListener('abort', task.onAbort)
    if (task.id !== null) this.pending.delete(task.id)
    if (this.active === task) this.active = null
    if (err) task.reject(err)
    else task.resolve(payload)
    this._pump()
  }

  _failTask(task, err, killWorker) {
    if (task.settled) return
    if (killWorker && this.active === task && this.child) {
      const child = this.child
      this.child = null
      try { child.kill() } catch { /* ignore */ }
    }
    if (!task.started) this.queue = this.queue.filter((t) => t !== task)
    this._settle(task, err)
  }

  _pump() {
    if (this.closing || this.active) return
    while (this.queue.length > 0) {
      const task = this.queue.shift()
      if (task.settled) continue
      if (Date.now() >= task.deadline) {
        this._settle(task, new Error(this._timeoutMessage(task)))
        continue
      }
      let child
      try {
        child = this._spawn()
      } catch (err) {
        this._settle(task, err)
        continue
      }
      task.started = true
      task.child = child
      task.id = this.nextId++
      this.active = task
      this.pending.set(task.id, task)
      try {
        child.stdin.write(`${JSON.stringify({ id: task.id, cmd: task.cmd, params: task.params })}\n`)
      } catch (err) {
        this._failTask(task, err, true)
      }
      return
    }
  }

  request(cmd, params, { timeoutMs = 60000, signal } = {}) {
    if (signal?.aborted) return Promise.reject(new Error('已取消'))
    let resolveP
    let rejectP
    const promise = new Promise((resolve, reject) => { resolveP = resolve; rejectP = reject })
    const task = {
      cmd, params, timeoutMs, signal, started: false, settled: false,
      deadline: Date.now() + timeoutMs, id: null, timer: null,
      resolve: resolveP, reject: rejectP, onAbort: null,
    }
    // 超时从入队时开始计；排队中过期直接失败，执行中超时会终止 worker。
    task.timer = setTimeout(() => {
      this._failTask(task, new Error(this._timeoutMessage(task)), true)
    }, timeoutMs)
    if (signal) {
      task.onAbort = () => {
        this._failTask(task, new Error('已取消'), this.active === task)
      }
      signal.addEventListener('abort', task.onAbort, { once: true })
    }
    this.queue.push(task)
    this._pump()
    this._armIdle()
    return promise
  }

  _armIdle() {
    if (this.idleTimer) clearTimeout(this.idleTimer)
    this.idleTimer = setTimeout(() => {
      if (this.pending.size === 0 && this.queue.length === 0 && !this.active) this.close('空闲回收')
    }, 10 * 60 * 1000)
    if (typeof this.idleTimer.unref === 'function') this.idleTimer.unref()
  }

  close(reason = '关闭') {
    if (this.idleTimer) {
      clearTimeout(this.idleTimer)
      this.idleTimer = null
    }
    this.closing = true
    const err = new Error(`本地索引 worker 已关闭（${reason}）`)
    const child = this.child
    this.child = null
    if (child) {
      try { child.kill() } catch { /* ignore */ }
    }
    for (const task of [...this.pending.values(), ...this.queue]) {
      this.pending.delete(task.id)
      this._settle(task, err)
    }
    this.queue = []
    this.active = null
    this.closing = false
  }
}

// ------------------------------------------------------------------ 一次性 spawn（update）

function runBridgeOnce(settings, cmd, params, { timeoutMs = 900000, signal } = {}) {
  return new Promise((resolveP, rejectP) => {
    if (signal?.aborted) {
      rejectP(new Error('已取消'))
      return
    }
    let py
    try {
      py = resolvePython(settings)
    } catch (err) {
      rejectP(err)
      return
    }
    const child = spawn(py.cmd, [
      ...py.prefix, BRIDGE,
      '--dirs', JSON.stringify(settings.dirs),
      '--exclude', JSON.stringify(settings.exclude ?? DEFAULTS.exclude),
      cmd,
      ...params,
    ], {
      cwd: HERE,
      env: pythonEnv(),
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    })
    let out = ''
    let errOut = ''
    let done = false
    child.stdout.setEncoding('utf8')
    child.stderr.setEncoding('utf8')
    child.stdout.on('data', (c) => { out = (out + c).slice(-200000) })
    child.stderr.on('data', (c) => { errOut = (errOut + c).slice(-4000) })
    const timer = setTimeout(() => {
      if (done) return
      done = true
      try { child.kill() } catch { /* ignore */ }
      rejectP(new Error(`本地索引操作超时（${cmd}，${Math.round(timeoutMs / 1000)}s）`))
    }, timeoutMs)
    const onAbort = () => {
      if (done) return
      done = true
      clearTimeout(timer)
      try { child.kill() } catch { /* ignore */ }
      rejectP(new Error('已取消'))
    }
    if (signal) signal.addEventListener('abort', onAbort, { once: true })
    child.on('error', (err) => {
      if (done) return
      done = true
      clearTimeout(timer)
      signal?.removeEventListener('abort', onAbort)
      rejectP(new Error(`无法启动 Python：${err?.message || err}`))
    })
    child.on('close', (code) => {
      if (done) return
      done = true
      clearTimeout(timer)
      signal?.removeEventListener('abort', onAbort)
      const lines = out.split(/\r?\n/).map((l) => l.trim()).filter(Boolean)
      let payload = null
      for (let i = lines.length - 1; i >= 0; i--) {
        try {
          const obj = JSON.parse(lines[i])
          if (obj && typeof obj === 'object') { payload = obj; break }
        } catch { /* 人读行跳过 */ }
      }
      if (payload) {
        resolveP(payload)
      } else if (code === 0) {
        resolveP({ ok: true })
      } else {
        rejectP(new Error(`Python 桥以退出码 ${code} 结束${errOut ? `：${errOut.slice(-400)}` : ''}`))
      }
    })
  })
}

// ------------------------------------------------------------------ 监听器

function createWatcher(getSettings, getPython) {
  let child = null
  let activeKey = ''
  let events = []
  let desired = null
  let restartTimer = null
  let restartAttempts = 0
  let state = { running: false, reason: 'off', startedAt: null, pid: null, intervalSec: null, silenceSec: null }

  const push = (evt) => {
    events.push({ at: new Date().toISOString(), ...evt })
    if (events.length > 30) events = events.slice(-30)
  }

  const stop = (reason) => {
    desired = null
    if (restartTimer) { clearTimeout(restartTimer); restartTimer = null }
    if (child) {
      const c = child
      child = null
      try { c.kill() } catch { /* ignore */ }
      push({ event: 'stopped', reason })
    }
    state = { ...state, running: false, reason, pid: null }
  }

  const launch = (settings) => {
    activeKey = JSON.stringify({ dirs: settings.dirs, exclude: settings.exclude, watch: settings.watch, python: settings.python })
    if (!settings.watch.enabled) {
      state = { ...state, running: false, reason: 'disabled', intervalSec: settings.watch.intervalSec, silenceSec: settings.watch.silenceSec }
      return
    }
    if (settings.dirs.length === 0) {
      state = { ...state, running: false, reason: 'no-dirs', intervalSec: settings.watch.intervalSec, silenceSec: settings.watch.silenceSec }
      return
    }
    let py
    try {
      py = getPython()
    } catch (err) {
      push({ event: 'error', message: err?.message || String(err) })
      state = { ...state, running: false, reason: 'python-unavailable' }
      return
    }
    const c = spawn(py.cmd, [
      ...py.prefix, BRIDGE,
      '--dirs', JSON.stringify(settings.dirs),
      '--exclude', JSON.stringify(settings.exclude ?? DEFAULTS.exclude),
      'watch',
      '--interval', String(settings.watch.intervalSec),
      '--silence', String(settings.watch.silenceSec),
    ], {
      cwd: HERE,
      env: pythonEnv(),
      stdio: ['ignore', 'pipe', 'pipe'],
      windowsHide: true,
    })
    child = c
    let buf = ''
    let errBuf = ''
    c.stdout.setEncoding('utf8')
    c.stderr.setEncoding('utf8')
    c.stdout.on('data', (chunk) => {
      buf += chunk
      let idx
      while ((idx = buf.indexOf('\n')) >= 0) {
        const line = buf.slice(0, idx).trim()
        buf = buf.slice(idx + 1)
        if (!line) continue
        try { push(JSON.parse(line)) } catch { /* ignore */ }
      }
    })
    c.stderr.on('data', (chunk) => { errBuf = (errBuf + chunk).slice(-2000) })
    c.on('error', (err) => {
      if (child === c) {
        push({ event: 'error', message: err?.message || String(err) })
        state = { ...state, running: false, reason: 'spawn-error' }
      }
    })
    c.on('exit', (code, signal) => {
      if (child === c) {
        child = null
        push({ event: 'exited', code, signal: signal || undefined, message: errBuf ? errBuf.slice(-400) : undefined })
        state = { ...state, running: false, reason: `exited(${code ?? signal})`, pid: null }
        // 非用户停止的异常退出：按指数退避自动重启（上限 30s）。
        if (desired && desired.watch.enabled && desired.dirs.length > 0 && !restartTimer) {
          restartAttempts += 1
          const delayMs = Math.min(30000, 1000 * 2 ** Math.min(restartAttempts - 1, 5))
          push({ event: 'restarting', attempt: restartAttempts, delayMs, code, signal: signal || undefined })
          state = { ...state, reason: `restarting(${restartAttempts})` }
          restartTimer = setTimeout(() => {
            restartTimer = null
            if (desired) launch(desired)
          }, delayMs)
        }
      }
    })
    state = {
      running: true,
      reason: 'running',
      pid: c.pid ?? null,
      startedAt: new Date().toISOString(),
      intervalSec: settings.watch.intervalSec,
      silenceSec: settings.watch.silenceSec,
    }
    // 稳定运行 30 秒后清零重启计数。
    const resetTimer = setTimeout(() => {
      if (child === c) restartAttempts = 0
    }, 30000)
    if (typeof resetTimer.unref === 'function') resetTimer.unref()
  }

  const start = (settings) => {
    desired = settings
    if (restartTimer) { clearTimeout(restartTimer); restartTimer = null }
    if (!settings.watch.enabled) {
      if (child) stop('disabled')
      else {
        activeKey = JSON.stringify({ dirs: settings.dirs, exclude: settings.exclude, watch: settings.watch, python: settings.python })
        state = { ...state, running: false, reason: 'disabled', intervalSec: settings.watch.intervalSec, silenceSec: settings.watch.silenceSec }
      }
      return
    }
    if (!child) {
      launch(settings)
      return
    }
    // 配置变化：先终止旧监听进程，等它退出（或 1.5s 兜底）后再启动新进程，避免双写。
    const old = child
    child = null
    push({ event: 'stopped', reason: 'restart' })
    state = { ...state, running: false, reason: 'restarting', pid: null }
    let finished = false
    const fallback = setTimeout(() => finish(), 1500)
    const finish = () => {
      if (finished) return
      finished = true
      clearTimeout(fallback)
      if (desired) launch(desired)
    }
    old.once('exit', finish)
    try { old.kill() } catch { finish() }
  }

  return {
    start,
    stop,
    isRunning: () => Boolean(child),
    getActiveKey: () => activeKey,
    getState: () => ({ ...state, events: events.slice(-10) }),
  }
}

// ------------------------------------------------------------------ 输出 schema

const ERROR_OBJ = {
  type: 'object',
  additionalProperties: false,
  required: ['code', 'message'],
  properties: { code: { type: 'string' }, message: { type: 'string' } },
}

const SEARCH_RECORD = {
  type: 'object',
  additionalProperties: false,
  properties: {
    source: { type: 'string' },
    path: { type: 'string' },
    offset: { type: 'number' },
    score: { type: 'number' },
    similarity: { type: 'number' },
    snippet: { type: 'string' },
  },
}

const STATUS_ROW = {
  type: 'object',
  additionalProperties: false,
  properties: {
    name: { type: 'string' },
    path: { type: 'string' },
    exists: { type: 'boolean' },
    indexed: { type: 'boolean' },
    chunks: { type: 'number' },
    files: { type: 'number' },
    model: { type: 'string' },
    dims: { type: 'number' },
    chunk_mode: { type: 'string' },
    chunk_chars: { type: 'number' },
    built_at: { type: 'string' },
  },
}

const UPDATE_ROW = {
  type: 'object',
  additionalProperties: false,
  properties: {
    name: { type: 'string' },
    path: { type: 'string' },
    files: { type: 'number' },
    chunks: { type: 'number' },
    built_at: { type: 'string' },
    log: { type: 'string' },
    error: { type: 'string' },
  },
}

function parametersJsonSchema(properties, required = []) {
  return {
    type: 'object',
    additionalProperties: false,
    properties,
    ...(required.length ? { required } : {}),
  }
}

// ------------------------------------------------------------------ render

function renderSearch(args, value) {
  if (!value || value.ok === false) {
    const err = value?.error
    return `本地索引检索失败：${err ? `${err.code}: ${err.message}` : '未知错误'}`
  }
  const results = Array.isArray(value.results) ? value.results : []
  if (results.length === 0) return value.message || `没有找到与「${args?.query ?? value.query ?? ''}」相关的内容。`
  const confidence = value.confidence === 'high' ? '启发式置信：高'
    : value.confidence === 'low' ? '启发式置信：低' : ''
  const out = [`本地索引检索「${value.query ?? args?.query ?? ''}」：${results.length} 条${confidence ? `（${confidence}）` : ''}`]
  if (value.warning) out.push(`注意：${value.warning}`)
  results.forEach((h, i) => {
    out.push(`${i + 1}. [${h.source}] ${h.path}（片段 ${h.offset}，排序分 ${h.score}（归一化），原始余弦 ${h.similarity}）`)
    out.push(`   ${h.snippet}`)
  })
  if (value.message) out.push(value.message)
  return out.join('\n')
}

function renderUpdate(args, value) {
  if (!value) return '本地索引更新：无输出'
  const lines = []
  if (value.error) lines.push(`本地索引更新失败：${value.error.code}: ${value.error.message}`)
  else lines.push(value.ok === false ? '本地索引更新未完全成功：' : `本地索引更新完成（耗时 ${value.elapsed_s ?? '?'}s）`)
  for (const u of value.updated || []) {
    lines.push(`✓ ${u.name}（${u.path}）：${u.files} 个文件 / ${u.chunks} 个片段，${u.built_at || ''}`)
  }
  for (const f of value.failed || []) {
    lines.push(`✗ ${f.name}（${f.path}）：${f.error || '失败'}`)
  }
  return lines.join('\n')
}

function renderStatus(args, value) {
  if (!value || value.ok === false) {
    const err = value?.error
    return `本地索引状态获取失败：${err ? `${err.code}: ${err.message}` : '未知错误'}`
  }
  const o = value.ollama || {}
  const lines = []
  if (o.available) {
    lines.push(o.model_present
      ? `Ollama：可用（${o.models} 个模型，嵌入模型 ${o.model} 已安装）`
      : `Ollama：可用，但缺少嵌入模型 ${o.model} —— 请运行：${o.pull_command}`)
  } else {
    lines.push(`Ollama：不可用（${o.error || '无法连接'}）`)
  }
  lines.push(`已登记目录：${value.index_count} 个，总片段数 ${value.total_chunks}`)
  for (const r of value.indexes || []) {
    if (r.indexed) {
      lines.push(`- ${r.name}（${r.path}）：${r.files} 个文件 / ${r.chunks} 个片段，${r.chunk_mode} 分块，建立于 ${r.built_at}`)
    } else if (!r.exists) {
      lines.push(`- ${r.name}（${r.path}）：目录不存在`)
    } else {
      lines.push(`- ${r.name}（${r.path}）：尚未建立索引`)
    }
  }
  return lines.join('\n')
}

// 供 tests/js_smoke.mjs 做不依赖真实 DSH 进程的冒烟测试；不是插件对外 API。
export const __test = {
  DEFAULTS, normalizeDirs, normalizeExclude, sanitizePartial, mergeSettings,
  renderSearch, hostAllowed, sameOrigin, loadSettings,
}

// ------------------------------------------------------------------ apply

export function apply(ctx, config) {
  const settings = loadSettings(config)
  const worker = new BridgeWorker(() => settings)
  const watcher = createWatcher(() => settings, () => resolvePython(settings))
  let watcherStartTimer = null

  watcherStartTimer = setTimeout(() => {
    watcherStartTimer = null
    try { watcher.start(settings) } catch (err) {
      console.error(`[local-index] 启动监听器失败：${err?.message || err}`)
    }
  }, 0)
  if (typeof watcherStartTimer.unref === 'function') watcherStartTimer.unref()

  ctx.effect(() => () => {
    if (watcherStartTimer) clearTimeout(watcherStartTimer)
    if (watcherStartTimer) watcherStartTimer = null
    watcher.stop('dispose')
    worker.close('dispose')
  })

  ctx.effect(() => ctx.tools.register({
    name: 'local_index_search',
    description:
      '在已登记的本地资料目录（.rag 索引）里语义检索文档片段，默认向量+BM25 混合检索。'
      + '问“我之前存的那份××文件”“某某资料里怎么说”时先用它定位文件，再打开原文件看全文。'
      + '省略 dir 走跨索引融合检索；给 dir 只查那个已登记目录的索引。'
      + '注意：score 只是候选集内 min-max 归一化后的排序分，Top1=1.0 不是置信度；'
      + 'confidence=low 或带 warning 时不要当成可靠答案，应说明依据不足、改写查询或打开原文件核实。',
    parameters: parametersJsonSchema({
      query: { type: 'string', description: '检索问题或关键词，自然口语短句效果最好。' },
      dir: { type: 'string', description: '可选：只查这个已登记目录（必须是设置页里登记的目录之一）。省略则查全部索引。' },
      k: { type: 'number', description: '返回几个片段，默认 5，上限 50。' },
      hybrid: { type: 'boolean', description: '是否混合向量+BM25，默认 true；传 false 只用向量相似度。' },
    }, ['query']),
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        required: ['ok'],
        properties: {
          ok: { type: 'boolean' },
          mode: { type: 'string', enum: ['single', 'all'] },
          query: { type: 'string' },
          indexed: { type: 'boolean' },
          root: { type: 'string' },
          count: { type: 'number' },
          message: { type: 'string' },
          confidence: { type: 'string', enum: ['high', 'low'] },
          confidence_basis: {
            type: 'object',
            additionalProperties: false,
            properties: {
              best_similarity: { type: 'number' },
              lexical_coverage: { type: 'number' },
            },
          },
          warning: { type: 'string' },
          results: { type: 'array', items: SEARCH_RECORD },
          error: ERROR_OBJ,
        },
      },
      render: (args, value) => [{ type: 'text', text: renderSearch(args, value) }],
    },
    timeoutMs: 120000,
    async execute(args, exec) {
      const query = String(args?.query ?? '').trim()
      if (!query) throw new Error('local_index_search: query 不能为空')
      const k = Math.max(1, Math.min(50, Math.trunc(Number(args?.k ?? 5) || 5)))
      let dir
      if (args?.dir) {
        const entry = findRegistered(settings.dirs, args.dir)
        if (!entry) {
          throw new Error(`dir 必须是设置页里已登记的目录之一：${settings.dirs.map((d) => `${d.name}(${d.path})`).join('、') || '（尚未登记任何目录）'}`)
        }
        dir = entry.path
      }
      return worker.request('search', {
        dirs: settings.dirs,
        query,
        dir,
        k,
        hybrid: args?.hybrid !== false,
        alpha: settings.alpha,
        snippet_chars: Math.trunc(settings.snippetChars),
      }, { timeoutMs: 120000, signal: exec?.signal })
    },
  }))

  ctx.effect(() => ctx.tools.register({
    name: 'local_index_update',
    description:
      '增量更新本地文档索引（新增或改动过的文件会被重新向量化，未变的文件直接复用）。'
      + '传 dir 只更新那个已登记目录；省略 dir 更新全部已登记目录（大库可能要几分钟）。'
      + '只有 rebuild=true 才整目录重建，平时不要用。',
    parameters: parametersJsonSchema({
      dir: { type: 'string', description: '可选：只更新这个已登记目录的索引。省略则更新全部。' },
      rebuild: { type: 'boolean', description: '是否忽略增量、全部重建（慢，仅索引损坏或改分块参数时用），默认 false。' },
    }),
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        required: ['ok'],
        properties: {
          ok: { type: 'boolean' },
          rebuild: { type: 'boolean' },
          elapsed_s: { type: 'number' },
          message: { type: 'string' },
          updated: { type: 'array', items: UPDATE_ROW },
          failed: { type: 'array', items: UPDATE_ROW },
          error: ERROR_OBJ,
        },
      },
      render: (args, value) => [{ type: 'text', text: renderUpdate(args, value) }],
    },
    timeoutMs: settings.runTimeoutMs,
    async execute(args, exec) {
      const argv = []
      if (args?.dir) {
        const entry = findRegistered(settings.dirs, args.dir)
        if (!entry) {
          throw new Error(`dir 必须是设置页里已登记的目录之一：${settings.dirs.map((d) => `${d.name}(${d.path})`).join('、') || '（尚未登记任何目录）'}`)
        }
        argv.push('--dir', entry.path)
      }
      if (args?.rebuild === true) argv.push('--rebuild')
      return runBridgeOnce(settings, 'update', argv, { timeoutMs: settings.runTimeoutMs, signal: exec?.signal })
    },
  }))

  ctx.effect(() => ctx.tools.register({
    name: 'local_index_status',
    description:
      '查看本地文档索引状态：已登记哪些目录、各有多少文件与片段、什么时候建的、Ollama 与嵌入模型是否可用。'
      + '用户问“索引建好了吗”“检索怎么不工作”时用它诊断。不需要参数。',
    parameters: parametersJsonSchema({}),
    output: {
      schema: {
        type: 'object',
        additionalProperties: false,
        required: ['ok'],
        properties: {
          ok: { type: 'boolean' },
          ollama: {
            type: 'object',
            additionalProperties: false,
            properties: {
              available: { type: 'boolean' },
              models: { type: 'number' },
              model: { type: 'string' },
              model_present: { type: 'boolean' },
              pull_command: { type: 'string' },
              error: { type: 'string' },
            },
          },
          index_count: { type: 'number' },
          total_chunks: { type: 'number' },
          indexes: { type: 'array', items: STATUS_ROW },
          error: ERROR_OBJ,
        },
      },
      render: (args, value) => [{ type: 'text', text: renderStatus(args, value) }],
    },
    timeoutMs: 30000,
    async execute(args, exec) {
      return worker.request('status', {
        dirs: settings.dirs,
        ollama_timeout: 2,
      }, { timeoutMs: 30000, signal: exec?.signal })
    },
  }))

  ctx.inject(['webServer'], (web) => {
    const webServer = web.webServer

    function sendJson(res, status, payload) {
      const body = Buffer.from(JSON.stringify(payload), 'utf8')
      res.writeHead(status, {
        'content-type': 'application/json; charset=utf-8',
        'content-length': String(body.length),
        'cache-control': 'no-store',
      })
      res.end(body)
    }

    function readJsonBody(req) {
      return new Promise((resolveP, rejectP) => {
        const chunks = []
        let size = 0
        req.on('data', (c) => {
          size += c.length
          if (size > 256 * 1024) {
            rejectP(new Error('请求体过大'))
            req.destroy()
            return
          }
          chunks.push(c)
        })
        req.on('end', () => {
          if (chunks.length === 0) { resolveP({}); return }
          try {
            const data = JSON.parse(Buffer.concat(chunks).toString('utf8'))
            resolveP(data && typeof data === 'object' ? data : {})
          } catch {
            rejectP(new Error('请求体不是合法 JSON'))
          }
        })
        req.on('error', rejectP)
      })
    }

    function pythonInfo() {
      try {
        const py = resolvePython(settings)
        return { ok: true, active: py.label }
      } catch (err) {
        return { ok: false, error: err?.message || String(err) }
      }
    }

    function validateDirs(list) {
      for (const d of list) {
        if (!isAbsolute(d.path)) return `目录必须是绝对路径：${d.path}`
        if (!existsSync(d.path)) return `目录不存在：${d.path}`
        try {
          if (!statSync(d.path).isDirectory()) return `不是文件夹：${d.path}`
        } catch {
          return `无法访问目录：${d.path}`
        }
      }
      return null
    }
    function validateRawDirs(rawList) {
      if (!Array.isArray(rawList)) return null
      for (const item of rawList) {
        const raw = typeof item === 'string' ? item : item && typeof item === 'object' ? item.path : ''
        const p = String(raw ?? '').trim().replace(/^"|"$/g, '')
        if (!p) continue
        if (!isAbsolute(p)) return `目录必须是绝对路径：${p}`
      }
      return null
    }

    ctx.effect(() => webServer.register({
      kind: 'exact',
      path: `${API}/status`,
      async handler(req, res) {
        if (req.method !== 'GET') return sendJson(res, 405, { ok: false, error: 'method not allowed' })
        if (!sameOrigin(req)) return sendJson(res, 403, { ok: false, error: '请求来源校验失败' })
        try {
          const status = await worker.request('status', {
            dirs: settings.dirs,
            ollama_timeout: 2,
          }, { timeoutMs: 30000 })
          sendJson(res, 200, {
            ok: true,
            config: publicConfig(settings),
            status,
            watch: watcher.getState(),
            python: pythonInfo(),
          })
        } catch (err) {
          sendJson(res, 500, { ok: false, error: err?.message || String(err) })
        }
      },
    }))

    ctx.effect(() => webServer.register({
      kind: 'exact',
      path: `${API}/config`,
      async handler(req, res) {
        if (!sameOrigin(req)) return sendJson(res, 403, { ok: false, error: '请求来源校验失败' })
        if (req.method === 'GET') {
          sendJson(res, 200, { ok: true, config: publicConfig(settings), watch: watcher.getState() })
          return
        }
        if (req.method !== 'POST') return sendJson(res, 405, { ok: false, error: 'method not allowed' })
        let body
        try { body = await readJsonBody(req) } catch (err) {
          sendJson(res, 400, { ok: false, error: err?.message || '请求体错误' })
          return
        }
        const patch = sanitizePartial(body)
        if (patch.dirs !== undefined) {
          const problem = validateRawDirs(body.dirs) || validateDirs(patch.dirs)
          if (problem) {
            sendJson(res, 400, { ok: false, error: problem })
            return
          }
        }
        const before = JSON.stringify({ dirs: settings.dirs, exclude: settings.exclude, watch: settings.watch, python: settings.python })
        const next = mergeSettings(settings, patch)
        try {
          saveSettings(next)
        } catch (err) {
          sendJson(res, 500, { ok: false, error: `保存设置失败：${err?.message || err}` })
          return
        }
        Object.assign(settings, next)
        settings.watch = next.watch
        settings.dirs = next.dirs
        const after = JSON.stringify({ dirs: settings.dirs, exclude: settings.exclude, watch: settings.watch, python: settings.python })
        const watcherChanged = before !== after
        const pythonChanged = patch.python !== undefined
        if (pythonChanged) {
          pythonCache = { key: null, value: null }
          worker.close('python 解释器已更改')
        }
        if (watcherChanged) {
          try { watcher.start(settings) } catch (err) {
            sendJson(res, 200, { ok: true, config: publicConfig(settings), watch: watcher.getState(), hot: false, warning: `监听器启动失败：${err?.message || err}` })
            return
          }
        }
        sendJson(res, 200, {
          ok: true,
          config: publicConfig(settings),
          watch: watcher.getState(),
          hot: !watcherChanged,
          note: watcherChanged ? '已保存并重启监听器' : '已热更新（监听器未重启）',
        })
      },
    }))

    ctx.effect(() => webServer.register({
      kind: 'exact',
      path: `${API}/update`,
      async handler(req, res) {
        if (req.method !== 'POST') return sendJson(res, 405, { ok: false, error: 'method not allowed' })
        if (!sameOrigin(req)) return sendJson(res, 403, { ok: false, error: '请求来源校验失败' })
        let body
        try { body = await readJsonBody(req) } catch (err) {
          sendJson(res, 400, { ok: false, error: err?.message || '请求体错误' })
          return
        }
        const argv = []
        if (body?.dir) {
          const entry = findRegistered(settings.dirs, body.dir)
          if (!entry) {
            sendJson(res, 400, { ok: false, error: 'dir 必须是已登记目录之一' })
            return
          }
          argv.push('--dir', entry.path)
        }
        if (body?.rebuild === true) argv.push('--rebuild')
        try {
          const payload = await runBridgeOnce(settings, 'update', argv, { timeoutMs: settings.runTimeoutMs })
          sendJson(res, 200, payload)
        } catch (err) {
          sendJson(res, 500, { ok: false, error: err?.message || String(err) })
        }
      },
    }))
  })
}
