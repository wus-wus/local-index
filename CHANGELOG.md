# Changelog

## 0.3.0 — 2026-12-30

可发布版：自包含、去掉本机绝对路径、常驻 worker、热更新设置、路径安全与跨索引排序修复。

### 新增
- 自包含运行时代码：`py/local_rag.py`、`py/index_center.py`、`py/bridge.py` 全部收进插件包；PDF 解析用的 `pypdf` 随包附带在 `py/.pylibs/`。
- 设置文件 `~/.dsh/local-index/settings.json`（可用 `DSH_LOCAL_INDEX_SETTINGS` 覆盖）：登记目录列表、Python 解释器、α、片段字数、监听开关/间隔/静默秒数。
- 设置页「本地索引」：增删登记目录、查看各索引状态与 Ollama 状态（缺模型给出 `ollama pull` 命令）、查看监听状态与最近事件、一键立即增量更新、保存后热生效。
- 常驻 Python worker（`bridge.py serve`，stdin/stdout JSON 行协议），索引常驻内存；重复查询不再每次冷启动。
- Python 解释器自动探测：`DSH_PYTHON` → `~/.dsh/dsh-runtimes/*/dependencies/python` → PATH 上的 `python`/`py`；需 Python 3.9+ 且带 numpy。
- `bridge.py watch`：每轮只读轻量 `manifest.json` 做差异比较；Ollama 不可用时指数退避（5s→60s）；新增目录首次也会自动补建索引。
- 发布元数据：`engines.dsh`、`locale/en.json`、`locale/zh.json`、`icon.svg`、`LICENSE`（MIT）、`THIRD-PARTY-NOTICES.md`、`.gitignore`。
- 测试：`tests/test_core.py`（单元 + 3 个示例文件的冒烟）、`tests/eval.py`（外部语料回归评测）。
- 检索置信提示：`local_index_search` 结果带 `confidence`（high/low）、`confidence_basis`（最佳原始余弦/实词覆盖率）与低置信 warning，渲染中明确区分归一化相对排序分和原始余弦；判定是启发式，不保证答案正确。文档与工具提示明确：纯向量或单候选时 Top1 排序分可为 1.0，混合模式下也可能小于 1.0，任何排序分都不等于置信度。
- `tests/js_smoke.mjs`：5 项 JS/UI 冒烟（设置归一化、HTTP 本机/同源守卫、低置信渲染、宿主工具/路由注册、设置页注册），不需要 DSH 或 Ollama。

### 变更
- `cordis.patch.yml` 不再写死任何本机路径，配置项为空 `{}`；旧版 `areaDir` 配置在首次启动时自动迁移到 `settings.json`。
- 工具 `local_index_search` / `local_index_update` 的 `dir` 参数必须与设置页里登记的目录一致（realpath 归一化、大小写不敏感、拒绝 `..` 逃逸）。
- 跨索引融合：各索引的余弦相似度与 BM25 分先全局 min-max 归一化，再按 α 混合；RRF 只做同分微加成；重复片段按（绝对路径，偏移）去重。
- 索引写入改为临时文件 + 原子 `os.replace`；启动时清理死 pid 的 `.writing` 锁与残留 `.tmp` 文件；同一目录内并发写入由 `.writing` 锁阻止并返回失败而非互相覆盖。
- 设置热更新：检索参数（α、片段字数、超时）保存即生效；只有目录、监听开关/间隔、Python 解释器变化才重启监听器，插件本身不重载。
- 默认监听轮询间隔从 5s 调到 30s；扫描先按扩展名筛掉无关文件再计算路径与排除规则，降低聊天附件目录的无效扫描开销。
- 性能：BM25 统计与倒排 postings 按索引进程内缓存并用 numpy 向量化打分，重复查询 54–74 ms（4 个索引 9,861 片段，含查询嵌入）；90 秒空闲窗口 watcher CPU 0.75% 单核。
- 错误码明确：Ollama 未启动 / 缺少 `nomic-embed-text` 时返回 `EMBED_UNAVAILABLE` 并提示恢复方法，不再崩溃；恢复后下一次调用自动可用。

### 修复
- 跨索引检索第一名全部并列的问题（旧 RRF 每个索引第一名同分）。
- 桌面等目录的残留 `.writing` 死锁问题。
- 索引 JSON 截断/半写风险。
- 审查整改：watcher 静默计时不再每轮重置；embedding 中途失败保留旧索引并返回失败；写锁改为操作系统文件锁与 generation 原子提交；HTTP 路由校验本机 Host/来源；worker 超时终止重建、排队也计时；watcher 异常退出自动退避重启；Python 探测实际导入四个依赖；设置页显示服务端真实错误；目录显示名自动去重。
- 验收整改：默认及可配置排除规则恢复 `area 1`、`rag_eval`、`.pylibs`、`tests/fixtures`，防止开发产物污染资料索引；监听器 manifest 记录无法解析/为空文件的指纹，修复这些文件造成的无限重建循环；进一步为「目录里全部是损坏/空文件」保留 `no_index` 的 manifest-only 指纹（包括已有索引删掉最后一个可解析文件后的空索引分支），避免边角场景继续循环重建；README 改为真实评测/延迟/CPU 数字；真实 13 题回归结果固定在 tests/eval_real_result.json。最终测试总数为 35 项 Python 单测 + 5 项 JS/UI 冒烟（旧记录的 29 项为加入低置信与 JS 测试前状态）。

## 0.2.0 — 2026-11-05

- M1：三个工具（`local_index_search`、`local_index_update`、`local_index_status`）+ 子进程桥接。
- M2：后台监听（`bridge.py watch`）+ 设置页（`settings.section`）。

## 0.1.0 — 2026-10-31

- 初始版本：工具 + 设置页雏形，依赖 `area 1` 的本机脚本与本机绝对路径。
