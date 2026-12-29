#!/usr/bin/env python3
"""local_rag.py — 本地文档索引与检索（Ollama + nomic-embed-text）。

本文件由 dsh-local-index 插件内置维护（源自用户本地索引系统），插件运行时不再
依赖任何外部脚本目录。索引保存在 <目录>/.rag/ 下（index.json + vectors.npy +
tokens.pkl + manifest.json），不联网、不发原文给云端。

命令行用法：
    python local_rag.py index <目录> [--rebuild] [--ext .docx,.pdf,.md]
                                    [--chunk-mode heading|fixed]
    python local_rag.py search "查询内容" <目录> [-k 5]
                                    [--no-hybrid] [--alpha 0.6] [--rewrite] [--rrf]
    python local_rag.py status <目录>

环境变量：LOCAL_RAG_INDEX_DIR 改索引目录名；LOCAL_RAG_CHUNK_MODE 改默认分块方式；
LOCAL_RAG_CHUNK_CHARS 改分块字数；LOCAL_RAG_MAX_MB 改单文件大小上限；
LOCAL_RAG_MODEL 改嵌入模型名（默认 nomic-embed-text）；OLLAMA_HOST 改 Ollama 地址。
"""
import argparse
import fnmatch
from array import array
from collections import Counter
import json
import os
import pickle
import re
import sys
import time
import urllib.error
import urllib.request

import numpy as np

# 本地依赖目录（pypdf 等装在 .pylibs 下，不动宿主运行时）
_HERE = os.path.dirname(os.path.abspath(__file__))
_LOCAL_LIBS = os.path.join(_HERE, ".pylibs")
if os.path.isdir(_LOCAL_LIBS) and _LOCAL_LIBS not in sys.path:
    sys.path.insert(0, _LOCAL_LIBS)

OLLAMA = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
MODEL = os.environ.get("LOCAL_RAG_MODEL", "nomic-embed-text")
REWRITE_MODEL = os.environ.get("LOCAL_RAG_REWRITE_MODEL", "qwen3:1.7b")
INDEX_DIR = os.environ.get("LOCAL_RAG_INDEX_DIR", ".rag")
CHUNK_MODE = os.environ.get("LOCAL_RAG_CHUNK_MODE", "fixed")
CHUNK_CHARS = int(os.environ.get("LOCAL_RAG_CHUNK_CHARS", "800"))
OVERLAP = 0
# 单文件大小上限：docx/pptx 里图片多时体积大但正文可能只有十几万字，放宽到 32MB。
# 可用环境变量 LOCAL_RAG_MAX_MB 调整（设 0 表示不限制）。
_MAX_MB = float(os.environ.get("LOCAL_RAG_MAX_MB", "32"))
MAX_FILE_BYTES = int(_MAX_MB * 1024 * 1024) if _MAX_MB > 0 else 1 << 62
BATCH = 16
HYBRID_ALPHA = 0.6  # 向量权重，其余给 BM25
RRF_K = 60

TEXT_EXTS = {".txt", ".md", ".markdown", ".py", ".js", ".ts", ".json", ".csv",
             ".log", ".yaml", ".yml", ".ini", ".tex", ".html", ".htm", ".xml"}
SKIP_DIRS = {".git", "node_modules", ".rag", "__pycache__", ".venv", "venv",
             "dist", "build", ".next", "AppData",
             "Tencent Files", "Tencent", "Klei", "leidian9", "KOOK",
             "WPSDrive", "KingsoftData", "Bcut Drafts",
             # 开发产物/旧评测/内置依赖：即使这些目录位于已登记目录内也不进索引
             "area 1", "rag_eval", ".pylibs"}
# 默认排除的相对路径/通配规则（目录名也可写入设置页的 exclude 列表）。
DEFAULT_EXCLUDE = ["tests/fixtures"]
# 额外的跳过目录（按目录名），逗号分隔，由环境变量或调用方按需配置：
_extra_skip = os.environ.get("LOCAL_RAG_SKIP_DIRS", "")
if _extra_skip.strip():
    SKIP_DIRS |= {s.strip() for s in _extra_skip.split(",") if s.strip()}

_HEADING_RE = re.compile(
    r"^(第[一二三四五六七八九十百]+[章节部分讲]\S*|"
    r"[一二三四五六七八九十]+[、.．]\s*\S*|"
    r"\d+(\.\d+)*[、.．)]?\s*\S{0,30}$|"
    r"[（(][一二三四五六七八九十\d]+[）)]\s*\S{0,30}$|"
    r"[【\[].{0,30}[】\]])$"
)


class EmbedUnavailable(RuntimeError):
    """Ollama 或嵌入模型不可用。"""


def log(msg):
    print(msg, flush=True)


def pull_command():
    return "ollama pull %s" % MODEL


# ---------------------------------------------------------------- 读取与分块

