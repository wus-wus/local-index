# dsh-local-index

DeepSeek Harness（DSH）插件：给模型检索**你自己登记的本地资料目录**。它把目录里的文档切成片段，用 Ollama 的 `nomic-embed-text` 做向量嵌入，再结合 BM25 做混合检索；文档原文留在本机，不会上传到远端。

- 版本：**0.3.0**
- 实测环境：**Windows + DeepSeek Harness 0.4.0-rc.2**
- 本插件仅依赖 DSH 自带接口和本机 Python/Ollama，不依赖开发机上的 `area 1` 目录。

## 功能

| 工具 | 作用 |
| --- | --- |
| `local_index_search` | 在已登记目录里做混合检索（默认 0.6 向量 + 0.4 BM25）。省略 `dir` 查全部已登记目录；给 `dir` 只查该目录。 |
| `local_index_update` | 增量更新索引：重新嵌入新增或变化的文件，未变文件直接复用。只有 `rebuild: true` 才整目录重建。 |
| `local_index_status` | 查看已登记目录、文件数、片段数、建立时间，以及 Ollama 与嵌入模型状态。 |

设置页入口：**设置 → 本地索引**。可以增删已登记目录、调整检索/监听参数与**排除规则**、查看状态和最近事件、手动“立即增量更新”。保存时检索参数热生效；目录、排除规则、监听开关/间隔或 Python 解释器变化才重启监听器。

## 环境要求

1. **Windows**（当前版本按 Windows 路径与进程管理实现；macOS/Linux 未验证）。
2. **DSH `^0.4.0-rc.2`**。
3. **Python 3.9+**：需要 `numpy`、`python-docx`、`python-pptx`；解析 PDF 还需要 `pypdf`。DSH 自带运行时通常已带前三个包；若自动探测到的是系统 Python，请先安装：
   ```powershell
   python -m pip install -r py/requirements.txt
   ```
   发布包与 GitHub 源码都附带 `pypdf` 到 `py/.pylibs/`（`.gitignore` 已显式保留 `py/.pylibs/`）；若自行删除了该目录，请用上面的命令安装依赖。Python 探测会实际导入 numpy、python-docx、python-pptx、pypdf，缺任一依赖会明确报错。
4. **Ollama** 正在运行，且已拉取嵌入模型：
   ```powershell
   ollama pull nomic-embed-text
   ollama list
   ```
   默认地址 `http://127.0.0.1:11434`，可用环境变量 `OLLAMA_HOST` 覆盖。

Python 解释器探测顺序：设置页中填写的路径（填写后优先且不再回退）→ `DSH_PYTHON` 环境变量 → DSH runtime 目录 `~/.dsh/dsh-runtimes/*/dependencies/python` → PATH 上的 `python` / `py`。设置页留空即自动探测。

## 安装

### 方式 A：本地发布包（推荐分享）

在 DSH 中调用插件管理器，`target` 填发布包 `.tgz` 的**绝对路径**：

```json
{
  "action": "install_bundle",
  "target": "C:/path/to/dsh-local-index-0.3.0.tgz"
}
```

也可以直接填插件包目录的绝对路径（开发者本机目录安装）：

```json
{
  "action": "install_bundle",
  "target": "C:/path/to/dsh-local-index"
}
```

### 方式 B：从 GitHub 安装

仓库根目录即本插件包目录，发布 tag 为 `v0.3.0`。在 DSH 插件管理器里把 `target` 填为 git 规格（版本引用会固定在对应 commit）：

```json
{
  "action": "install_bundle",
  "target": "github:YOUR_GITHUB_NAME/dsh-local-index#v0.3.0"
}
```

DSH 插件管理器也支持绝对本地路径、tarball 与 Git URL。**不要填相对路径**。GitHub 源码安装需要先安装 Python 依赖（见上文）。

安装后若插件列表或设置页尚未刷新，按 DSH 提示重载插件/重启 DSH 一次。若 Ollama 未启动或缺少模型，插件仍可安装，但检索会返回明确的 `EMBED_UNAVAILABLE`；启动 Ollama 并拉取模型后直接重试即可。

## 首次使用

1. 打开 DSH 的 **设置 → 本地索引**。
2. 点“添加目录”，选择要检索的资料文件夹（必须是已存在的绝对路径），保存设置。
3. 点“立即增量更新”，或者保持“后台自动补索引”开启，等待首次建库完成。
4. 在对话里让助手使用 `local_index_search` 检索，例如“查一下我之前存的××资料里怎么说”。

