#!/usr/bin/env python3
"""bridge.py — dsh-local-index 的 Python 侧桥。

只往 stdout 写一行一个 JSON 对象；人读信息一律进 stderr 或 payload 的 message/log。
子命令：
  search --query Q [--dir D] [--k N] [--no-hybrid] [--alpha A] [--snippet-chars N]
  status [--ollama-timeout S]
  update [--dir D] [--rebuild]
  watch [--interval S] [--silence S] [--once]
  serve                     常驻 worker：stdin 一行一个请求 JSON，stdout 一行一个响应 JSON
目录来源（按优先级）：--dirs '<JSON>' > --settings <settings.json> > ~/.dsh/local-index/settings.json
"""
import argparse
import contextlib
import io
import json
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import local_rag as R  # noqa: E402
import index_center as C  # noqa: E402

DEFAULT_SETTINGS = os.path.join(os.path.expanduser("~"), ".dsh", "local-index", "settings.json")
RRF_NODE = 60


class BridgeError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


def _force_utf8_stdio():
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def emit(obj):
    line = json.dumps(obj, ensure_ascii=False) + "\n"
    buf = getattr(sys.__stdout__, "buffer", None)
    if buf is not None:
        buf.write(line.encode("utf-8"))
        buf.flush()
    else:
        sys.__stdout__.write(line)
        sys.__stdout__.flush()


def compact(obj):
    return {k: v for k, v in obj.items() if v not in (None, "")}


def tail(text, n=400):
    text = (text or "").strip()
    return text if len(text) <= n else "…" + text[-n:]


# ---------------------------------------------------------------- 参数规范化

def normalize_dirs(entries):
    return C.normalize_dirs(entries)


def normalize_excludes(entries):
    return R.normalize_exclusions(entries)


def load_exclude_for_cli(args):
    raw = getattr(args, "exclude", None)
    if raw is not None:
        return normalize_excludes(raw)
    if getattr(args, "dirs", None) is not None:
        return normalize_excludes(None)
    path = getattr(args, "settings", None) or DEFAULT_SETTINGS
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return normalize_excludes(data.get("exclude"))
    except FileNotFoundError:
        return normalize_excludes(None)
    except Exception as e:
        raise BridgeError("BAD_REQUEST", "读取设置文件失败：%s" % e)


def _bool(v, default=True):
    if isinstance(v, bool):
        return v
    if v is None:
        return default
    if isinstance(v, str):
        return v.strip().lower() not in ("0", "false", "no", "off")
    return bool(v)


def _float(v, default, lo=None, hi=None):
    try:
        x = float(v)
    except (TypeError, ValueError):
        x = default
    if lo is not None:
        x = max(lo, x)
    if hi is not None:
        x = min(hi, x)
    return x


def _int(v, default, lo=None, hi=None):
    try:
        x = int(v)
    except (TypeError, ValueError):
        x = default
    if lo is not None:
        x = max(lo, x)
    if hi is not None:
        x = min(hi, x)
    return x


def snippet(text, n):
    t = " ".join((text or "").split())
    return t if len(t) <= n else t[:n] + "…"


def registered_or_error(dirs, directory):
    if not directory:
        raise BridgeError("NO_TARGET", "参数 dir 不能为空；已登记目录：" + C.format_registered(dirs))
    entry = C.resolve_registered(dirs, directory)
    if entry is None:
        raise BridgeError("DIR_NOT_REGISTERED",
                          "dir 必须是已登记目录之一：" + C.format_registered(dirs))
    return entry


def ensure_embed():
    probe = R.probe_ollama(2.0)
    if not probe.get("available"):
        raise BridgeError(
            "EMBED_UNAVAILABLE",
            "无法连接本地 Ollama 嵌入服务（%s）。请先启动 Ollama（桌面应用或 ollama serve），"
            "启动后重试即可。" % probe.get("error", ""))
    if not probe.get("model_present"):
        raise BridgeError(
            "EMBED_UNAVAILABLE",
            "缺少嵌入模型 %s。请先运行：%s" % (R.MODEL, probe["pull_command"]))
    return probe


