#!/usr/bin/env python3
"""index_center.py — 多个本地索引之上的小工具：登记目录校验与跨索引融合排序。

这里不保存任何本机路径：已登记目录由 DSH 插件设置（~/.dsh/local-index/settings.json）
传入，本模块只负责：

* normalize_dirs / resolve_registered：把目录列表规范化，并把工具里的 dir 参数
 限制在已登记目录之内（realpath 归一化、大小写不敏感比较、拒绝 .. 逃逸）。
* fuse_hits：跨索引融合。旧做法直接累加 1/(60+rank+1)，每个索引的第一名都得
  同样的 RRF 分，文档落在哪个索引决定排名而非相关度。新做法把每个候选的原始
  余弦相似度与 BM25 分放到全局归一化后再按 alpha 混合，RRF 分只作同分时的小
  加成；同一文件在多个索引重复出现时按 (绝对路径, 片段偏移) 去重。
"""
import os
import re

import numpy as np

RRF_K = 60
RRF_BONUS = 0.02  # 只用来打破全局归一分完全相同的并列，不压过相关度

# 启发式“结果是否值得信”的保守门槛：优先看未归一化的原始余弦相似度，
# 其次看去掉疑问词后的有意义检索词覆盖率。门槛只用在本机 4 个索引的校准
# 查询上，绝不把 min-max 后的相对排序分当置信度（混合模式下 Top1 也未必为 1.0）。
CONFIDENCE_COSINE = 0.78
CONFIDENCE_COMBINED_COSINE = 0.65
CONFIDENCE_LEXICAL_COVERAGE = 0.55
_QUERY_FILLERS = (
    "有哪几种", "我想知道", "告诉我", "是什么", "怎么样", "是不是", "可不可以",
    "多少钱", "有哪些", "哪几种", "如何", "怎么", "怎样", "什么", "多少",
    "几点", "哪些", "哪几", "是否", "可以", "请问", "帮我", "一下", "吗", "呢", "啊",
)
_FILLER_RE = re.compile("|".join(sorted((re.escape(x) for x in _QUERY_FILLERS),
                                        key=len, reverse=True)))
_EN_FILLER_RE = re.compile(r"\b(?:how|what|where|when|why|which|who|is|are|was|were|"
                           r"the|a|an|to|do|does|can|could|please|me|i|of|in|on|for)\b")
_WORD_RE = re.compile(r"[a-z0-9_]+")
_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")


def _terms(text):
    """与 local_rag.tokenize 同口径：英文数字按词，中文按二字组。"""
    text = str(text).lower()
    out = _WORD_RE.findall(text)
    for run in _CJK_RE.findall(text):
        if len(run) == 1:
            out.append(run)
        else:
            out.extend(run[i:i + 2] for i in range(len(run) - 1))
    return out


def query_terms(query):
    """去掉疑问/口语填充词后的有意义检索词（去重保持顺序）。"""
    cleaned = _EN_FILLER_RE.sub(" ", _FILLER_RE.sub(" ", str(query).lower()))
    return list(dict.fromkeys(_terms(cleaned)))


def assess_confidence(query, results, cosine_threshold=None, lexical_threshold=None,
                      combined_cosine_threshold=None):
    """对一批检索结果给出启发式匹配可靠性，不把归一化排序分当置信。

    返回 {confidence: high|low, confidence_basis: {best_similarity, lexical_coverage},
          warning?: 中文提示}。任一结果达到原始余弦门槛或有意义关键词覆盖率
    门槛，或同一条结果同时达到“原始余弦 >= 0.65 且关键词覆盖 >= 55%”的
    组合门槛，才是 high；所有结果都不达标才 low。余弦与关键词证据必须来自
    同一条结果，避免把 A 的高余弦和 B 的高词覆盖拼成一条“可靠结果”。
    它只衡量“有没有相关证据”，不判断答案是否正确，也不保证 high 的结果
    一定满足用户意图。
    """
    cos_th = CONFIDENCE_COSINE if cosine_threshold is None else float(cosine_threshold)
    combined_th = (CONFIDENCE_COMBINED_COSINE if combined_cosine_threshold is None
                   else float(combined_cosine_threshold))
    lex_th = (CONFIDENCE_LEXICAL_COVERAGE if lexical_threshold is None
              else float(lexical_threshold))
    terms = query_terms(query)
    best_cos, best_cov = 0.0, 0.0
    reliable = False
    for hit in results or []:
        sim = hit.get("similarity", hit.get("vector", 0.0)) if isinstance(hit, dict) else 0.0
        try:
            sim = float(sim)
        except (TypeError, ValueError):
            sim = 0.0
        text = hit.get("text") or hit.get("snippet") or "" if isinstance(hit, dict) else ""
        present = set(_terms(text))
        cov = (sum(1 for t in terms if t in present) / len(terms)) if terms else 0.0
        best_cos, best_cov = max(best_cos, sim), max(best_cov, cov)
        if sim >= cos_th or (sim >= combined_th and bool(terms) and cov >= lex_th):
            reliable = True
    out = {
        "confidence": "high" if reliable else "low",
        "confidence_basis": {
            "best_similarity": round(best_cos, 4),
            "lexical_coverage": round(best_cov, 4),
        },
    }
    if results and not reliable:
        out["warning"] = (
            "低置信提示：返回结果没有达到可靠匹配门槛（最高原始余弦 %.4f，"
            "有意义关键词覆盖 %d%%）。score 是候选集内 min-max 归一化相对排序分，"
            "不等于置信度；请改写查询或补充关键词，打开原文件核实后再引用。"
            % (best_cos, int(round(best_cov * 100)))
        )
    return out


