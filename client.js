/**
 * dsh-local-index — 设置页（浏览器半区）。
 *
 * 只做三件事：管理已登记目录与检索/监听设置（热更新）、展示索引与 Ollama 状态、
 * 触发一次增量更新。数据通道是宿主半区注册的 /local-index/api/*（同源 fetch），
 * 不 require 任何 @deepseek-ai/dsh-client-*。
 */
window.__ModuleLoader__.load({
  id: 'dsh-local-index',
  factory(require) {
    const React = require('react')
    const h = React.createElement

    const NS = 'localIndex'

    const ZH = {
      nav: '本地索引',
      title: '本地索引与混合检索',
      description: '让对话能检索已登记的本地文件夹（向量 + BM25 混合打分），并在文件变动后自动补齐索引。',
      statusTitle: '服务状态',
      ollamaOn: 'Ollama：可用（{count} 个模型）',
      ollamaNoModel: 'Ollama：可用，但缺少嵌入模型 {model} —— 请运行：{cmd}',
      ollamaOff: 'Ollama：不可用（{error}）',
      watchOn: '后台监听：运行中（pid {pid}，每 {interval} 秒轮询，安静 {silence} 秒后重建）',
      watchOff: '后台监听：未运行（{reason}）',
      eventLog: '最近事件',
      noEvents: '暂无事件',
      indexesTitle: '已登记目录',
      emptyIndexes: '还没有登记任何目录。',
      notIndexed: '未建索引',
      missingDir: '目录不存在',
      filesChunks: '{files} 个文件 · {chunks} 个片段 · {dims} 维 · {built}',
      totalChunks: '共 {count} 个片段',
      dirsTitle: '登记目录',
      dirsHint: '只能检索这里列出的文件夹（及其子文件夹）。添加或移除后点「保存设置」。索引文件保存在各目录下的 .rag/ 里。',
      excludeLabel: '排除规则',
      excludeHint: '每行一条：目录名（如 area 1）、相对路径（如 tests/fixtures）或通配符（如 *_asar*）。命中任何规则的文件夹和文件都不会被索引；内置还会跳过 .git、.rag、area 1、rag_eval、.pylibs 等。修改后保存会重建监听器，下次更新生效。',
      excludePlaceholder: '例如：\n插件开发区\nwork area file\n*.tmp',
      addDir: '添加目录',
      dirPlaceholder: '文件夹绝对路径，如 C:\\Users\\me\\Documents',
      remove: '移除',
      emptyDirs: '还没有登记目录，添加一个吧。',
      configTitle: '检索与监听设置',
      snippetLabel: '返回片段字数',
      snippetHint: '检索结果里每段摘要保留多少字（50–2000）',
      alphaLabel: '混合权重 α',
      alphaHint: '0.6 表示 60% 向量 + 40% 关键词；调低更看关键词，调高更看语义',
      pythonLabel: 'Python 解释器',
      pythonHint: '留空自动探测（优先 DSH 自带运行时 Python，其次 PATH 上的 python / py）。一般不用填。',
      watchLabel: '后台自动补索引',
      watchHint: '开启后常驻监听已登记目录，新文件安静若干秒后自动增量重建',
      intervalLabel: '轮询间隔（秒）',
      silenceLabel: '静默秒数',
      advanced: '高级',
      save: '保存设置',
      saving: '保存中…',
      refresh: '刷新状态',
      refreshing: '读取中…',
      update: '立即增量更新',
      updating: '正在更新（大库可能要几分钟）…',
      savedHot: '已保存并热更新（监听器未重启）。',
      savedRestart: '已保存并重启监听器。',
      updated: '更新完成：{summary}',
      loadFailed: '读取状态失败：{error}',
      saveFailed: '保存失败：{error}',
      updateFailed: '更新失败：{error}',
      settingsFile: '设置文件：{file}',
      startupHint: '保存检索参数会立即生效；只有目录、监听开关/间隔或 Python 变化才会重启监听器，插件本身不会重载。',
      pythonActive: '当前 Python：{label}',
      pythonFailed: 'Python 不可用：{error}',
    }

    const EN = {
      nav: 'Local index',
      title: 'Local index & hybrid search',
      description: 'Let the conversation search registered local folders (vector + BM25), and backfill indexes automatically when files change.',
      statusTitle: 'Service status',
      ollamaOn: 'Ollama: available ({count} models)',
      ollamaNoModel: 'Ollama: available, but embedding model {model} is missing — run: {cmd}',
      ollamaOff: 'Ollama: unavailable ({error})',
      watchOn: 'Background watcher: running (pid {pid}, polls every {interval}s, rebuilds after {silence}s of quiet)',
      watchOff: 'Background watcher: not running ({reason})',
      eventLog: 'Recent events',
      noEvents: 'No events yet',
      indexesTitle: 'Registered folders',
      emptyIndexes: 'No folder registered yet.',
      notIndexed: 'not indexed',
      missingDir: 'folder missing',
      filesChunks: '{files} files · {chunks} chunks · {dims}d · {built}',
      totalChunks: '{count} chunks in total',
      dirsTitle: 'Registered folders',
      dirsHint: 'Only folders listed here (and their subfolders) can be searched. Click "Save" after adding or removing. Index data lives in each folder\'s .rag/.',
      excludeLabel: 'Exclude rules',
      excludeHint: 'One rule per line: folder name (e.g. area 1), relative path (e.g. tests/fixtures) or wildcard (e.g. *_asar*). Matching folders and files are never indexed. Built-ins also skip .git, .rag, area 1, rag_eval, .pylibs, etc. Saving restarts the watcher; rules apply on the next update.',
      excludePlaceholder: 'e.g.\n插件开发区\nwork area file\n*.tmp',
      addDir: 'Add folder',
      dirPlaceholder: 'Absolute folder path, e.g. C:\\Users\\me\\Documents',
      remove: 'Remove',
      emptyDirs: 'No folder yet — add one.',
      configTitle: 'Search & watcher settings',
      snippetLabel: 'Snippet characters',
      snippetHint: 'How many characters of each hit to keep (50–2000)',
      alphaLabel: 'Hybrid weight α',
      alphaHint: '0.6 means 60% vector + 40% keywords; lower favors keywords, higher favors semantics',
      pythonLabel: 'Python interpreter',
      pythonHint: 'Leave empty for auto-detect (DSH runtime Python first, then python / py on PATH).',
      watchLabel: 'Auto-backfill index',
      watchHint: 'Keep watching registered folders and rebuild incrementally once changes settle',
      intervalLabel: 'Poll interval (s)',
      silenceLabel: 'Quiet seconds',
      advanced: 'Advanced',
      save: 'Save',
      saving: 'Saving…',
      refresh: 'Refresh',
      refreshing: 'Loading…',
      update: 'Update now',
      updating: 'Updating (a big folder can take minutes)…',
      savedHot: 'Saved and hot-updated (watcher untouched).',
      savedRestart: 'Saved and watcher restarted.',
      updated: 'Update finished: {summary}',
      loadFailed: 'Could not load status: {error}',
      saveFailed: 'Save failed: {error}',
      updateFailed: 'Update failed: {error}',
      settingsFile: 'Settings file: {file}',
      startupHint: 'Search parameters take effect immediately; only folder/watch/Python changes restart the watcher. The plugin itself is never reloaded.',
      pythonActive: 'Active Python: {label}',
      pythonFailed: 'Python unavailable: {error}',
    }

    const styles = {
      wrap: {
        display: 'flex',
        flexDirection: 'column',
        gap: '16px',
        padding: '4px 0 24px',
        fontSize: '13px',
        color: 'var(--dsw-alias-label-primary)',
      },
      head: { display: 'flex', flexDirection: 'column', gap: '4px' },
      title: { fontSize: '14px', fontWeight: 600 },
      desc: { fontSize: '12px', color: 'var(--dsw-alias-label-tertiary)', lineHeight: 1.5 },
      card: {
        border: '1px solid var(--dsw-alias-border-l1)',
        borderRadius: '8px',
        padding: '12px',
        background: 'var(--dsw-alias-bg-layer-1)',
        display: 'flex',
        flexDirection: 'column',
        gap: '10px',
      },
      cardTitle: { fontSize: '13px', fontWeight: 600 },
      row: { display: 'flex', flexDirection: 'column', gap: '4px' },
      label: { fontSize: '12px', color: 'var(--dsw-alias-label-secondary)' },
      hint: { fontSize: '11px', color: 'var(--dsw-alias-label-tertiary)', lineHeight: 1.45 },
      input: {
        width: '100%',
        boxSizing: 'border-box',
        padding: '6px 8px',
        fontSize: '12px',
        color: 'var(--dsw-alias-label-primary)',
        background: 'var(--dsw-alias-bg-base)',
        border: '1px solid var(--dsw-alias-border-l2)',
        borderRadius: '6px',
        outline: 'none',
      },
      textarea: {
        width: '100%',
        minHeight: '64px',
        boxSizing: 'border-box',
        padding: '6px 8px',
        fontSize: '12px',
        fontFamily: 'ui-monospace, monospace',
        color: 'var(--dsw-alias-label-primary)',
        background: 'var(--dsw-alias-bg-base)',
        border: '1px solid var(--dsw-alias-border-l2)',
        borderRadius: '6px',
        outline: 'none',
        resize: 'vertical',
      },
      grid2: { display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(140px, 1fr))', gap: '10px' },
      line: { display: 'flex', gap: '8px', alignItems: 'baseline', fontSize: '12px' },
      dim: { color: 'var(--dsw-alias-label-tertiary)' },
      ok: { color: 'var(--dsw-alias-state-success-primary)' },
      bad: { color: 'var(--dsw-alias-state-error-primary)' },
      indexRow: {
        display: 'flex',
        flexDirection: 'column',
        gap: '2px',
        padding: '6px 0',
        borderTop: '1px solid var(--dsw-alias-border-l1)',
      },
      dirRow: {
        display: 'flex',
        gap: '8px',
        alignItems: 'center',
        padding: '6px 0',
        borderTop: '1px solid var(--dsw-alias-border-l1)',
      },
      dirText: { flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', gap: '1px' },
      path: { fontSize: '11px', color: 'var(--dsw-alias-label-tertiary)', wordBreak: 'break-all' },
      addRow: { display: 'flex', gap: '8px', alignItems: 'center' },
      buttons: { display: 'flex', gap: '8px', flexWrap: 'wrap', alignItems: 'center' },
      button: {
        padding: '6px 12px',
        fontSize: '12px',
        borderRadius: '6px',
        border: '1px solid var(--dsw-alias-border-l2)',
        background: 'var(--dsw-alias-bg-layer-2)',
        color: 'var(--dsw-alias-label-primary)',
        cursor: 'pointer',
      },
      primary: {
        background: 'var(--dsw-alias-brand-primary)',
        borderColor: 'var(--dsw-alias-brand-primary)',
        color: '#fff',
      },
      disabled: { opacity: 0.55, cursor: 'default' },
      message: { fontSize: '12px', color: 'var(--dsw-alias-state-success-primary)' },
      error: { fontSize: '12px', color: 'var(--dsw-alias-state-error-primary)' },
      events: { display: 'flex', flexDirection: 'column', gap: '2px', fontFamily: 'ui-monospace, monospace', fontSize: '11px' },
      checkboxLine: { display: 'flex', gap: '8px', alignItems: 'center' },
    }

    function api(path) {
      return new URL(String(path).replace(/^\/+/, ''), document.baseURI).pathname
    }

    async function request(path, options) {
      const response = await fetch(api(`local-index/api/${path}`), {
        headers: { accept: 'application/json', 'content-type': 'application/json' },
        ...options,
      })
      const text = await response.text()
      let payload
      try {
        payload = text === '' ? {} : JSON.parse(text)
      } catch {
        throw new Error(`${response.status}: ${text.slice(0, 200)}`)
      }
      if (!response.ok || payload.ok === false) {
        const raw = payload?.error
        const detail = (typeof raw === 'string' ? raw : raw?.message)
          ?? payload?.message ?? `HTTP ${response.status}`
        throw new Error(detail)
      }
      return payload
    }

    function format(t, template, values) {
      return String(template).replace(/\{(\w+)\}/g, (match, key) => (values[key] === undefined ? match : String(values[key])))
    }

    function baseName(path) {
      const parts = String(path).replace(/[\\/]+$/, '').split(/[\\/]/)
      return parts[parts.length - 1] || String(path)
    }

    function makeSection(t) {
      return function LocalIndexSection() {
        const [loading, setLoading] = React.useState(true)
        const [busy, setBusy] = React.useState('')
        const [error, setError] = React.useState('')
        const [message, setMessage] = React.useState('')
        const [status, setStatus] = React.useState(null)
        const [watch, setWatch] = React.useState(null)
        const [settingsFile, setSettingsFile] = React.useState('')
        const [pyInfo, setPyInfo] = React.useState(null)
        const [form, setForm] = React.useState(null)
        const [newDir, setNewDir] = React.useState('')

        const applyConfig = React.useCallback((config) => {
          setForm({
            dirs: Array.isArray(config.dirs) ? config.dirs.map((d) => ({ name: String(d.name ?? ''), path: String(d.path ?? '') })) : [],
            excludeText: Array.isArray(config.exclude) ? config.exclude.join('\n') : '',
            python: String(config.python ?? ''),
            snippetChars: String(config.snippetChars ?? 300),
            alpha: String(config.alpha ?? 0.6),
            watchEnabled: config.watch?.enabled !== false,
            intervalSec: String(config.watch?.intervalSec ?? 15),
            silenceSec: String(config.watch?.silenceSec ?? 30),
          })
          if (config.settingsFile) setSettingsFile(String(config.settingsFile))
        }, [])

        const refresh = React.useCallback(async () => {
          setLoading(true)
          setError('')
          try {
            const payload = await request('status', { method: 'GET' })
            setStatus(payload.status ?? null)
            setWatch(payload.watch ?? null)
            setPyInfo(payload.python ?? null)
            applyConfig(payload.config ?? {})
          } catch (failure) {
            setError(format(t, t('loadFailed'), { error: failure.message }))
          } finally {
            setLoading(false)
          }
        }, [applyConfig, t])

        React.useEffect(() => {
          void refresh()
        }, [refresh])

        const patch = (key, value) => setForm((prev) => (prev === null ? prev : { ...prev, [key]: value }))

        function addDir() {
          const value = newDir.trim()
          if (value === '') return
          setForm((prev) => {
            if (prev === null) return prev
            return { ...prev, dirs: [...prev.dirs, { name: baseName(value), path: value }] }
          })
          setNewDir('')
        }

        function removeDir(index) {
          setForm((prev) => (prev === null ? prev : { ...prev, dirs: prev.dirs.filter((_, i) => i !== index) }))
        }

        async function save() {
          if (form === null) return
          setBusy('save')
          setError('')
          setMessage('')
          try {
            const payload = await request('config', {
              method: 'POST',
              body: JSON.stringify({
                dirs: form.dirs,
                exclude: form.excludeText,
                python: form.python,
                snippetChars: Number(form.snippetChars),
                alpha: Number(form.alpha),
                watch: {
                  enabled: form.watchEnabled,
                  intervalSec: Number(form.intervalSec),
                  silenceSec: Number(form.silenceSec),
                },
              }),
            })
            if (payload.config) applyConfig(payload.config)
            if (payload.watch) setWatch(payload.watch)
            setMessage(payload.hot ? t('savedHot') : t('savedRestart'))
            await refresh()
          } catch (failure) {
            setError(format(t, t('saveFailed'), { error: failure.message }))
          } finally {
            setBusy('')
          }
        }

        async function updateNow() {
          setBusy('update')
          setError('')
          setMessage('')
          try {
            const payload = await request('update', { method: 'POST', body: JSON.stringify({}) })
            const rows = (payload.updated ?? []).map((row) => `${row.name} ${row.files}/${row.chunks}`)
            setMessage(format(t, t('updated'), { summary: rows.join('，') || '—' }))
            await refresh()
          } catch (failure) {
            setError(format(t, t('updateFailed'), { error: failure.message }))
          } finally {
            setBusy('')
          }
        }

        const ollama = status?.ollama
        const indexes = status?.indexes ?? []
        const ollamaLine = ollama?.available
          ? (ollama.model_present
            ? h('span', { style: styles.ok }, format(t, t('ollamaOn'), { count: ollama.models ?? 0 }))
            : h('span', { style: styles.bad }, format(t, t('ollamaNoModel'), { model: ollama.model ?? '', cmd: ollama.pull_command ?? '' })))
          : h('span', { style: styles.bad }, format(t, t('ollamaOff'), { error: ollama?.error ?? '—' }))

        const watchLine = watch?.running
          ? h('span', { style: styles.ok }, format(t, t('watchOn'), {
            pid: watch.pid ?? '?',
            interval: watch.intervalSec,
            silence: watch.silenceSec,
          }))
          : h('span', { style: styles.dim }, format(t, t('watchOff'), { reason: watch?.reason ?? '—' }))

        const pythonLine = pyInfo
          ? (pyInfo.ok
            ? h('span', { style: styles.dim }, format(t, t('pythonActive'), { label: pyInfo.active }))
            : h('span', { style: styles.bad }, format(t, t('pythonFailed'), { error: pyInfo.error })))
          : null

        const events = watch?.events ?? []

        return h('div', { style: styles.wrap },
          h('div', { style: styles.head },
            h('div', { style: styles.title }, t('title')),
            h('div', { style: styles.desc }, t('description')),
          ),

          h('div', { style: styles.card },
            h('div', { style: styles.cardTitle }, t('statusTitle')),
            h('div', { style: styles.line }, ollamaLine),
            h('div', { style: styles.line }, watchLine),
            pythonLine ? h('div', { style: styles.line }, pythonLine) : null,
            h('div', { style: styles.cardTitle }, t('eventLog')),
            events.length === 0
              ? h('div', { style: styles.dim }, t('noEvents'))
              : h('div', { style: styles.events }, events.map((event, index) => h('div', { key: `${event.at}-${index}`, style: styles.dim },
                `${(event.at ?? '').slice(11, 19)}  ${event.event ?? '—'}${event.name ? ` · ${event.name}` : ''}${event.added !== undefined ? ` +${event.added}/~${event.changed}/-${event.removed}` : ''}${event.chunks !== undefined ? ` → ${event.chunks}` : ''}${event.error ? ` · ${event.error}` : ''}`,
              ))),
            h('div', { style: styles.buttons },
              h('button', {
                type: 'button',
                style: loading ? { ...styles.button, ...styles.disabled } : styles.button,
                disabled: loading,
                onClick: () => { void refresh() },
              }, loading ? t('refreshing') : t('refresh')),
              h('button', {
                type: 'button',
                style: busy === 'update' ? { ...styles.button, ...styles.disabled } : styles.button,
                disabled: busy !== '',
                onClick: () => { void updateNow() },
              }, busy === 'update' ? t('updating') : t('update')),
            ),
          ),

          h('div', { style: styles.card },
            h('div', { style: styles.cardTitle }, `${t('indexesTitle')} · ${format(t, t('totalChunks'), { count: status?.total_chunks ?? 0 })}`),
            indexes.length === 0
              ? h('div', { style: styles.dim }, t('emptyIndexes'))
              : indexes.map((row) => h('div', { key: `${row.name}-${row.path}`, style: styles.indexRow },
                h('div', { style: styles.line },
                  h('strong', null, row.name),
                  h('span', { style: styles.dim }, row.path),
                ),
                h('div', { style: styles.hint },
                  row.indexed
                    ? format(t, t('filesChunks'), {
                      files: row.files,
                      chunks: row.chunks,
                      dims: row.dims,
                      built: row.built_at,
                    })
                    : (row.exists ? t('notIndexed') : t('missingDir'))),
              )),
          ),

          h('div', { style: styles.card },
            h('div', { style: styles.cardTitle }, t('dirsTitle')),
            h('div', { style: styles.hint }, t('dirsHint')),
            form === null || form.dirs.length === 0
              ? h('div', { style: styles.dim }, t('emptyDirs'))
              : form.dirs.map((d, index) => h('div', { key: `${d.path}-${index}`, style: styles.dirRow },
                h('div', { style: styles.dirText },
                  h('span', null, d.name || baseName(d.path)),
                  h('span', { style: styles.path }, d.path),
                ),
                h('button', {
                  type: 'button',
                  style: { ...styles.button, ...styles.disabled },
                  disabled: form === null || busy !== '',
                  onClick: () => removeDir(index),
                }, t('remove')),
              )),
            h('div', { style: styles.addRow },
              h('input', {
                style: styles.input,
                type: 'text',
                placeholder: t('dirPlaceholder'),
                value: newDir,
                disabled: form === null,
                onChange: (event) => setNewDir(event.target.value),
                onKeyDown: (event) => { if (event.key === 'Enter') addDir() },
              }),
              h('button', {
                type: 'button',
                style: form === null || newDir.trim() === '' ? { ...styles.button, ...styles.disabled } : styles.button,
                disabled: form === null || newDir.trim() === '' || busy !== '',
                onClick: addDir,
              }, t('addDir')),
            ),
            h('div', { style: styles.row },
              h('label', { style: styles.label }, t('excludeLabel')),
              h('textarea', {
                style: styles.textarea,
                placeholder: t('excludePlaceholder'),
                value: form?.excludeText ?? '',
                disabled: form === null,
                onChange: (event) => patch('excludeText', event.target.value),
              }),
              h('div', { style: styles.hint }, t('excludeHint')),
            ),
          ),

          h('div', { style: styles.card },
            h('div', { style: styles.cardTitle }, t('configTitle')),
            h('div', { style: styles.grid2 },
              h('div', { style: styles.row },
                h('label', { style: styles.label }, t('snippetLabel')),
                h('input', {
                  style: styles.input,
                  type: 'number',
                  min: 50,
                  max: 2000,
                  step: 50,
                  value: form?.snippetChars ?? '',
                  disabled: form === null,
                  onChange: (event) => patch('snippetChars', event.target.value),
                }),
                h('div', { style: styles.hint }, t('snippetHint')),
              ),
              h('div', { style: styles.row },
                h('label', { style: styles.label }, t('alphaLabel')),
                h('input', {
                  style: styles.input,
                  type: 'number',
                  min: 0,
                  max: 1,
                  step: 0.05,
                  value: form?.alpha ?? '',
                  disabled: form === null,
                  onChange: (event) => patch('alpha', event.target.value),
                }),
                h('div', { style: styles.hint }, t('alphaHint')),
              ),
            ),
            h('div', { style: styles.checkboxLine },
              h('input', {
                type: 'checkbox',
                checked: form?.watchEnabled === true,
                disabled: form === null,
                onChange: (event) => patch('watchEnabled', event.target.checked),
              }),
              h('label', { style: styles.label }, t('watchLabel')),
            ),
            h('div', { style: styles.hint }, t('watchHint')),
            form?.watchEnabled === true
              ? h('div', { style: styles.grid2 },
                h('div', { style: styles.row },
                  h('label', { style: styles.label }, t('intervalLabel')),
                  h('input', {
                    style: styles.input,
                    type: 'number',
                    min: 5,
                    max: 600,
                    step: 5,
                    value: form?.intervalSec ?? '',
                    onChange: (event) => patch('intervalSec', event.target.value),
                  }),
                ),
                h('div', { style: styles.row },
                  h('label', { style: styles.label }, t('silenceLabel')),
                  h('input', {
                    style: styles.input,
                    type: 'number',
                    min: 0,
                    max: 3600,
                    step: 5,
                    value: form?.silenceSec ?? '',
                    onChange: (event) => patch('silenceSec', event.target.value),
                  }),
                ),
              )
              : null,
            h('details', null,
              h('summary', { style: styles.hint }, t('advanced')),
              h('div', { style: styles.row },
                h('label', { style: styles.label }, t('pythonLabel')),
                h('input', {
                  style: styles.input,
                  type: 'text',
                  value: form?.python ?? '',
                  disabled: form === null,
                  onChange: (event) => patch('python', event.target.value),
                }),
                h('div', { style: styles.hint }, t('pythonHint')),
              ),
            ),
            h('div', { style: styles.hint }, t('startupHint')),
            settingsFile !== '' ? h('div', { style: styles.hint }, format(t, t('settingsFile'), { file: settingsFile })) : null,
            h('div', { style: styles.buttons },
              h('button', {
                type: 'button',
                style: busy !== '' || form === null ? { ...styles.button, ...styles.primary, ...styles.disabled } : { ...styles.button, ...styles.primary },
                disabled: busy !== '' || form === null,
                onClick: () => { void save() },
              }, busy === 'save' ? t('saving') : t('save')),
            ),
          ),

          error !== '' ? h('div', { style: styles.error }, error) : null,
          message !== '' ? h('div', { style: styles.message }, message) : null,
        )
      }
    }

    return {
      inject: ['slots', 'locale'],
      apply(ctx) {
        // 同一 (ns, locale) 重复注册会抛错，所以字典注册要跟着插件生命周期回收。
        ctx.effect(() => ctx.locale.register(NS, 'zh', ZH))
        ctx.effect(() => ctx.locale.register(NS, 'en', EN))
        const t = ctx.locale.bind(NS)
        const Section = makeSection(t)
        ctx.slots.inject('settings.section', () => ctx.slots.register({
          name: 'settings.section',
          id: 'local-index',
          order: 25,
          label: () => t('nav'),
        }, Section))
      },
    }
  },
})