def _embed_query(query):
    try:
        return R.embed([query])[0]
    except R.EmbedUnavailable as e:
        raise BridgeError("EMBED_UNAVAILABLE", str(e))


# ---------------------------------------------------------------- search / status / update

def run_search(dirs, params):
    query = str(params.get("query") or "").strip()
    if not query:
        raise BridgeError("BAD_REQUEST", "query 不能为空")
    k = _int(params.get("k"), 5, 1, 50)
    hybrid = _bool(params.get("hybrid"), True)
    alpha = _float(params.get("alpha"), R.HYBRID_ALPHA, 0.0, 1.0)
    snip = _int(params.get("snippet_chars"), 300, 30, 2000)
    directory = params.get("dir") or ""

    if directory:
        entry = registered_or_error(dirs, directory)
        root = entry["path"]
        meta = R.get_index(root)
        if not meta:
            return {"ok": True, "mode": "single", "query": query, "indexed": False,
                    "root": root, "count": 0, "results": [],
                    "message": "该目录还没有索引；先用 local_index_update（或设置页的「立即增量更新」）建立。"}
        if not meta.get("chunks"):
            return {"ok": True, "mode": "single", "query": query, "indexed": False,
                    "root": root, "count": 0, "results": [],
                    "message": "该目录的索引是空的（没有可索引文件）；重新更新一次即可。"}
        ensure_embed()
        qvec = _embed_query(query)
        hits = R.search_detail(meta=meta, query=query, k=k, hybrid=hybrid, alpha=alpha,
                               query_vec=qvec)
        results = [{"source": entry["name"], "path": h["path"], "offset": h["offset"],
                    "score": round(h["score"], 4), "similarity": round(h["vector"], 4),
                    "snippet": snippet(h["text"], snip)} for h in hits]
        out = {"ok": True, "mode": "single", "query": query, "indexed": True,
               "root": root, "count": len(results), "results": results}
        if results:
            out.update(C.assess_confidence(query, hits))
        return out

    # 跨索引：查询只嵌入一次，每个索引各取前 k 个候选，再全局归一化融合
    targets = []
    skipped = []
    for entry in dirs:
        root = entry["path"]
        meta = R.get_index(root) if os.path.isdir(root) else None
        if meta and meta.get("chunks"):
            targets.append((entry, meta))
        else:
            skipped.append(entry["name"])
    if not targets:
        raise BridgeError("NO_TARGET",
                          "没有已建立索引的目录；请先添加目录并运行 local_index_update。")
    ensure_embed()
    qvec = _embed_query(query)
    groups = []
    fulltexts = {}
    for entry, meta in targets:
        hits = R.search_detail(meta=meta, query=query, k=k, hybrid=hybrid, alpha=alpha,
                               query_vec=qvec)
        for h in hits:
            fulltexts[(entry["name"], h["path"], int(h["offset"]))] = h["text"]
        groups.append((entry["name"], entry["path"], hits))
    fused = C.fuse_hits(groups, k=k, hybrid=hybrid, alpha=alpha)
    results = [{"source": h["source"], "path": h["path"], "offset": h["offset"],
                "score": h["score"], "similarity": h["similarity"],
                "snippet": snippet(h["text"], snip)} for h in fused]
    out = {"ok": True, "mode": "all", "query": query, "indexed": True,
           "count": len(results), "results": results}
    if results:
        evidence = [dict(h, text=fulltexts.get((h["source"], h["path"], int(h["offset"])), ""))
                    for h in fused]
        out.update(C.assess_confidence(query, evidence))
    if skipped:
        out["message"] = "以下目录尚未建立索引，本次未参与检索：" + "、".join(skipped)
    return out