def _minmax(values):
    arr = np.asarray(values, dtype=np.float32)
    lo, hi = float(np.min(arr)), float(np.max(arr))
    if hi - lo < 1e-12:
        return np.ones_like(arr, dtype=np.float32)
    return (arr - lo) / (hi - lo)


def normalize_dirs(entries):
    """接受 str / {name,path} 的列表，返回去重后的 [{name, path}]（绝对路径）。"""
    out, seen = [], set()
    for item in entries or []:
        if isinstance(item, str):
            path, name = item, ""
        elif isinstance(item, dict):
            path, name = item.get("path") or "", item.get("name") or ""
        else:
            continue
        path = str(path).strip().strip('"')
        if not path:
            continue
        path = os.path.abspath(os.path.expanduser(path))
        key = os.path.normcase(path)
        if key in seen:
            continue
        seen.add(key)
        name = str(name).strip() or os.path.basename(path.rstrip("\\/")) or path
        out.append({"name": name, "path": path})
    return out


def resolve_registered(dirs, directory):
    """找出目录列表中与 directory 相同的登记项；不在登记列表里返回 None。"""
    if not directory:
        return None
    target = os.path.normcase(os.path.realpath(os.path.abspath(
        os.path.expanduser(str(directory).strip().strip('"')))))
    for entry in dirs:
        root = os.path.normcase(os.path.realpath(entry["path"]))
        if root == target:
            return entry
    return None


def format_registered(dirs):
    return "、".join(f"{d['name']}({d['path']})" for d in dirs) or "（无）"


def fuse_hits(groups, k=5, hybrid=True, alpha=0.6):
    """跨索引融合排序。

    groups: [(index_name, root, hits)]，hits 是 local_rag.search_detail 的结果
    （含 vector 余弦、bm25 原始分、score 索引内混合分、path/offset/text）。
    返回按融合分数降序的前 k 条，字段：source/path/offset/text/score/similarity。
    """
    candidates = {}
    for name, root, hits in groups:
        for rank, hit in enumerate(hits):
            path = hit["path"]
            abs_path = os.path.join(root, path)
            key = (os.path.normcase(os.path.abspath(abs_path)), int(hit["offset"]))
            cand = {
                "source": name,
                "root": root,
                "path": path,
                "offset": int(hit["offset"]),
                "text": hit["text"],
                "vector": float(hit.get("vector", hit["score"])),
                "bm25": float(hit.get("bm25", 0.0)),
                "per_index_score": float(hit["score"]),
                "rank": rank,
                "rrf": 1.0 / (RRF_K + rank + 1),
            }
            prev = candidates.get(key)
            # 同一文件被父目录索引和专用索引同时收录时只留一条：取索引内分更高的；
            # 同分时优先更具体的（根路径更长的）索引。
            if prev is None or cand["per_index_score"] > prev["per_index_score"] or (
                    cand["per_index_score"] == prev["per_index_score"]
                    and len(cand["root"]) > len(prev["root"])):
                candidates[key] = cand
    if not candidates:
        return []
    vals = list(candidates.values())
    gvec = _minmax([c["vector"] for c in vals])
    if hybrid:
        gbm = _minmax([c["bm25"] for c in vals])
        for c, v, b in zip(vals, gvec, gbm):
            c["score"] = float(alpha * v + (1 - alpha) * b)
    else:
        for c, v in zip(vals, gvec):
            c["score"] = float(v)
    # RRF 加成很小，只在全局归一化分数并列时起作用
    for c in vals:
        c["fused"] = c["score"] + RRF_BONUS * c["rrf"]
    vals.sort(key=lambda c: (-round(c["fused"], 6), -c["vector"],
                             -c["per_index_score"], c["path"], c["offset"]))
    out = []
    for c in vals[:k]:
        out.append({
            "source": c["source"],
            "path": c["path"],
            "offset": c["offset"],
            "text": c["text"],
            "score": round(c["score"], 4),
            "similarity": round(c["vector"], 4),
        })
    return out