首次建库会把嵌入向量写入对应目录下的 `.rag/` 缓存；不会修改原文档。新登记目录若还没有索引，后台监听器会在检测到文件后自动补建，也可以手动更新。

## 设置文件

配置保存在 `~/.dsh/local-index/settings.json`（Windows 即 `C:\Users\<用户名>\.dsh\local-index\settings.json`），可用环境变量 `DSH_LOCAL_INDEX_SETTINGS` 指向其他文件。插件带的 `cordis.patch.yml` 不含任何本机路径。

示例：

```json
{
  "dirs": [
    { "name": "我的资料", "path": "D:\\docs" }
  ],
  "python": "",
  "alpha": 0.6,
  "snippetChars": 300,
  "exclude": ["tests/fixtures", "插件开发区", "area  1"],
  "runTimeoutMs": 900000,
  "watch": {
    "enabled": true,
    "intervalSec": 15,
    "silenceSec": 30
  }
}
```

- `dirs`：已登记目录（显示名 + 绝对路径，显示名自动去重）。工具参数 `dir` 可以是目录路径或显示名，未登记目录和 `..` 逃逸会被拒绝。
- `alpha`：混合检索权重（0–1，越大向量权重越高）。
- `snippetChars`：返回给模型的每个片段长度上限。
- `exclude`：额外排除规则，每行一条（设置页里是文本框）。可写目录名（如 `插件开发区`）、相对路径（如 `tests/fixtures`）或通配符（如 `work*/private`）；命中的目录/文件名会连同其子目录一起跳过。内置始终排除 `.git`、`.rag`、`node_modules`、`__pycache__`、`.venv`、`area 1`、`rag_eval`、`.pylibs` 等开发/缓存目录，不依赖配置；未设置 `exclude` 时默认还跳过 `tests/fixtures`。显式设置的 `exclude` 是完整用户规则集（不会偷偷追加默认项），改完并保存后监听器会按新规则重启，下一次增量更新/重建即生效。
- `runTimeoutMs`：手动更新命令的超时上限（设置页的更新按钮即时生效；模型工具的固定超时在插件重载后更新）。
- `watch`：后台监听开关、轮询间隔（秒）、文件变化静止多久后才重建（秒）。

旧版 `areaDir` 配置会在首次启动时尝试从旧登记表迁移目录；迁移完成后不再需要 `areaDir`。

## 架构与工作方式

```text
index.js            DSH host 插件：3 个工具、常驻 worker、监听器、/local-index/api/* 路由
client.js           浏览器设置页（settings.section）
py/bridge.py        Python 桥与常驻 worker（stdin/stdout JSON 行协议）、watch、update
py/local_rag.py     分块、向量/BM25 混合检索、增量索引、原子写入与 .writing 锁
py/index_center.py  旧登记表兼容读取
py/.pylibs/         发布包随附的 pypdf（仅发布包）
py/requirements.txt Python 依赖
cordis.patch.yml    bundle 插入行，config 为空
locale/             中英文标题与描述
icon.svg            插件图标
tests/              单元测试、3 个示例文档与回归评测脚本（含真实语料评测结果）
```

### 常驻 worker

插件启动一个 `bridge.py serve` 子进程，用 stdin/stdout 的 JSON 行协议接收 `search` / `status` / `update` 请求。索引常驻内存，避免每次工具调用都冷启动 Python 和重复加载向量。索引文件变化后会按 `(mtime, size)` 失效重载。请求超时从入队时开始计时，超时会终止并重建 worker；`ctx.effect` 在插件卸载时关闭子进程。

### 后台监听

`watch.enabled: true` 时，插件再启动一个 `bridge.py watch` 子进程：

- 每 `intervalSec`（默认 30 秒）比较已登记目录的文件快照与 `.rag/manifest.json`（或 `index.json`）；manifest 同时记录无法解析/为空而跳过的文件指纹，避免它们被反复当作新增而触发重建循环；
- 检测到新增/修改/删除，且差异状态持续安静 `silenceSec`（默认 30 秒）后，执行一次增量索引；
- 新登记、尚未建立索引的目录也会自动补建；
- 目标目录 `.rag/.writing` 中 pid 仍存活时跳过，避免与手动/夜间更新并发写；
- Ollama 不可用时指数退避（5 秒→60 秒）并保留待办，恢复后自动继续；
- 事件只保存在内存中，设置导致监听器重启时事件历史会清空。