def run_status(dirs, params, timeout=2.0):
    probe = R.probe_ollama(timeout)
    rows, total = [], 0
    for entry in dirs:
        root = entry["path"]
        exists = os.path.isdir(root)
        meta = R.get_index(root) if exists else None
        indexed = bool(meta)
        chunks = int(meta["chunks"]) if meta else 0
        total += chunks
        rows.append({
            "name": entry["name"], "path": root, "exists": exists, "indexed": indexed,
            "chunks": chunks, "files": len(meta["files"]) if meta else 0,
            "model": meta.get("model", "") if meta else "",
            "dims": int(meta.get("dim", 0)) if meta else 0,
            "chunk_mode": meta.get("chunk_mode", R.CHUNK_MODE) if meta else "",
            "chunk_chars": int(meta.get("chunk_chars", R.CHUNK_CHARS)) if meta else R.CHUNK_CHARS,
            "built_at": meta.get("built_at", "") if meta else "",
        })
    return {"ok": True, "ollama": probe, "index_count": len(rows),
            "total_chunks": total, "indexes": rows}


def run_update(dirs, params, exclude=None):
    directory = params.get("dir") or ""
    rebuild = _bool(params.get("rebuild"), False)
    rules = normalize_excludes(params.get("exclude") if exclude is None else exclude)
    if directory:
        targets = [registered_or_error(dirs, directory)]
    else:
        targets = list(dirs)
        if not targets:
            raise BridgeError("NO_TARGET", "还没有登记任何目录；请先在设置页添加目录。")
    ensure_embed()
    t0 = time.time()
    updated, failed = [], []
    for entry in targets:
        root = entry["path"]
        buf = io.StringIO()
        try:
            with contextlib.redirect_stdout(buf):
                rc = R.cmd_index(argparse.Namespace(dir=root, rebuild=rebuild, ext=None,
                                                    chunk_mode=None, exclude=rules))
        except R.EmbedUnavailable as e:
            rc, buf = 1, io.StringIO(str(e))
        except Exception as e:  # 单个目录失败不影响其余目录
            rc, buf = 1, io.StringIO("%s: %s" % (type(e).__name__, e))
        out = buf.getvalue()
        meta = R.load_index(root)
        if rc == 0 and meta is not None:
            updated.append({"name": entry["name"], "path": root,
                            "files": len(meta["files"]), "chunks": int(meta["chunks"]),
                            "built_at": meta.get("built_at", ""), "log": tail(out)})
        else:
            if rc == 2:
                msg = "索引正被另一个进程写入（或无法取得写锁），稍后重试。"
            else:
                msg = tail(out, 200) or "更新失败（目录不存在，或没有可索引的内容）。"
            failed.append({"name": entry["name"], "path": root, "error": msg, "log": tail(out)})
    payload = {"ok": len(failed) == 0, "rebuild": rebuild,
               "elapsed_s": round(time.time() - t0, 1), "updated": updated, "failed": failed}
    if failed and not updated:
        payload["error"] = {"code": "UPDATE_FAILED", "message": failed[0]["error"]}
    return payload


# ---------------------------------------------------------------- watch

def writing_marker_active(root):
    marker = os.path.join(root, R.INDEX_DIR, ".writing")
    if not os.path.exists(marker):
        return False
    pid = R.read_pid_file(marker)
    return bool(pid and pid != os.getpid() and R.pid_alive(pid))


def snapshot(root, exclude=None):
    files = {}
    for full, mtime, size in R.scan_files(root, None, normalize_excludes(exclude)):
        rel = os.path.relpath(full, root).replace("\\", "/")
        files[rel] = (mtime, size)
    return files


