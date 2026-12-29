#!/usr/bin/env python3
"""检索回归评测脚本。

默认用 tests/fixtures/corpus 这 3 个示例文件与匹配的假向量（不联网、不需要 Ollama），
也可以指定自己的语料与问题集做真实回归：

    python tests/eval.py --corpus "C:/path/to/corpus" --questions questions.json --real

问题集既支持 `[{query, expect}]`（expect 为语料内相对路径或文件名），也支持
旧版 rag_eval 的 `[{n, q}]`（n 是文件名开头的两位数编号，如 `12_xxx.pdf`）。

--real 使用本机 Ollama 的嵌入模型；加 --real 时若 Ollama 不可用会直接报错。
输出 Hit@1 / Hit@3 / Hit@5 / MRR 与平均耗时。
"""
import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import zlib
from datetime import datetime
from unittest import mock

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(PKG, "py"))

import local_rag as R  # noqa: E402


def fake_vec(text, dim=64):
    v = np.zeros(dim, dtype=np.float32)
    for t in R.tokenize(text):
        v[zlib.crc32(t.encode("utf-8")) % dim] += 1.0
    n = float(np.linalg.norm(v))
    return v / n if n else v


def fake_embed(texts):
    return [fake_vec(t) for t in texts]


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="dsh-local-index 检索回归评测")
    ap.add_argument("--corpus", default=os.path.join(HERE, "fixtures", "corpus"),
                    help="语料目录（默认 tests/fixtures/corpus）")
    ap.add_argument("--questions", default=os.path.join(HERE, "fixtures", "questions.json"),
                    help="问题集 JSON：[{query, expect}]")
    ap.add_argument("--k", type=int, default=5)
    ap.add_argument("--alpha", type=float, default=R.HYBRID_ALPHA)
    ap.add_argument("--real", action="store_true", help="用本机 Ollama 真实嵌入（默认假向量）")
    ap.add_argument("--min-hit1", type=float, default=0.8,
                    help="Hit@1 低于此值返回非零（默认 0.8）")
    ap.add_argument("--results", default=None,
                    help="可选：把本次评测结果写成 JSON（用于保留回归基线）")
    args = ap.parse_args(argv)

    with open(args.questions, "r", encoding="utf-8") as f:
        questions = json.load(f)
    if not os.path.isdir(args.corpus):
        ap.error("语料目录不存在: %s" % args.corpus)

    tmp = tempfile.mkdtemp(prefix="dsh-local-index-eval-")
    root = os.path.join(tmp, "corpus")
    shutil.copytree(args.corpus, root)
    try:
        if args.real:
            probe = R.probe_ollama(3.0)
            if not (probe.get("available") and probe.get("model_present")):
                print("Ollama 嵌入服务不可用: %s" % probe.get("error", ""))
                print("请先启动 Ollama 并运行: %s" % probe.get("pull_command", ""))
                return 2
            embed_fn = R.embed
            embed_many_fn = R.embed_many
        else:
            embed_fn = fake_embed
            embed_many_fn = fake_embed

        with mock.patch.object(R, "embed_many", embed_many_fn):
            rc = R.cmd_index(argparse.Namespace(dir=root, rebuild=True, ext=None, chunk_mode=None))
        if rc != 0:
            print("建立索引失败，rc=%d" % rc)
            return 1
        meta = R.load_index(root)

        hit1 = hit3 = hit5 = 0
        mrr = 0.0
        times = []
        print("问题集：%s（%d 条），语料：%s（%d 文件 / %d 片段），嵌入：%s"
              % (args.questions, len(questions), args.corpus, len(meta["files"]), meta["chunks"],
                 "Ollama" if args.real else "假向量"))
        rows = []
        for item in questions:
            query = item.get("query", item.get("q"))
            if not query:
                raise ValueError("问题条目缺少 query/q: %r" % (item,))
            expect = item.get("expect")
            target_n = item.get("n")
            if expect is None and target_n is None:
                raise ValueError("问题条目缺少 expect 或 n: %r" % (item,))
            t0 = time.time()
            qv = embed_fn([query])[0]
            hits = R.search_detail(meta=meta, query=query, k=args.k, hybrid=True,
                                   alpha=args.alpha, query_vec=qv)
            dt = (time.time() - t0) * 1000
            times.append(dt)
            paths = [h["path"] for h in hits]
            rank = None
            for i, path in enumerate(paths, 1):
                base = os.path.basename(path)
                if target_n is not None:
                    if base.startswith("%02d_" % int(target_n)):
                        rank = i
                        break
                elif path == expect or base == expect or path.endswith(os.sep + expect):
                    rank = i
                    break
            if rank == 1:
                hit1 += 1
            if rank and rank <= 3:
                hit3 += 1
            if rank:
                hit5 += 1
                mrr += 1.0 / rank
            top = "%s (%.3f)" % (paths[0], hits[0]["score"]) if hits else "（无结果）"
            print("  %-6s %-6s %-52s top=%-40s %.0fms"
                  % ("✓" if rank == 1 else "✗", ("#%d" % rank) if rank else "未命中",
                     query[:50], top, dt))
            rows.append({"query": query, "rank": rank,
                         "top": os.path.basename(paths[0]) if paths else None,
                         "top_score": round(hits[0]["score"], 6) if hits else None,
                         "ms": round(dt, 1)})

        n = len(questions)
        summary = {
            "schema": 1,
            "ran_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "embedding": "ollama:%s" % R.MODEL if args.real else "fake-vectors",
            "corpus_files": len(meta["files"]),
            "chunks": meta["chunks"],
            "questions": n,
            "k": args.k,
            "hybrid": True,
            "alpha": args.alpha,
            "hit1": hit1 / n,
            "hit3": hit3 / n,
            "hit5": hit5 / n,
            "mrr": mrr / n,
            "avg_ms": sum(times) / max(1, len(times)),
            "latency_note": "平均耗时含每次查询的一遍 embedding 请求，不含建索引时间",
            "rows": rows,
        }
        print("\nHit@1 %.1f%%  Hit@3 %.1f%%  Hit@5 %.1f%%  MRR %.4f  平均 %.1fms"
              % (100.0 * hit1 / n, 100.0 * hit3 / n, 100.0 * hit5 / n, mrr / n,
                 sum(times) / max(1, len(times))))
        if args.results:
            out = os.path.join(args.results)
            os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
            with open(out, "w", encoding="utf-8") as f:
                json.dump(summary, f, ensure_ascii=False, indent=2)
                f.write("\n")
            print("结果已写入: %s" % os.path.basename(out))
        return 0 if (hit1 / n) >= args.min_hit1 else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