### 锁与写入安全

索引写入使用操作系统文件锁（进程退出自动释放）；向量、词元与 manifest 写入 generation 文件后，以 `index.json` 的原子替换作为唯一提交点，读取方按 generation 校验并重试。死 pid 的 `.writing` 标记与残留临时文件在取锁时清理；同一目录已有存活进程持锁时返回失败而不是互相覆盖。不同进程（插件监听、手动更新、夜间任务）共用这把锁。

### 检索与排序

混合检索先分别计算查询向量与各片段的余弦相似度、BM25 分数，做全局 min-max 归一化后按 `alpha` 加权；跨索引 RRF 只作同分微加成，重复片段按（绝对路径，偏移）去重。向量嵌入失败时返回结构化 `EMBED_UNAVAILABLE`，不会抛异常崩溃。

### 置信提示（启发式，不是概率）

`local_index_search` 返回的 `score` 是**候选集内的相对排序分，不能当作置信度**：纯向量检索或候选只有一条时 Top1 可为 1.0；混合检索会先分别归一化向量分与 BM25 分再加权，Top1 也可能小于 1.0。结果另带原始余弦 `similarity`，以及 `confidence`（`high`/`low`）、`confidence_basis.best_similarity`、`confidence_basis.lexical_coverage`；低置信时会带 `warning`，提示读取原文或换关键词核实。判定基于同一条结果的原始余弦和问题实词覆盖率（当前阈值：余弦 ≥ 0.78；或余弦 ≥ 0.65 且实词覆盖率 ≥ 0.55），只用于让模型警惕证据不足；它是启发式，不保证答案正确，也不会把没有可靠匹配的问题伪装成确定答案。无关问题的低置信提示可避免误信，但高置信仍应核对原文。

## 内部 HTTP 路由

设置页通过宿主 `webServer` 注册的 `/local-index/api/*` 访问插件。路由层还会拒绝非本机 Host、跨站 Fetch Metadata 和非同源 Origin；无 Origin 的直接本机客户端请求允许：

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/local-index/api/status` | 配置、索引状态、监听状态与 Python 探测结果 |
| GET/POST | `/local-index/api/config` | 读取 / 保存设置（写操作校验同源，响应 `no-store`） |
| POST | `/local-index/api/update` | body `{dir?, rebuild?}`，触发一次增量更新 |

## 定时补充索引（可选）

DSH 关闭时，可让系统计划任务在固定时间调用同一桥接器做增量补齐：

```powershell
python "<插件目录>\py\bridge.py" --settings "<用户目录>\.dsh\local-index\settings.json" update
```

本机已计划每天 03:30 执行夜间增量任务，与插件常驻监听共用文件锁，不会并发覆盖。若该计划任务找不到，可在 Windows 任务计划程序中以相同命令重新创建。

## 测试

在插件包目录内运行：

```powershell
# 35 项核心测试（假向量，不需要 Ollama）
python -m unittest discover -s tests -p "test_*.py" -v

# 3 个示例文档 / 5 条示例问题的端到端冒烟（假向量，不是检索质量证据）
python tests/eval.py

# 真实 Ollama 回归（需自备语料与 [{query, expect}] 问题集；结果写到 tests/eval_real_result.json）
python tests/eval.py --corpus "C:/path/to/corpus" --questions "C:/path/to/questions.json" --real --min-hit1 0.75