def read_text(path):
    ext = os.path.splitext(path)[1].lower()
    if ext == ".docx":
        try:
            import docx
        except ImportError:
            return None
        try:
            d = docx.Document(path)
        except Exception:
            return None
        parts = [p.text for p in d.paragraphs]
        for table in d.tables:
            for row in table.rows:
                parts.append(" | ".join(c.text.strip() for c in row.cells))
        return "\n".join(parts)
    if ext == ".pptx":
        try:
            from pptx import Presentation
        except ImportError:
            return None
        try:
            prs = Presentation(path)
        except Exception:
            return None
        parts = []
        for slide in prs.slides:
            for shape in slide.shapes:
                if shape.has_text_frame:
                    txt = shape.text_frame.text.strip()
                    if txt:
                        parts.append(txt)
                if getattr(shape, "has_table", False):
                    for row in shape.table.rows:
                        parts.append(" | ".join(c.text.strip() for c in row.cells))
        return "\n".join(parts)
    if ext == ".pdf":
        reader = None
        for mod in ("pypdf", "PyPDF2"):
            try:
                module = __import__(mod, fromlist=["PdfReader"])
                reader = module.PdfReader(path)
                break
            except ImportError:
                continue
            except Exception:
                return None
        if reader is None:
            return None
        try:
            text = "\n".join((p.extract_text() or "") for p in reader.pages)
        except Exception:
            return None
        # 不少 PDF 会把中文逐字拆开（"入 团 申 请 书"），去掉汉字之间的空白
        return re.sub(r"(?<=[\u4e00-\u9fff])[ \t]+(?=[\u4e00-\u9fff])", "", text)
    if ext in TEXT_EXTS:
        for enc in ("utf-8-sig", "utf-8", "gbk"):
            try:
                with open(path, "r", encoding=enc) as f:
                    text = f.read()
                text = text.lstrip("\ufeff")
                if ext in (".html", ".htm", ".xml"):
                    text = re.sub(r"<[^>]+>", " ", text)
                return text
            except UnicodeDecodeError:
                continue
            except OSError:
                return None
    return None


def _paragraphs(text):
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    if "\n\n" in text:
        return [p.strip() for p in text.split("\n\n") if p.strip()]
    return [p.strip() for p in text.split("\n") if p.strip()]


def _is_heading(line):
    s = line.strip()
    if not s or len(s) > 40:
        return False
    if s.endswith(("。", "；", ";", "，", ",", "：", ":")) and len(s) > 20:
        return False
    return bool(_HEADING_RE.match(s))


def _flush(buf, heading, chunks):
    body = "\n".join(buf).strip()
    if len(body) >= 20:
        prefix = f"【{heading}】\n" if heading else ""
        chunks.append((prefix + body))


def chunk_text(text, mode=None):
    """heading：按标题/段落切，并把最近的标题作为上下文前缀；fixed：定长滑窗。"""
    mode = (mode or CHUNK_MODE).lower()
    if not text or not text.strip():
        return []
    if mode == "fixed":
        return _chunk_fixed(text)
    chunks, buf, headings = [], [], []
    for line in _paragraphs(text):
        if _is_heading(line):
            if buf:
                _flush(buf, " / ".join(headings[-2:]), chunks)
                buf = []
            headings.append(line.strip())
            continue
        if len(line) > CHUNK_CHARS * 2:  # 超长段落（表格、代码）硬切
            if buf:
                _flush(buf, " / ".join(headings[-2:]), chunks)
                buf = []
            step = CHUNK_CHARS
            for i in range(0, len(line), step):
                _flush([line[i:i + step]], " / ".join(headings[-2:]), chunks)
            continue
        if sum(len(b) + 1 for b in buf) + len(line) <= CHUNK_CHARS:
            buf.append(line)
        else:
            _flush(buf, " / ".join(headings[-2:]), chunks)
            buf = [line]
    if buf:
        _flush(buf, " / ".join(headings[-2:]), chunks)
    return chunks


def _chunk_fixed(text):
    """定长分块：按行累加到 CHUNK_CHARS，超长行按窗口硬切，块间保留 OVERLAP 重叠。"""
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    chunks, buf = [], ""

    def flush():
        nonlocal buf
        body = buf.strip()
        if body:
            chunks.append(body)
        buf = ""

    for para in (p.strip() for p in text.split("\n") if p.strip()):
        if len(para) > CHUNK_CHARS:
            flush()
            step = max(1, CHUNK_CHARS - OVERLAP)
            for i in range(0, len(para), step):
                piece = para[i:i + CHUNK_CHARS].strip()
                if piece:
                    chunks.append(piece)
            continue
        if len(buf) + len(para) + 1 <= CHUNK_CHARS:
            buf = (buf + "\n" + para) if buf else para
        else:
            flush()
            buf = para
    flush()
    return [c for c in chunks if len(c.strip()) >= 20]


# ---------------------------------------------------------------- 向量与 BM25