def load_file_table(root):
    """读轻量 manifest.json（没有就退回 index.json），避免每轮读几十 MB 的索引。"""
    meta_dir = os.path.join(root, R.INDEX_DIR)
    has_index = os.path.exists(os.path.join(meta_dir, "index.json"))
    mpath = os.path.join(meta_dir, "manifest.json")
    if os.path.exists(mpath):
        try:
            with open(mpath, "r", encoding="utf-8") as f:
                data = json.load(f)
            # 正常 manifest 必须有 index.json 对应；只有“全是被跳过文件”的目录
            # 允许 no_index=true 的 manifest-only 记录。
            if has_index or data.get("no_index"):
                table = {f.get("path"): (f.get("mtime"), f.get("size"))
                         for f in data.get("files") or []}
                # 无法解析/为空而被 cmd_index 跳过的文件也写入 manifest.skipped。
                # 它们仍存在于目录中，但不是索引错误；纳入比对避免 watcher 每轮重复重建。
                for f in data.get("skipped") or []:
                    table[f.get("path")] = (f.get("mtime"), f.get("size"))
                return table
        except Exception:
            pass
    if not has_index:
        return None
    try:
        meta = R.load_index(root)
    except Exception:
        return None
    if meta is None:
        return None
    return {f.get("path"): (f.get("mtime"), f.get("size")) for f in meta.get("files") or []}


def diff_against_index(root, exclude=None):
    """返回 {added: [...], changed: [...], removed: [...]}；索引不存在返回 None。"""
    indexed = load_file_table(root)
    if indexed is None:
        return None
    rules = normalize_excludes(exclude)
    current = snapshot(root, rules)
    added = [p for p in current if p not in indexed]
    removed = [p for p in indexed if p not in current]
    changed = []
    for p, (mtime, size) in current.items():
        prev = indexed.get(p)
        if prev is None:
            continue
        old_mtime, old_size = prev
        if old_size != size or old_mtime is None or abs(old_mtime - mtime) > 1e-6:
            changed.append(p)
    stamp = tuple((p, current.get(p)) for p in sorted(set(added) | set(changed)))
    return {"added": sorted(added), "changed": sorted(changed), "removed": sorted(removed),
            "stamp": stamp}


def reindex_one(entry, silence, exclude=None):
    root = entry["path"]
    rules = normalize_excludes(exclude)
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            rc = R.cmd_index(argparse.Namespace(dir=root, rebuild=False, ext=None,
                                                chunk_mode=None, exclude=rules))
    except R.EmbedUnavailable as e:
        return {"ok": False, "event": "reindex", "name": entry["name"], "rc": 1,
                "error": str(e), "log": tail(buf.getvalue(), 200), "alive": True,
                "at": time.strftime("%H:%M:%S")}
    except Exception as e:
        return {"ok": False, "event": "reindex", "name": entry["name"], "rc": 1,
                "error": "%s: %s" % (type(e).__name__, e), "log": tail(buf.getvalue(), 200),
                "alive": True, "at": time.strftime("%H:%M:%S")}
    return {"ok": rc == 0, "event": "reindex", "name": entry["name"], "rc": rc,
            "log": tail(buf.getvalue(), 200), "alive": True,
            "at": time.strftime("%H:%M:%S")}