# JS 语法检查与 5 项 JS/UI 冒烟（不需要 DSH/Ollama，不启动 Python worker）
node --check index.js
node --check client.js
node tests/js_smoke.mjs
```

本机验证记录（2026-12-30，Windows 11 / Python 3.12 / 本机 Ollama）：
- **单元测试**：35 项通过（含静默期大于轮询间隔、嵌入中途失败保留旧索引、损坏文件不触发监听重建循环、只有损坏文件的新目录、已有索引删除最后一个可解析文件后只剩损坏文件等边角回归、BM25 倒排缓存一致性，以及低置信判定/原始余弦/跨结果不拼接证据回归）。
- **JS/UI 冒烟**：5 项通过，覆盖设置归一化、HTTP 本机与同源守卫、低置信渲染标签、宿主 3 工具/3 路由注册、设置页 `settings.section` 与中英文字典/生命周期注册；不替代真实浏览器视觉巡检。
- **假向量冒烟**：3 个示例文档 / 3 个片段 / 5 条示例问题，Hit@1/3/5 = 100%，MRR = 1.0000，平均 0.3 ms。该组使用确定性假向量，只能检查流程，不代表真实检索质量。
- **真实语料回归**：旧 `rag_eval` 语料 18 份真实文档、13 个问题，真 `ollama:nomic-embed-text`，当前固定分块 800 字产生 139 个片段：**Hit@1 = 76.9%（10/13）、Hit@3 = 100%、Hit@5 = 100%、MRR = 0.8846、平均约 41 ms/问（含查询嵌入）**。结果文件为 `tests/eval_real_result.json`。历史 97 片段（旧版索引，旧版 chunker 与当前不同，不能与当前 139 片段直接等价比较）的参考基线为 Hit@1 92.3%、Hit@3/5 = 100%、MRR = 0.962；同一历史评测中纯向量 Hit@1 为 23.1%，说明混合检索的价值。  
  重跑命令：`python tests/eval.py --corpus "<rag_eval/corpus>" --questions "<rag_eval/questions.json>" --real --results tests/eval_real_result.json --min-hit1 0.75`（默认阈值 0.8 在真实语料 76.9% 时以非零退出，属阈值判定，不代表脚本运行失败）。
- **常驻 worker 真实查询延迟**（4 个已登记索引合计 9,861 个片段：Desktop 4,667 + Documents 5,004 + dsh 文件读取索引 52 + 角色提示词 138；连续 7 次查询，查询包含 Ollama 查询嵌入，首次含 worker/索引冷启动与 BM25 倒排缓存构建）：首次 **1,530.1 ms**，后续 **54.1–73.9 ms**，平均 **62.1 ms**，7 次平均 271.8 ms。不同机器、索引体积与是否冷启动会影响结果；BM25 倒排缓存在 worker 进程内复用，空闲回收后重查会再次承担冷启动成本。
- **监听器空闲 CPU**：同样 4 个索引、9,861 片段，默认每 30 秒轮询（`scan_files` 先按扩展名筛选再计算路径/排除规则），90 秒窗口测 CPU 0.6719 s / 90.04 s ≈ **0.75% 单核**（PID 76896，30 秒轮询）。此前 2.08%（15 秒轮询）与更早 0.78% 的数字均已过时。
- 测试夹具与 `rag_eval` 语料不属于用户资料库；开发时默认隔离在 `tests/fixtures` 与 `area 1` 中，不参与 Desktop/Documents 的正式索引。

## 卸载与回滚

在 DSH 中：

```json
{ "action": "set_plugin", "target": "include:local-index", "enabled": false }
```

再按需移除 bundle：

```json
{ "action": "remove_bundle", "target": "dsh-local-index" }
```

禁用插件会同时停止工具、常驻 worker 和后台监听器，并撤掉设置页。卸载**不会删除**各资料目录下的 `.rag/` 缓存，也不会删除资料原文；如需彻底清理，可自行删除 `~/.dsh/local-index/` 以及各登记目录下的 `.rag/`。

设置统一保存到 `~/.dsh/local-index/settings.json`；旧版本留在 profile `cordis.patch.yml` 里的 `areaDir` 仅用于首次迁移，迁移完成后旧的 `- id: local-index` 配置行可手动清理。

## 已知限制

- 目前仅在 Windows + DSH 0.4.0-rc.2 实测；其他系统需要自行验证路径与进程管理。
- 检索查询需要 Ollama 嵌入模型；停掉 Ollama 或缺少 `nomic-embed-text` 时返回 `EMBED_UNAVAILABLE`，不会返回陈旧/伪造结果。
- 摘要中的中文检索使用字符 bigram + BM25，不需要专门的中文分词库；语义质量取决于嵌入模型。
- 首次安装或插件列表缓存异常时可能需要重启 DSH 一次；修改 `index.js` / `client.js` 后也要按 DSH 插件管理流程重载。
- 已登记目录过多或资料过大时，首次建库/重建可能耗时较长；日常更新按文件指纹增量处理。

## 许可

插件本体采用 MIT License（见 `LICENSE`）。随包第三方组件许可见 `THIRD-PARTY-NOTICES.md`。