def embed(texts):
    payload = {"model": MODEL, "input": texts}
    req = urllib.request.Request(
        OLLAMA + "/api/embed",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            data = json.loads(r.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise EmbedUnavailable("缺少嵌入模型 %s，请先运行：%s" % (MODEL, pull_command()))
        raise EmbedUnavailable("嵌入请求失败（HTTP %s）" % e.code)
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as e:
        raise EmbedUnavailable("无法连接 Ollama（%s）：%s" % (OLLAMA, e))
    return data["embeddings"]


def embed_many(texts):
    """逐条向量化：nomic 的上下文很小，批量输入会 400。

    单条仍超限时逐级截断重试；嵌入服务不可用或请求失败时抛 EmbedUnavailable，
    绝不能把失败条目静默丢弃后覆盖旧索引。
    """
    out = []
    for i, text in enumerate(texts, 1):
        last_error = None
        for cut in (len(text), 1200, 600):
            try:
                out.append(embed([text[:cut]])[0])
                break
            except urllib.error.HTTPError as e:
                if e.code == 400 and cut > 600:
                    continue
                last_error = EmbedUnavailable("嵌入请求失败（HTTP %s）" % e.code)
                break
            except (urllib.error.URLError, TimeoutError) as e:
                last_error = EmbedUnavailable("无法连接 Ollama（%s）：%s" % (OLLAMA, e))
                break
            except EmbedUnavailable as e:
                last_error = e
                break
        else:
            last_error = EmbedUnavailable("嵌入请求失败：文本截断后仍无法生成向量")
        if last_error is not None:
            raise last_error
        if i % 20 == 0 or i == len(texts):
            print(f"\r  已向量化 {i}/{len(texts)}", end="", flush=True)
    if texts:
        print()
    return out


def probe_ollama(timeout=2.0):
    """探测 Ollama 与嵌入模型：{available, models, model, model_present, pull_command, error?}"""
    url = OLLAMA + "/api/tags"
    result = {"available": False, "models": 0, "model": MODEL, "model_present": False,
              "pull_command": pull_command()}
    try:
        with urllib.request.urlopen(url, timeout=max(0.5, float(timeout))) as r:
            data = json.loads(r.read().decode("utf-8"))
    except Exception as exc:
        result["error"] = "%s: %s" % (type(exc).__name__, exc)
        return result
    names = [(m.get("name") or m.get("model") or "") for m in data.get("models") or []]
    result["available"] = True
    result["models"] = len(names)
    result["model_present"] = any(n == MODEL or n.startswith(MODEL + ":") for n in names)
    return result


_CJK = re.compile(r"[\u4e00-\u9fff]+")


def tokenize(text):
    """中文按二元组切，英文按词；用来算 BM25。"""
    toks = re.findall(r"[a-z0-9_]+", text.lower())
    for run in _CJK.findall(text):
        if len(run) == 1:
            toks.append(run)
        else:
            toks.extend(run[i:i + 2] for i in range(len(run) - 1))
    return toks


def _build_bm25_stats(doc_tokens):
    """预计算 BM25 的文档长度、df 与倒排 (doc, tf)。

    倒排只在 worker 常驻进程里建一次；每次查询只需访问命中的倒排条目，
    避免对全部片段重复扫描词表。构建时先按词累积 posting，再压成连续的
    紧凑数组，保证每个词的 [start, count] 区间连续且互不重叠。
    """
    n = len(doc_tokens)
    lengths = np.fromiter((len(t) for t in doc_tokens), dtype=np.float32, count=n)
    postings = {}
    df = {}
    for i, toks in enumerate(doc_tokens):
        for t, tf in Counter(toks).items():
            df[t] = df.get(t, 0) + 1
            entry = postings.get(t)
            if entry is None:
                postings[t] = ([i], [min(int(tf), 65535)])
            else:
                entry[0].append(i)
                entry[1].append(min(int(tf), 65535))
    docs = array("I")
    tfs = array("H")
    spans = {}
    for t, (ds, ts) in postings.items():
        spans[t] = [len(docs), len(ds)]
        docs.extend(ds)
        tfs.extend(ts)
    avgdl = float(lengths.mean()) if n else 0.0
    return {"n": n, "df": df, "spans": spans, "docs": docs, "tfs": tfs,
            "lengths": lengths, "avgdl": avgdl}


def _get_bm25_stats(meta):
    stats = meta.get("_bm25_stats")
    if stats is None:
        stats = _build_bm25_stats(get_doc_tokens(meta))
        meta["_bm25_stats"] = stats
    return stats


def bm25_scores(query, doc_tokens, k1=1.5, b=0.75, stats=None):
    if stats is None:
        stats = _build_bm25_stats(doc_tokens)
    n = stats["n"]
    scores = np.zeros(n, dtype=np.float32)
    q = tokenize(query)
    if not q or n == 0:
        return scores
    avgdl = max(stats["avgdl"], 1e-9)
    docs, tfs, lengths = stats["docs"], stats["tfs"], stats["lengths"]
    for t in set(q):
        sp = stats["spans"].get(t)
        if not sp:
            continue
        start, count = sp
        d = stats["df"][t]
        w = float(np.log(1 + (n - d + 0.5) / (d + 0.5)))
        idx = np.asarray(docs[start:start + count], dtype=np.intp)
        tf = np.asarray(tfs[start:start + count], dtype=np.float32)
        dl = lengths[idx]
        scores[idx] += w * tf * (k1 + 1) / (
            tf + k1 * (1 - b + b * dl / avgdl))
    return scores


def _minmax(a):
    lo, hi = float(np.min(a)), float(np.max(a))
    if hi - lo < 1e-12:
        # 只有一个候选（或全部同分）时，给满分而不是 0，否则排序失去意义
        return np.ones_like(a, dtype=np.float32)
    return (a - lo) / (hi - lo)


# ---------------------------------------------------------------- 索引读写

def index_paths(root):
    meta_dir = os.path.join(root, INDEX_DIR)
    return (os.path.join(meta_dir, "index.json"),
            os.path.join(meta_dir, "vectors.npy"),
            os.path.join(meta_dir, "tokens.pkl"))


def manifest_path(root):
    return os.path.join(root, INDEX_DIR, "manifest.json")


# 进程内索引缓存：worker 常驻后避免每次查询重复读取几十 MB 的 index.json / vectors.npy。
_INDEX_CACHE = {}


def load_index(root):
    meta_file, default_vec_file, default_tok_file = index_paths(root)
    if not os.path.exists(meta_file):
        return None
    with open(meta_file, "r", encoding="utf-8") as f:
        meta = json.load(f)
    meta_dir = os.path.dirname(meta_file)
    vec_name = meta.get("_vectors")
    tok_name = meta.get("_tokens")
    vec_file = os.path.join(meta_dir, os.path.basename(vec_name)) if vec_name else default_vec_file
    tok_file = os.path.join(meta_dir, os.path.basename(tok_name)) if tok_name else default_tok_file
    if not os.path.exists(vec_file):
        return None
    meta["vectors"] = np.load(vec_file)
    meta["_tokens_path"] = tok_file if os.path.exists(tok_file) else ""
    return meta


def get_index(root):
    """带 mtime 校验的索引缓存；index.json 原子替换后旧缓存自动失效。

    新索引把向量/词元写在带 generation 的文件里，index.json 是唯一提交点；
    因此只需校验 index.json 的 mtime/size。失败时短重试，避开极短的切换窗口。
    """
    meta_file, _, _ = index_paths(root)
    if not os.path.exists(meta_file):
        return None
    try:
        st = os.stat(meta_file)
    except OSError:
        return None
    sig = (st.st_mtime_ns, st.st_size)
    key = (os.path.abspath(root), INDEX_DIR)
    hit = _INDEX_CACHE.get(key)
    if hit and hit[0] == sig:
        return hit[1]
    meta = None
    for _ in range(3):
        try:
            meta = load_index(root)
            break
        except (OSError, ValueError):
            meta = None
            time.sleep(0.02)
    if meta is not None:
        _INDEX_CACHE[key] = (sig, meta)
    else:
        _INDEX_CACHE.pop(key, None)
    return meta


def invalidate(root=None):
    if root is None:
        _INDEX_CACHE.clear()
        return
    target = os.path.abspath(root)
    for key in list(_INDEX_CACHE):
        if key[0] == target:
            _INDEX_CACHE.pop(key, None)


def get_doc_tokens(meta):
    toks = meta.get("_doc_tokens")
    if toks is not None:
        return toks
    toks = load_doc_tokens(meta)
    meta["_doc_tokens"] = toks
    return toks


def load_doc_tokens(meta):
    """优先读索引时缓存的切词结果，没有再现场切。"""
    path = meta.get("_tokens_path")
    if path and os.path.exists(path):
        try:
            with open(path, "rb") as f:
                toks = pickle.load(f)
            if len(toks) == meta["chunks"]:
                return toks
        except Exception:
            pass
    texts = [t for f in meta["files"] for t in f["texts"]]
    return [tokenize(t) for t in texts]


def normalize_exclusions(entries):
    """规范化排除规则：接受数组、每行一条的字符串或 JSON 数组字符串。

    规则可以是目录名（任意层级同名目录）、相对路径（如 tests/fixtures）或
    带 * ? [] 的通配符模式（如 *.log、build/**/*.json）。空规则列表表示不额外排除。
    """
    if entries is None:
        entries = DEFAULT_EXCLUDE
    if isinstance(entries, str):
        text = entries.strip()
        if text.startswith("["):
            try:
                entries = json.loads(text)
            except Exception:
                entries = text.splitlines()
        elif text:
            entries = text.splitlines()
        else:
            entries = []
    elif not isinstance(entries, (list, tuple, set)):
        entries = [entries]
    out, seen = [], set()
    for raw in entries:
        if raw is None:
            continue
        pat = str(raw).strip().replace("\\", "/")
        while pat.startswith("./"):
            pat = pat[2:]
        pat = pat.strip("/")
        if not pat:
            continue
        key = pat.casefold() if os.name == "nt" else pat
        if key in seen:
            continue
        seen.add(key)
        out.append(pat)
    return out


def _case_text(text):
    return text.casefold() if os.name == "nt" else text


def is_excluded(rel, patterns):
    """判断相对路径是否被排除规则命中（目录名、相对路径或通配符）。"""
    rel = _case_text(str(rel).replace("\\", "/").strip("/"))
    if not rel:
        return False
    for pat in patterns:
        pat = _case_text(str(pat))
        if not pat:
            continue
        if "/" not in pat:
            if any(fnmatch.fnmatchcase(part, pat) for part in rel.split("/")):
                return True
            continue
        if fnmatch.fnmatchcase(rel, pat) or fnmatch.fnmatchcase(rel, "*/" + pat):
            return True
        # 不带通配符的相对目录：命中它本身及它下面的所有项
        if rel == pat or rel.startswith(pat + "/") or ("/" + pat + "/") in ("/" + rel + "/"):
            return True
    return False


def scan_files(root, exts, exclude=None):
    """扫描目录下可索引文件。用 os.scandir：Windows 上 DirEntry 自带类型与大小缓存，
    比 os.walk + 逐个 os.stat 快（后台 watch 每轮都要扫描）。

    exclude 为相对路径/目录名/通配符规则列表；默认跳过 tests/fixtures。
    """
    rules = normalize_exclusions(exclude)
    allowed_exts = set(exts) if exts else (TEXT_EXTS | {".docx", ".pdf", ".pptx"})
    found = []
    pending = [root]
    while pending:
        current = pending.pop()
        try:
            it = os.scandir(current)
        except OSError:
            continue
        with it:
            for entry in it:
                name = entry.name
                if name.startswith("."):
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                except OSError:
                    continue
                # 先按扩展名筛掉图片/视频/缓存等绝大多数普通文件，再计算相对路径与
                # 排除规则；否则聊天/附件目录里上万个无关文件每轮都要走 path+match。
                if not is_dir:
                    ext = os.path.splitext(name)[1].lower()
                    if ext not in allowed_exts:
                        continue
                rel = os.path.relpath(entry.path, root).replace("\\", "/")
                if is_excluded(rel, rules):
                    continue
                if is_dir:
                    if name not in SKIP_DIRS:
                        pending.append(entry.path)
                    continue
                try:
                    if not entry.is_file(follow_symlinks=False):
                        continue
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if st.st_size > MAX_FILE_BYTES or st.st_size < 40:
                    continue
                # 大 JSON 基本都是表情包/资源缓存（如 QQ 的 3.4 MB lottie），索引它们毫无意义
                if ext == ".json" and st.st_size > 300 * 1024:
                    continue
                found.append((entry.path, st.st_mtime, st.st_size))
    return sorted(found)


# ---------------------------------------------------------------- 锁与原子写

def pid_alive(pid):
    if not pid:
        return False
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            handle = k32.OpenProcess(0x1000, False, int(pid))
            if not handle:
                return False
            code = ctypes.c_ulong()
            k32.GetExitCodeProcess(handle, ctypes.byref(code))
            k32.CloseHandle(handle)
            return code.value == 259
        except Exception:
            return False
    try:
        os.kill(int(pid), 0)
        return True
    except OSError:
        return False


def read_pid_file(path):
    try:
        with open(path, encoding="utf-8") as f:
            return int((f.read() or "0").strip() or 0)
    except (OSError, ValueError):
        return 0


_TMP_PREFIXES = ("index.json.tmp", "vectors.npy.tmp", "tokens.pkl.tmp", "manifest.json.tmp")
_HELD_LOCKS = {}


def _try_lock(fh):
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except (OSError, IOError):
        return False


def _unlock(fh):
    try:
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
    except (OSError, IOError):
        pass


def _clean_tmp_files(meta_dir):
    try:
        names = os.listdir(meta_dir)
    except OSError:
        return
    for name in names:
        if name.startswith(_TMP_PREFIXES) or name.endswith(".tmp") and name.split(".tmp")[0] in {
            "index.json", "vectors.npy", "tokens.pkl", "manifest.json"
        }:
            try:
                os.remove(os.path.join(meta_dir, name))
            except OSError:
                pass


def acquire_writing_lock(meta_dir):
    """取得 .writing 锁。返回 (marker_path, holder_pid)；失败时 marker_path 为 None。

    使用操作系统文件锁（进程退出自动释放）消除“检查-删除-创建”竞态；
    .writing 仅保存持有者 pid 供诊断。残留的死 pid 标记会被清理；
    持有者仍活着时返回 (None, holder_pid)。
    """
    os.makedirs(meta_dir, exist_ok=True)
    marker = os.path.join(meta_dir, ".writing")
    lock_path = marker + ".lock"
    try:
        fh = open(lock_path, "a+b")
        fh.seek(0, os.SEEK_END)
        if fh.tell() == 0:
            fh.write(b"0")
            fh.flush()
    except OSError:
        return None, 0
    if not _try_lock(fh):
        holder = read_pid_file(marker)
        fh.close()
        return None, holder
    try:
        old_pid = read_pid_file(marker)
        if old_pid and old_pid != os.getpid() and pid_alive(old_pid):
            _unlock(fh)
            fh.close()
            return None, old_pid
        if os.path.exists(marker):
            try:
                os.remove(marker)
            except OSError:
                pass
        with open(marker, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        _HELD_LOCKS[marker] = fh
        _clean_tmp_files(meta_dir)
        return marker, None
    except OSError:
        _unlock(fh)
        fh.close()
        return None, 0


def release_writing_lock(marker):
    fh = _HELD_LOCKS.pop(marker, None)
    try:
        if marker and os.path.exists(marker) and read_pid_file(marker) == os.getpid():
            os.remove(marker)
    except OSError:
        pass
    if fh is not None:
        _unlock(fh)
        try:
            fh.close()
        except OSError:
            pass


def _cleanup_generations(meta_dir, keep):
    keep = {k for k in keep if k}
    for name in os.listdir(meta_dir):
        if (name.startswith("vectors.") and name.endswith(".npy")) or \
                (name.startswith("tokens.") and name.endswith(".pkl")):
            if name not in keep:
                try:
                    os.remove(os.path.join(meta_dir, name))
                except OSError:
                    pass


def _atomic_write_bytes(path, writer):
    tmp = path + ".tmp.%d" % os.getpid()
    try:
        with open(tmp, "wb") as f:
            writer(f)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


def _atomic_write_json(path, data):
    payload = json.dumps(data, ensure_ascii=False).encode("utf-8")
    _atomic_write_bytes(path, lambda f: f.write(payload))


def _atomic_save_npy(path, array):
    _atomic_write_bytes(path, lambda f: np.save(f, array))


def _atomic_pickle(path, obj):
    _atomic_write_bytes(path, lambda f: pickle.dump(obj, f))


def cmd_index(args):
    root = os.path.abspath(args.dir)
    if not os.path.isdir(root):
        log(f"目录不存在: {root}")
        return 1
    meta_dir = os.path.join(root, INDEX_DIR)
    marker, holder = acquire_writing_lock(meta_dir)
    if marker is None:
        if holder:
            log(f"另一个进程（pid {holder}）正在建这个索引，本次跳过: {root}")
        else:
            log(f"无法写入索引目录: {meta_dir}")
        return 2
    try:
        return _do_index(args, root, meta_dir)
    finally:
        release_writing_lock(marker)
        invalidate(root)


def _do_index(args, root, meta_dir):
    exts = {e.strip().lower() if e.strip().startswith(".") else "." + e.strip().lower()
            for e in args.ext.split(",") if e.strip()} if getattr(args, "ext", None) else None
    mode = (getattr(args, "chunk_mode", None) or CHUNK_MODE).lower()

    old = None if getattr(args, "rebuild", False) else load_index(root)
    old_files = {f["path"]: f for f in old["files"]} if old else {}
    old_matrix = old["vectors"] if old else None

    exclude = normalize_exclusions(getattr(args, "exclude", None))
    scanned = scan_files(root, exts, exclude)
    kept, reindex = {}, []
    t0 = time.time()
    for full, mtime, size in scanned:
        rel = os.path.relpath(full, root).replace("\\", "/")
        prev = old_files.get(rel)
        if prev and abs(prev["mtime"] - mtime) < 1e-6 and prev["size"] == size:
            start = prev["row_start"]
            kept[rel] = (prev, old_matrix[start:start + len(prev["offsets"])])
        else:
            reindex.append((rel, full, mtime, size))

    log(f"共 {len(kept) + len(reindex)} 个文件：复用 {len(kept)}，需重建 {len(reindex)}")

    entries, skipped, skipped_files = [], [], {}
    for rel, full, mtime, size in reindex:
        try:
            text = read_text(full)
        except Exception as e:  # 损坏的 docx/pdf 不应该搞挂整轮索引
            log(f"\n  读取失败，已跳过: {rel}（{e}）")
            skipped.append(rel)
            skipped_files[rel] = (mtime, size)
            continue
        if text is None:
            skipped.append(rel)
            skipped_files[rel] = (mtime, size)
            continue
        chunks = chunk_text(text, mode)
        if not chunks:
            skipped.append(rel)
            skipped_files[rel] = (mtime, size)
            continue
        # 嵌入失败必须中止整次更新：旧索引保持完好，由上层报告 EMBED_UNAVAILABLE。
        vecs = embed_many(chunks)
        keep = [i for i in range(len(vecs))]
        if not keep:
            skipped.append(rel)
            skipped_files[rel] = (mtime, size)
            continue
        entries.append((rel, {
            "path": rel, "mtime": mtime, "size": size,
            "offsets": [i for i in keep],
            "texts": [chunks[i] for i in keep],
        }, np.asarray([vecs[i] for i in keep], dtype=np.float32)))

    # 被复用的文件也放进 entries（按扫描顺序输出，保证稳定）
    kept_entries = []
    for full, mtime, size in scanned:
        rel = os.path.relpath(full, root).replace("\\", "/")
        if rel in kept:
            prev, vec = kept[rel]
            kept_entries.append((rel, prev, vec))
    entries = sorted(entries + kept_entries, key=lambda item: item[0])

    if skipped:
        log(f"跳过 {len(skipped)} 个文件（无法解析或为空）: " +
            ", ".join(skipped[:5]) + (" ..." if len(skipped) > 5 else ""))

    ordered, vector_parts, row = [], [], 0
    all_tokens = []
    for rel, block, vec in entries:
        ordered.append({**{k: v for k, v in block.items() if k != "kept"}, "row_start": row})
        vector_parts.append(vec)
        all_tokens.extend(tokenize(t) for t in block["texts"])
        row += len(vec)

    meta_file, _, _ = index_paths(root)
    manifest_file = manifest_path(root)
    gen = "%d-%d" % (time.time_ns(), os.getpid())
    vec_name, tok_name = "vectors.%s.npy" % gen, "tokens.%s.pkl" % gen
    vec_file = os.path.join(meta_dir, vec_name)
    tok_file = os.path.join(meta_dir, tok_name)
    prev_meta = None
    try:
        if old:
            prev_meta = {"_vectors": old.get("_vectors"), "_tokens": old.get("_tokens")}
    except Exception:
        prev_meta = None

    if not ordered:
        if old:
            dim = int(old_matrix.shape[1]) if old_matrix is not None and old_matrix.size else 768
            meta = {"version": 2, "root": root, "model": MODEL, "dim": dim, "chunks": 0,
                    "chunk_mode": mode, "files": [], "exclude": exclude,
                    "_vectors": vec_name, "_tokens": tok_name,
                    "built_at": time.strftime("%Y-%m-%d %H:%M:%S")}
            _atomic_save_npy(vec_file, np.zeros((0, dim), dtype=np.float32))
            _atomic_pickle(tok_file, [])
            # index.json 是唯一提交点；manifest 在提交后写，崩溃时最多触发一次多余重建。
            _atomic_write_json(meta_file, meta)
            _atomic_write_json(manifest_file, {
                "chunks": 0, "files": [], "exclude": exclude,
                "built_at": meta["built_at"],
                "skipped": [{"path": rel, "mtime": skipped_files[rel][0],
                             "size": skipped_files[rel][1]}
                            for rel in sorted(skipped_files)],
            })
            _cleanup_generations(meta_dir, {vec_name, tok_name,
                                            (prev_meta or {}).get("_vectors"),
                                            (prev_meta or {}).get("_tokens")})
            log("文件夹已空，索引已清空。")
            return 0
        # 目录里只有无法解析/为空的文件：没有可提交的 index.json，但仍落一份
        # manifest-only 记录（no_index=true），让 watcher 知道这些文件已尝试处理过，
        # 否则 diff 每轮都是 None/added，会无限触发无果的重建。
        if skipped_files:
            built_at = time.strftime("%Y-%m-%d %H:%M:%S")
            os.makedirs(meta_dir, exist_ok=True)
            _atomic_write_json(manifest_file, {
                "chunks": 0, "files": [], "no_index": True, "exclude": exclude,
                "built_at": built_at,
                "skipped": [{"path": rel, "mtime": skipped_files[rel][0],
                             "size": skipped_files[rel][1]}
                            for rel in sorted(skipped_files)],
            })
        log("没有可索引的内容。")
        return 1

    matrix = np.vstack(vector_parts).astype(np.float32)
    meta = {
        "version": 2, "root": root, "model": MODEL, "dim": int(matrix.shape[1]),
        "chunks": int(matrix.shape[0]), "chunk_mode": mode, "files": ordered, "exclude": exclude,
        "_vectors": vec_name, "_tokens": tok_name,
        "built_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    manifest = {
        "chunks": int(matrix.shape[0]),
        "built_at": meta["built_at"],
        "exclude": exclude,
        "files": [{"path": f["path"], "mtime": f["mtime"], "size": f["size"]} for f in ordered],
        # 记录本次扫描到但无法解析/为空而跳过的文件指纹。watcher 比对时把它们视为已处理；
        # 否则这些文件每轮都会出现在 added 里，监听器会在静默期后无休止地重建同一个索引。
        "skipped": [{"path": rel, "mtime": skipped_files[rel][0], "size": skipped_files[rel][1]}
                    for rel in sorted(skipped_files)],
    }
    os.makedirs(meta_dir, exist_ok=True)
    _atomic_save_npy(vec_file, matrix)
    _atomic_pickle(tok_file, all_tokens)
    # 三个新文件（向量、词元、index.json）先全部落盘，再原子替换 index.json；
    # manifest 在提交后写，旧 manifest 最多让 watcher 多做一次安全重建。
    _atomic_write_json(meta_file, meta)
    _atomic_write_json(manifest_file, manifest)
    _cleanup_generations(meta_dir, {vec_name, tok_name,
                                    (prev_meta or {}).get("_vectors"),
                                    (prev_meta or {}).get("_tokens")})
    log(f"完成：{len(ordered)} 个文件 / {matrix.shape[0]} 个片段 / 维度 {matrix.shape[1]}，"
        f"分块 {mode}，耗时 {time.time() - t0:.1f}s")
    log(f"索引位置：{meta_dir}")
    return 0


def cmd_status(args):
    root = os.path.abspath(args.dir)
    meta = load_index(root)
    if not meta:
        log(f"{root} 尚未建立索引。")
        return 1
    log(f"根目录: {meta['root']}\n模型: {meta['model']}  维度: {meta['dim']}  分块: {meta.get('chunk_mode')}")
    log(f"文件: {len(meta['files'])}  片段: {meta['chunks']}  建立于: {meta['built_at']}")
    return 0


# ---------------------------------------------------------------- 检索

def _flat_chunks(meta):
    flat = []
    for f in meta["files"]:
        for off, text in zip(f["offsets"], f["texts"]):
            flat.append((f["path"], off, text))
    return flat


def _vector_scores(meta, query, query_vec=None):
    if query_vec is not None:
        q = np.asarray(query_vec, dtype=np.float32)
    else:
        q = np.asarray(embed([query])[0], dtype=np.float32)
    m = meta["vectors"]
    return m @ q / (np.linalg.norm(m, axis=1) * np.linalg.norm(q) + 1e-8)


def _combined_scores(meta, query, hybrid, alpha, query_vec=None, cache=None):
    """返回 (combined, cosine, bm25_raw)。"""
    vec = _vector_scores(meta, query, query_vec)
    if not hybrid:
        return vec, vec, np.zeros_like(vec)
    stats = _get_bm25_stats(meta)
    bm = bm25_scores(query, None, stats=stats)
    return alpha * _minmax(vec) + (1 - alpha) * _minmax(bm), vec, bm


def query_variants(query, n=3):
    """用本地小模型把口语化问题改写成若干检索式查询。"""
    prompt = (
        "把下面这句检索需求改写成 %d 条更精确、措辞不同的检索查询，每行一条，"
        "不要编号、不要解释、不要引号。原文：%s" % (n, query)
    )
    payload = {"model": REWRITE_MODEL, "prompt": prompt, "stream": False,
               "think": False, "options": {"temperature": 0.5, "num_predict": 220}}
    try:
        req = urllib.request.Request(
            OLLAMA + "/api/generate",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=180) as r:
            data = json.loads(r.read().decode("utf-8"))
        text = re.sub(r"<think>.*?</think>", "", data.get("response", ""), flags=re.S)
    except Exception:
        return []
    lines = [ln.strip(" -•\t\"'") for ln in text.splitlines() if ln.strip()]
    return [ln for ln in lines if 2 <= len(ln) <= 60][:n]


def _rrf(results_sets, k=RRF_K):
    """results_sets: 每项是 [(idx, score)]，按分数降序。用倒数排名融合。"""
    fused = {}
    for ranked in results_sets:
        for rank, (idx, _score) in enumerate(ranked):
            fused[idx] = fused.get(idx, 0.0) + 1.0 / (k + rank + 1)
    return sorted(fused.items(), key=lambda kv: -kv[1])


def search_detail(root=None, query="", k=5, hybrid=False, alpha=HYBRID_ALPHA, rewrite=False,
                  rrf=False, cache=None, query_vec=None, meta=None):
    """检索并返回带打分明细的列表：[{path, offset, text, score, vector, bm25, index}]。

    score 是该索引内部按 alpha 混合后的分数；vector 是原始余弦相似度；bm25 是原始
    BM25 分（跨索引融合时用全局归一化把不同索引拉到同一尺度）。query_vec 可复用
    一次查询嵌入，避免跨索引检索时重复调用 Ollama。
    """
    if meta is None:
        meta = get_index(root)
    if not meta:
        raise FileNotFoundError(root)
    flat = _flat_chunks(meta)
    if not flat:  # 空索引（文件夹被清空后重建）：直接返回空结果，别让 numpy 报错
        return []
    queries = [query] + (query_variants(query) if rewrite else [])
    per_query = []
    for i, q in enumerate(queries):
        qv = query_vec if i == 0 else None
        per_query.append(_combined_scores(meta, q, hybrid, alpha, query_vec=qv, cache=cache))

    def pack(idx, score, vec, bm):
        return {"path": flat[idx][0], "offset": int(flat[idx][1]), "text": flat[idx][2],
                "score": float(score), "vector": float(vec), "bm25": float(bm), "index": int(idx)}

    if len(per_query) == 1:
        score, vec, bm = per_query[0]
        order = np.argsort(-score)[:k]
        return [pack(int(i), score[i], vec[i], bm[i]) for i in order]

    if rrf and len(per_query) > 1:
        ranked_sets = []
        for score, _, _ in per_query:
            order = np.argsort(-score)
            ranked_sets.append([(int(i), float(score[i])) for i in order])
        fused = _rrf(ranked_sets)[:k]
        return [pack(i, s, s, 0.0) for i, s in fused]

    # 多查询不做 RRF 时：取每个片段在任一查询下的最高分
    best = np.full(len(flat), -1e9, dtype=np.float32)
    best_vec = np.zeros(len(flat), dtype=np.float32)
    best_bm = np.zeros(len(flat), dtype=np.float32)
    for score, vec, bm in per_query:
        better = score > best
        best = np.where(better, score, best)
        best_vec = np.where(better, vec, best_vec)
        best_bm = np.where(better, bm, best_bm)
    order = np.argsort(-best)[:k]
    return [pack(int(i), best[i], best_vec[i], best_bm[i]) for i in order]


def search(root, query, k=5, hybrid=False, alpha=HYBRID_ALPHA, rewrite=False, rrf=False,
           cache=None, query_vec=None):
    """兼容旧接口：返回 [(path, offset, text, score)]。"""
    hits = search_detail(root=root, query=query, k=k, hybrid=hybrid, alpha=alpha,
                         rewrite=rewrite, rrf=rrf, cache=cache, query_vec=query_vec)
    return [(h["path"], h["offset"], h["text"], h["score"]) for h in hits]


def cmd_search(args):
    root = os.path.abspath(args.dir)
    try:
        hits = search(root, args.query, k=args.k, hybrid=args.hybrid, alpha=args.alpha,
                      rewrite=args.rewrite, rrf=args.rrf)
    except FileNotFoundError:
        log(f"{root} 尚未建立索引，请先运行 index。")
        return 1
    log(f"查询：{args.query}\n")
    for path, off, text, score in hits:
        log(f"[{score:.3f}] {path}  (第 {off} 个片段)")
        snippet = text.replace("\n", " ")
        log("    " + (snippet[:300] + "..." if len(snippet) > 300 else snippet))
        log("")
    return 0


def main():
    p = argparse.ArgumentParser(description="本地文档索引与检索")
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("index", help="建立/更新索引")
    pi.add_argument("dir")
    pi.add_argument("--rebuild", action="store_true", help="忽略增量，全部重建")
    pi.add_argument("--ext", help="只索引这些扩展名，逗号分隔，如 .docx,.pdf")
    pi.add_argument("--chunk-mode", choices=["heading", "fixed"], default=None)
    pi.add_argument("--exclude", help="排除规则：JSON 数组或每行一条（目录名/相对路径/通配符）")
    pi.set_defaults(func=cmd_index)

    ps = sub.add_parser("search", help="语义检索（默认向量+BM25 混合）")
    ps.add_argument("query")
    ps.add_argument("dir")
    ps.add_argument("-k", type=int, default=5)
    ps.add_argument("--no-hybrid", dest="hybrid", action="store_false",
                    help="只用向量，不叠加 BM25")
    ps.add_argument("--alpha", type=float, default=HYBRID_ALPHA, help="向量权重 0-1")
    ps.add_argument("--rewrite", action="store_true", help="用本地小模型改写查询（更慢）")
    ps.add_argument("--rrf", action="store_true", help="多查询结果用 RRF 融合")
    ps.set_defaults(func=cmd_search, hybrid=True)

    pt = sub.add_parser("status", help="查看索引状态")
    pt.add_argument("dir")
    pt.set_defaults(func=cmd_status)

    args = p.parse_args()
    sys.exit(args.func(args) or 0)


if __name__ == "__main__":
    main()