def run_watch(dirs, interval=30.0, silence=30.0, once=False, max_rounds=0, exclude=None):
    rules = normalize_excludes(exclude)
    roots = [(d["name"], d["path"]) for d in dirs if os.path.isdir(d["path"])]
    if not roots:
        raise BridgeError("NO_TARGET", "没有可监听的已登记目录；请先在设置页添加目录。")
    interval = max(1.0, float(interval or 30.0))
    silence = max(0.0, float(silence or 0.0))
    emit(compact({"ok": True, "event": "watching", "roots": [{"name": n, "path": p} for n, p in roots],
                  "exclude": rules, "interval_s": interval, "silence_s": silence,
                  "at": time.strftime("%H:%M:%S")}))
    pending = {}
    probe_ok = False
    next_probe = 0.0
    backoff = 5.0
    rounds = 0
    while True:
        rounds += 1
        now = time.time()
        if now >= next_probe:
            probe = R.probe_ollama(2.0)
            ok = bool(probe.get("available") and probe.get("model_present"))
            if ok != probe_ok:
                if ok:
                    emit(compact({"ok": True, "event": "embed-available",
                                  "at": time.strftime("%H:%M:%S")}))
                else:
                    emit(compact({"ok": True, "event": "embed-unavailable",
                                  "error": probe.get("error") or
                                  ("缺少模型 " + R.MODEL + "，请运行 " + probe.get("pull_command", "")),
                                  "at": time.strftime("%H:%M:%S")}))
            probe_ok = ok
            backoff = 5.0 if ok else min(60.0, max(5.0, backoff * 1.5))
            next_probe = time.time() + (30.0 if ok else backoff)

        if probe_ok:
            for name, root in roots:
                if writing_marker_active(root):
                    continue
                diff = diff_against_index(root, rules)
                if diff is None:
                    # 目录还没有索引（新登记 / 索引被删）：把现有文件全部视为新增，
                    # 静默后自动补建索引，用户无需手动点「立即增量更新」。
                    current = snapshot(root, rules)
                    if not current:
                        pending.pop(name, None)
                        continue
                    diff = {"added": sorted(current), "changed": [], "removed": [],
                            "stamp": tuple((p, current[p]) for p in sorted(current))}
                if not (diff["added"] or diff["changed"] or diff["removed"]):
                    pending.pop(name, None)
                    continue
                key = (diff.get("stamp"), tuple(diff["removed"]))
                entry = pending.get(name)
                if entry is not None and entry["key"] == key:
                    # 同一组变更持续存在：不重置 first_seen，也不重置静默开始时间；
                    # 只有变更集合变成另一组时才重新开始计时。
                    entry["last_seen"] = now
                else:
                    pending[name] = {"key": key, "first_seen": now, "last_seen": now,
                                     "since": now}
                    emit(compact({"ok": True, "event": "pending", "name": name,
                                  "added": len(diff["added"]), "changed": len(diff["changed"]),
                                  "removed": len(diff["removed"]), "at": time.strftime("%H:%M:%S")}))
        for name in list(pending):
            entry = pending[name]
            if time.time() - entry["first_seen"] < silence:
                continue
            if not probe_ok:
                continue
            target = next(((n, p) for n, p in roots if n == name), None)
            if target is None:
                pending.pop(name, None)
                continue
            emit(compact({"ok": True, "event": "reindex-start", "name": name, "alive": True,
                          "at": time.strftime("%H:%M:%S")}))
            payload = reindex_one({"name": target[0], "path": target[1]}, silence, rules)
            emit(compact(payload))
            pending.pop(name, None)
        if once or (max_rounds and rounds >= max_rounds):
            emit(compact({"ok": True, "event": "idle", "alive": True,
                          "at": time.strftime("%H:%M:%S")}))
            return
        time.sleep(interval)


# ---------------------------------------------------------------- serve / CLI

def handle_request(dirs, cmd, params):
    params = params or {}
    if cmd == "search":
        return run_search(dirs, params)
    if cmd == "status":
        return run_status(dirs, params, _float(params.get("ollama_timeout"), 2.0, 0.5, 30.0))
    if cmd == "update":
        return run_update(dirs, params, params.get("exclude") if "exclude" in params else None)
    raise BridgeError("BAD_REQUEST", "未知命令: %s" % cmd)


def run_serve():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            emit({"id": None, "ok": False,
                  "error": {"code": "BAD_REQUEST", "message": "非法 JSON 请求"}})
            continue
        rid = req.get("id")
        cmd = req.get("cmd")
        params = req.get("params") or {}
        dirs = normalize_dirs(params.get("dirs") or [])
        try:
            payload = handle_request(dirs, cmd, params)
        except BridgeError as e:
            emit({"id": rid, "ok": False, "error": {"code": e.code, "message": e.message}})
            continue
        except Exception as e:
            emit({"id": rid, "ok": False,
                  "error": {"code": "INTERNAL", "message": "%s: %s" % (type(e).__name__, e)}})
            continue
        out = {"id": rid}
        out.update(payload)
        emit(out)


def load_dirs_for_cli(args):
    if getattr(args, "dirs", None):
        data = json.loads(args.dirs)
        if isinstance(data, dict):
            data = data.get("dirs") or []
        return normalize_dirs(data)
    path = getattr(args, "settings", None) or DEFAULT_SETTINGS
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return normalize_dirs(data.get("dirs") or [])
    except FileNotFoundError:
        return []
    except Exception as e:
        raise BridgeError("BAD_REQUEST", "读取设置文件失败：%s" % e)


def _apply_settings_defaults(args):
    """命令行未给出的检索参数，从设置文件补默认值（方便手工运行）。"""
    path = getattr(args, "settings", None) or DEFAULT_SETTINGS
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return
    if args.cmd == "search":
        if args.alpha is None:
            args.alpha = _float(data.get("alpha"), R.HYBRID_ALPHA, 0.0, 1.0)
        if args.snippet_chars is None:
            args.snippet_chars = _int(data.get("snippetChars"), 300, 30, 2000)
    if args.cmd == "watch" and data.get("watch"):
        w = data["watch"]
        if args.interval is None:
            args.interval = _float(w.get("intervalSec"), 30.0, 1.0, 3600.0)
        if args.silence is None:
            args.silence = _float(w.get("silenceSec"), 30.0, 1.0, 3600.0)


def main(argv=None):
    _force_utf8_stdio()
    p = argparse.ArgumentParser(description="dsh-local-index bridge")
    p.add_argument("--dirs", help="已登记目录 JSON，如 [{\"name\":\"资料\",\"path\":\"D:\\\\docs\"}]")
    p.add_argument("--settings", help="settings.json 路径（默认 ~/.dsh/local-index/settings.json）")
    p.add_argument("--exclude", help="排除规则 JSON 数组/每行一条（目录名、相对路径或通配符）")
    sub = p.add_subparsers(dest="cmd", required=True)

    ps = sub.add_parser("search", help="检索")
    ps.add_argument("--query", required=True)
    ps.add_argument("--dir", help="只查这个已登记目录")
    ps.add_argument("--k", type=int, default=5)
    ps.add_argument("--no-hybrid", dest="hybrid", action="store_false")
    ps.add_argument("--alpha", type=float, default=None)
    ps.add_argument("--snippet-chars", type=int, default=None)
    ps.set_defaults(hybrid=True)

    pt = sub.add_parser("status", help="查看索引状态")
    pt.add_argument("--ollama-timeout", type=float, default=2.0)

    pu = sub.add_parser("update", help="增量更新索引")
    pu.add_argument("--dir")
    pu.add_argument("--rebuild", action="store_true")

    pw = sub.add_parser("watch", help="监听目录变化并在安静 silence 秒后增量更新")
    pw.add_argument("--interval", type=float, default=None)
    pw.add_argument("--silence", type=float, default=None)
    pw.add_argument("--once", action="store_true")

    sub.add_parser("serve", help="常驻 worker（JSON 行协议）")
    args = p.parse_args(argv)

    try:
        if args.cmd == "serve":
            run_serve()
            return 0
        dirs = load_dirs_for_cli(args)
        exclude = load_exclude_for_cli(args)
        _apply_settings_defaults(args)
        if args.cmd == "search":
            params = {"query": args.query, "dir": args.dir, "k": args.k,
                      "hybrid": args.hybrid, "alpha": args.alpha,
                      "snippet_chars": args.snippet_chars}
            emit(run_search(dirs, params))
        elif args.cmd == "status":
            emit(run_status(dirs, {}, args.ollama_timeout))
        elif args.cmd == "update":
            emit(run_update(dirs, {"dir": args.dir, "rebuild": args.rebuild, "exclude": exclude}))
        elif args.cmd == "watch":
            run_watch(dirs, args.interval, args.silence, args.once, exclude=exclude)
        return 0
    except BridgeError as e:
        emit({"ok": False, "error": {"code": e.code, "message": e.message}})
        return 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
