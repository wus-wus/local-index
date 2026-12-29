#!/usr/bin/env python3
"""dsh-local-index 核心单元测试（不联网、不需要 Ollama；嵌入用确定性假向量）。

运行：python -m unittest discover -s tests -v
或：  python tests/test_core.py
"""
import argparse
import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
import zlib
from unittest import mock

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
PKG = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(PKG, "py"))

import local_rag as R          # noqa: E402
import index_center as C       # noqa: E402
import bridge as B             # noqa: E402


def fake_vec(text, dim=64):
    v = np.zeros(dim, dtype=np.float32)
    for t in R.tokenize(text):
        v[zlib.crc32(t.encode("utf-8")) % dim] += 1.0
    n = float(np.linalg.norm(v))
    return v / n if n else v


def fake_embed_many(texts):
    return [fake_vec(t) for t in texts]


def fake_embed(texts):
    return [fake_vec(t) for t in texts]


def fake_probe(**extra):
    probe = {"available": True, "model_present": True, "model": R.MODEL,
             "pull_command": "ollama pull " + R.MODEL}
    probe.update(extra)
    return probe


def ns(**kw):
    base = {"dir": None, "rebuild": False, "ext": None, "chunk_mode": None, "exclude": None}
    base.update(kw)
    return argparse.Namespace(**base)


def write(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


class TokenizeBm25Tests(unittest.TestCase):
    def test_tokenize_chinese_bigram_and_english(self):
        toks = R.tokenize("生活费补助 Hello_World 123")
        self.assertIn("生活", toks)
        self.assertIn("活费", toks)
        self.assertIn("hello_world", toks)
        self.assertIn("123", toks)

    def test_bm25_prefers_relevant(self):
        docs = [R.tokenize("今天天气很好适合出门"),
                R.tokenize("生活费补助每月按时发放到账户"),
                R.tokenize("入团申请书需要写清楚入团动机")]
        scores = R.bm25_scores("生活费补助", docs)
        self.assertGreater(float(scores[1]), float(scores[0]))
        self.assertGreater(float(scores[1]), float(scores[2]))

    def test_cached_bm25_postings_match_reference(self):
        # 回归保护：倒排必须按词连续聚合（不能按文档顺序交错），且打分与旧逐词扫描公式一致。
        texts = [
            "生活费补助每月发放到学生账户，生活费补助按月结算。",
            "入团申请书需要写清楚入团动机，申请书格式见模板。",
            "宿舍门禁时间是晚间十一点，门禁卡遗失请到值班室补办。",
            "差旅报销流程包含出差申请、票据粘贴与财务审核。",
            "生活费补助申请需要填写家庭情况说明表并签字。",
            "每月按时发放生活费补助到绑定银行卡。",
            "入团考试通过后提交入团申请书与一寸照片。",
            "门禁刷卡异常时联系宿管老师；生活费补助问题咨询辅导员。",
        ]
        docs = [R.tokenize(t) for t in texts]
        query = "生活费补助每月怎么申请 入团申请书 门禁时间"
        q = R.tokenize(query)
        n = len(docs)
        k1, b = 1.5, 0.75
        expected = np.zeros(n, dtype=np.float32)
        df = {}
        for toks in docs:
            for term in set(toks):
                df[term] = df.get(term, 0) + 1
        avgdl = sum(len(t) for t in docs) / n
        for term in set(q):
            if term not in df:
                continue
            w = float(np.log(1 + (n - df[term] + 0.5) / (df[term] + 0.5)))
            for i, toks in enumerate(docs):
                tf = toks.count(term)
                if tf:
                    expected[i] += w * tf * (k1 + 1) / (
                        tf + k1 * (1 - b + b * len(toks) / avgdl))
        meta = {"chunks": n}
        meta["_doc_tokens"] = docs
        cached = R.bm25_scores(query, None, stats=R._get_bm25_stats(meta))
        self.assertTrue(np.allclose(cached, expected, atol=1e-5, rtol=1e-5))
        self.assertEqual(list(np.argsort(-cached)), list(np.argsort(-expected)))

    def test_minmax_single_candidate_is_full_score(self):
        out = R._minmax(np.asarray([0.5, 0.5], dtype=np.float32))
        self.assertTrue(np.allclose(out, 1.0))


class ChunkTests(unittest.TestCase):
    def test_fixed_chunk_respects_limit(self):
        text = "\n".join("第%d段 %s" % (i, "内容" * 300) for i in range(5))
        chunks = R.chunk_text(text, "fixed")
        self.assertGreaterEqual(len(chunks), 2)
        for c in chunks:
            self.assertLessEqual(len(c), R.CHUNK_CHARS, "块长超过 CHUNK_CHARS")
            self.assertGreaterEqual(len(c), 20)

    def test_heading_chunk_includes_heading(self):
        text = "# 标题一\n" + "正文内容" * 100
        chunks = R.chunk_text(text, "heading")
        self.assertTrue(chunks)
        self.assertTrue(any("标题一" in c for c in chunks))

    def test_empty_text_no_chunks(self):
        self.assertEqual(R.chunk_text("   \n  "), [])


class FusionTests(unittest.TestCase):
    def _hit(self, path, vector, bm25=0.0, score=None, offset=0):
        return {"path": path, "offset": offset, "text": path,
                "score": vector if score is None else score,
                "vector": vector, "bm25": bm25}

    def test_global_normalization_beats_index_rank(self):
        # 每个索引只有一条候选：旧 RRF 两者同分；新融合应按相关度排序
        groups = [
            ("A", r"C:\idx\a", [self._hit("weak.md", 0.30)]),
            ("B", r"C:\idx\b", [self._hit("strong.md", 0.90)]),
        ]
        fused = C.fuse_hits(groups, k=5, hybrid=True, alpha=0.6)
        self.assertEqual(fused[0]["path"], "strong.md")
        self.assertGreater(fused[0]["score"], fused[1]["score"])

    def test_duplicate_chunk_deduplicated(self):
        groups = [
            ("A", r"C:\idx\a", [self._hit("same.md", 0.50, score=0.50),
                                self._hit("other.md", 0.60, score=0.60)]),
            ("B", r"C:\idx\a", [self._hit("same.md", 0.90, score=0.90)]),
        ]
        fused = C.fuse_hits(groups, k=10, hybrid=False)
        self.assertEqual(len(fused), 2)
        # 同文件重复候选只留一条，并保留索引内分更高的那条（same.md 0.90）
        self.assertEqual(fused[0]["path"], "same.md")

    def test_hybrid_differs_from_pure_vector(self):
        groups = [
            ("A", r"C:\idx\a", [self._hit("vec.md", 0.95, bm25=0.0),
                                self._hit("bm25.md", 0.10, bm25=9.0)]),
        ]
        pure = C.fuse_hits(groups, k=5, hybrid=False)
        hybrid = C.fuse_hits(groups, k=5, hybrid=True, alpha=0.3)
        self.assertEqual(pure[0]["path"], "vec.md")
        # 归一化后向量 vec.md=1 / bm25.md=0，BM25 相反；alpha=0.3 时 BM25 项权重 0.7，应反超
        self.assertEqual(hybrid[0]["path"], "bm25.md")


class ConfidenceTests(unittest.TestCase):
    """低置信提示与“归一化 1.0 不等于高置信”的回归测试。"""

    def test_query_terms_drop_question_fillers(self):
        terms = C.query_terms("差旅报销流程是什么")
        self.assertIn("差旅", terms)
        self.assertIn("报销", terms)
        self.assertIn("流程", terms)
        for filler in ("什么", "是什", "怎么", "如何", "多少"):
            self.assertNotIn(filler, terms)
        self.assertEqual(C.query_terms("生活费补助每月发多少钱"),
                         ["生活", "活费", "费补", "补助", "助每", "每月", "月发"])

    def test_normalized_top1_is_low_confidence_without_evidence(self):
        result = C.assess_confidence("差旅报销流程是什么", [{
            "score": 1.0, "similarity": 0.6400,
            "text": "恋爱关系问题管理，讲述如何沟通。",
            "snippet": "恋爱关系问题管理",
        }])
        self.assertEqual(result["confidence"], "low")
        self.assertEqual(result["confidence_basis"]["best_similarity"], 0.64)
        self.assertEqual(result["confidence_basis"]["lexical_coverage"], 0.0)
        self.assertIn("归一化", result["warning"])
        self.assertIn("Top1=1.0", result["warning"])

    def test_raw_cosine_can_mark_high(self):
        result = C.assess_confidence("数据库事务隔离级别", [{
            "score": 0.8, "similarity": 0.79, "text": "完全不含查询词",
        }])
        self.assertEqual(result["confidence"], "high")
        self.assertNotIn("warning", result)

    def test_meaningful_keyword_coverage_can_mark_high(self):
        result = C.assess_confidence("生活费补助每月发多少钱", [{
            "score": 1.0, "similarity": 0.69,
            "text": "关于开展在校学生生活费补助工作的通知：补助标准见下。",
        }])
        self.assertEqual(result["confidence"], "high")
        self.assertGreaterEqual(result["confidence_basis"]["lexical_coverage"], 0.55)

    def test_cosine_and_lexical_evidence_must_share_one_result(self):
        result = C.assess_confidence("入团申请书怎么写", [
            {"score": 0.6045, "similarity": 0.5996,
             "text": "入团申请书怎么写？这是文档里被引用的提问示例。"},
            {"score": 0.6, "similarity": 0.7153, "text": "广东大学生创业竞赛作品封面模版"},
        ])
        self.assertEqual(result["confidence"], "low")
        self.assertIn("warning", result)
        # 最高余弦与最高词覆盖分别来自不同结果，不能拼成可靠匹配
        self.assertEqual(result["confidence_basis"]["best_similarity"], 0.7153)
        self.assertEqual(result["confidence_basis"]["lexical_coverage"], 0.8)

    def test_unrelated_generic_tokens_are_low(self):
        for query, text, sim in [
            ("今天天气怎么样", "天气预报：明天有雨", 0.6868),
            ("如何做红烧肉", "如何写好课程论文", 0.6188),
            ("入党申请书格式", "提交申请材料与证书", 0.6468),
        ]:
            result = C.assess_confidence(query, [{"score": 1.0, "similarity": sim, "text": text}])
            self.assertEqual(result["confidence"], "low", (query, result))


class DirSafetyTests(unittest.TestCase):
    def test_normalize_and_resolve_registered(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = os.path.join(tmp, "a")
            b = os.path.join(tmp, "b")
            os.makedirs(a)
            os.makedirs(b)
            dirs = C.normalize_dirs([{"name": "A", "path": a}, a, {"name": "B", "path": b}])
            self.assertEqual(len(dirs), 2)
            self.assertIsNotNone(C.resolve_registered(dirs, a))
            self.assertIsNotNone(C.resolve_registered(dirs, b))
            dirs_a = C.normalize_dirs([{"name": "A", "path": a}])
            self.assertIsNone(C.resolve_registered(dirs_a, b))
            self.assertIsNone(C.resolve_registered(dirs_a, os.path.join(a, "sub")))
            self.assertIsNone(C.resolve_registered(dirs_a, os.path.join(a, "..", "b")))

    def test_bridge_rejects_unregistered_and_escape(self):
        with tempfile.TemporaryDirectory() as tmp:
            reg = os.path.join(tmp, "reg")
            other = os.path.join(tmp, "other")
            os.makedirs(reg)
            os.makedirs(other)
            dirs = C.normalize_dirs([{"name": "reg", "path": reg}])
            with self.assertRaises(B.BridgeError) as cm:
                B.run_search(dirs, {"query": "x", "dir": other})
            self.assertEqual(cm.exception.code, "DIR_NOT_REGISTERED")
            with self.assertRaises(B.BridgeError) as cm:
                B.run_search(dirs, {"query": "x", "dir": os.path.join(reg, "..", "other")})
            self.assertEqual(cm.exception.code, "DIR_NOT_REGISTERED")
            with self.assertRaises(B.BridgeError) as cm:
                B.run_search(dirs, {"query": "x"})
            self.assertEqual(cm.exception.code, "NO_TARGET")


class IndexTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name

    def tearDown(self):
        R.invalidate()
        self.tmp.cleanup()

    def test_scan_skips_junk_and_dirs(self):
        write(os.path.join(self.root, "good.md"), "生活费补助每月发放标准与说明" * 4)
        write(os.path.join(self.root, "tiny.txt"), "短")
        write(os.path.join(self.root, ".git", "cfg.md"), "版本控制配置文件内容" * 4)
        write(os.path.join(self.root, "node_modules", "x.md"), "依赖目录里面的说明" * 4)
        write(os.path.join(self.root, ".rag", "memo.md"), "索引目录里面的说明" * 4)
        write(os.path.join(self.root, "big.json"), "x" * (400 * 1024))
        names = [os.path.basename(p) for p, _, _ in R.scan_files(self.root, None)]
        self.assertEqual(names, ["good.md"])

    def test_scan_excludes_builtin_and_user_patterns(self):
        # 开发产物不得进入索引：内置跳过 area 1 / rag_eval / .pylibs，默认跳过 tests/fixtures；
        # 用户规则支持目录名、相对路径和通配符。
        for rel in [
            "good.md",
            "area 1/src.md", "rag_eval/corpus.md", "py/.pylibs/lib.md",
            "tests/fixtures/corpus/fake.md",
            "插件开发区/demo.txt", "work/private/secret.md", "notes/scratch.tmp",
            "docs/keep.md",
        ]:
            write(os.path.join(self.root, *rel.split("/")), "这是用于测试排除规则的足够长的一段文本内容。" * 2)
        names = [os.path.basename(p) for p, _, _ in R.scan_files(self.root, None)]
        self.assertEqual(sorted(names), ["demo.txt", "good.md", "keep.md", "secret.md"])
        names = [os.path.basename(p) for p, _, _ in R.scan_files(
            self.root, None, ["tests/fixtures", "插件开发区", "work/private", "*.tmp"])]
        self.assertEqual(sorted(names), ["good.md", "keep.md"])
        # 显式空列表只关闭默认 tests/fixtures 规则，内置 SKIP_DIRS 仍生效。
        names = [os.path.basename(p) for p, _, _ in R.scan_files(self.root, None, [])]
        self.assertIn("fake.md", names)      # 空的用户规则列表可重新纳入 tests/fixtures
        self.assertIn("secret.md", names)    # 同上：work/private 也不排除
        self.assertNotIn("lib.md", names)    # 但内置 .pylibs / area 1 / rag_eval 始终跳过
        self.assertNotIn("lib.md", names)
        self.assertNotIn("src.md", names)
        self.assertNotIn("corpus.md", names)

    def test_exclusions_are_saved_in_index_meta_and_respected_by_watch(self):
        write(os.path.join(self.root, "keep.md"), "保留的正式文档内容，用于排除规则元数据测试。" * 2)
        write(os.path.join(self.root, "blocked", "secret.md"), "被规则排除的目录内容不应进入索引。" * 2)
        write(os.path.join(self.root, "tests", "fixtures", "fake.md"), "默认排除的测试夹具内容不应进入索引。" * 2)
        rules = ["blocked", "tests/fixtures"]
        with mock.patch.object(R, "embed_many", fake_embed_many):
            self.assertEqual(R.cmd_index(ns(dir=self.root, rebuild=True, exclude=rules)), 0)
            meta = R.load_index(self.root)
            self.assertEqual([f["path"] for f in meta["files"]], ["keep.md"])
            self.assertEqual(meta["exclude"], rules)
            with open(os.path.join(self.root, R.INDEX_DIR, "manifest.json"), encoding="utf-8") as f:
                import json
                self.assertEqual(json.load(f)["exclude"], rules)
            # 新文件也按同一套排除规则由 watcher 增量收录
            write(os.path.join(self.root, "new.md"), "新出现的正式文档应被监听器补建索引。" * 2)
            write(os.path.join(self.root, "blocked", "new-secret.md"), "被排除目录的新文件不应被索引。" * 2)
            dirs = C.normalize_dirs([{"name": "reg", "path": self.root}])
            events = []
            with mock.patch.object(B, "emit", lambda o: events.append(o)), \
                    mock.patch.object(R, "probe_ollama", lambda timeout=2.0: fake_probe()):
                B.run_watch(dirs, interval=1, silence=0, once=True, exclude=rules)
            meta2 = R.load_index(self.root)
            self.assertEqual([f["path"] for f in meta2["files"]], ["keep.md", "new.md"])
            self.assertEqual(meta2["exclude"], rules)

    def test_index_and_search_roundtrip(self):
        docs = {
            "生活费补助.md": "生活费补助每月按时发放，具体金额按学校通知为准。" * 3,
            "入团申请书.md": "入团申请书需要写明入团动机、个人表现与今后决心。" * 3,
            "报销流程.md": "差旅报销流程：先填申请单，再附上票据提交财务。" * 3,
        }
        for name, text in docs.items():
            write(os.path.join(self.root, name), text)
        with mock.patch.object(R, "embed_many", fake_embed_many):
            rc = R.cmd_index(ns(dir=self.root, rebuild=True))
        self.assertEqual(rc, 0)
        meta = R.load_index(self.root)
        self.assertIsNotNone(meta)
        self.assertEqual(len(meta["files"]), 3)
        self.assertGreater(meta["chunks"], 0)
        hits = R.search_detail(meta=meta, query="生活费补助发多少钱", k=5, hybrid=True,
                               query_vec=fake_vec("生活费补助发多少钱"))
        self.assertTrue(hits)
        self.assertEqual(hits[0]["path"], "生活费补助.md")

    def test_corrupt_docx_is_skipped(self):
        write(os.path.join(self.root, "good.md"), "正常的说明文档内容，用来确认索引可以建立。" * 3)
        with open(os.path.join(self.root, "bad.docx"), "wb") as f:
            f.write(b"this is not a zip docx file at all")
        with mock.patch.object(R, "embed_many", fake_embed_many):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                rc = R.cmd_index(ns(dir=self.root, rebuild=True))
        self.assertEqual(rc, 0)
        meta = R.load_index(self.root)
        self.assertEqual([f["path"] for f in meta["files"]], ["good.md"])

    def test_empty_dir_no_index(self):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            rc = R.cmd_index(ns(dir=self.root, rebuild=True))
        self.assertEqual(rc, 1)
        self.assertIsNone(R.load_index(self.root))

    def test_lock_stale_cleanup_and_active_block(self):
        meta_dir = os.path.join(self.root, R.INDEX_DIR)
        os.makedirs(meta_dir)
        marker = os.path.join(meta_dir, ".writing")
        # 死 pid：起一个立刻退出的子进程，复用它的 pid
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        with open(marker, "w", encoding="utf-8") as f:
            f.write(str(dead.pid))
        tmp_file = os.path.join(meta_dir, "index.json.tmp.999")
        with open(tmp_file, "w", encoding="utf-8") as f:
            f.write("{}")
        got, holder = R.acquire_writing_lock(meta_dir)
        self.assertIsNotNone(got)
        self.assertIsNone(holder)
        self.assertFalse(os.path.exists(tmp_file))
        R.release_writing_lock(got)
        self.assertFalse(os.path.exists(got))

        alive = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            with open(marker, "w", encoding="utf-8") as f:
                f.write(str(alive.pid))
            got2, holder2 = R.acquire_writing_lock(meta_dir)
            self.assertIsNone(got2)
            self.assertEqual(holder2, alive.pid)
        finally:
            alive.terminate()
            alive.wait()
            with contextlib.suppress(OSError):
                os.remove(marker)

    def test_run_search_unindexed_dir(self):
        dirs = C.normalize_dirs([{"name": "reg", "path": self.root}])
        out = B.run_search(dirs, {"query": "生活费", "dir": self.root})
        self.assertTrue(out["ok"])
        self.assertFalse(out["indexed"])
        self.assertEqual(out["count"], 0)

    def test_watch_builds_missing_index(self):
        write(os.path.join(self.root, "new.md"), "新登记的目录里面的文档会自动补建索引。" * 3)
        dirs = C.normalize_dirs([{"name": "new", "path": self.root}])
        events = []
        with mock.patch.object(B, "emit", lambda o: events.append(o)), \
                mock.patch.object(R, "probe_ollama", lambda timeout=2.0: fake_probe()), \
                mock.patch.object(R, "embed_many", fake_embed_many):
            B.run_watch(dirs, interval=1, silence=0, once=True)
        kinds = [e.get("event") for e in events]
        self.assertIn("pending", kinds)
        self.assertIn("reindex", kinds)
        self.assertIsNotNone(R.load_index(self.root))

    def test_watch_triggers_when_silence_longer_than_interval(self):
        # 回归：silence > interval 时，同一组变更不能每轮重置计时。
        # 第一轮进入 pending；第二轮（1s 后）已过 0.5s 静默期，必须真正重建。
        write(os.path.join(self.root, "new.md"), "静默计时回归测试文档内容，必须自动补建索引。" * 3)
        dirs = C.normalize_dirs([{"name": "new", "path": self.root}])
        events = []
        with mock.patch.object(B, "emit", lambda o: events.append(o)), \
                mock.patch.object(R, "probe_ollama", lambda timeout=2.0: fake_probe()), \
                mock.patch.object(R, "embed_many", fake_embed_many):
            B.run_watch(dirs, interval=1, silence=0.5, once=False, max_rounds=2)
        kinds = [e.get("event") for e in events]
        self.assertIn("pending", kinds)
        self.assertIn("reindex-start", kinds)
        self.assertIn("reindex", kinds)
        self.assertIsNotNone(R.load_index(self.root))

    def test_watch_skips_unchanged_unparseable_files(self):
        # 回归：扫描到但无法解析/为空的文件必须记录指纹，否则每轮都算 added，
        # 静默期一过就会无限重建同一索引（Desktop 曾被重建循环吃掉十几% CPU）。
        write(os.path.join(self.root, "good.md"), "可解析的文档会正常进入索引。" * 5)
        with open(os.path.join(self.root, "broken.docx"), "wb") as f:
            f.write(b"not a valid docx " * 5)
        with mock.patch.object(R, "embed_many", fake_embed_many):
            self.assertEqual(R.cmd_index(ns(dir=self.root, rebuild=True)), 0)
        meta = R.load_index(self.root)
        self.assertEqual([f["path"] for f in meta["files"]], ["good.md"])
        with open(R.manifest_path(self.root), "r", encoding="utf-8") as f:
            import json
            manifest = json.load(f)
        self.assertEqual([f["path"] for f in manifest["skipped"]], ["broken.docx"])
        diff = B.diff_against_index(self.root)
        self.assertEqual((diff["added"], diff["changed"], diff["removed"]), ([], [], []))
        events = []
        dirs = C.normalize_dirs([{"name": "reg", "path": self.root}])
        with mock.patch.object(B, "emit", lambda o: events.append(o)), \
                mock.patch.object(R, "probe_ollama", lambda timeout=2.0: fake_probe()):
            B.run_watch(dirs, interval=1, silence=0, once=True)
        self.assertNotIn("reindex-start", [e.get("event") for e in events])

    def test_watch_all_unparseable_dir_does_not_loop(self):
        # 边角回归：新目录里只有坏文件、没有成功解析文件，也不得反复重建。
        with open(os.path.join(self.root, "only-bad.docx"), "wb") as f:
            f.write(b"not a valid docx " * 5)
        self.assertEqual(R.cmd_index(ns(dir=self.root, rebuild=True)), 1)
        self.assertIsNone(R.load_index(self.root))
        import json
        with open(R.manifest_path(self.root), "r", encoding="utf-8") as f:
            manifest = json.load(f)
        self.assertTrue(manifest.get("no_index"))
        self.assertEqual([f["path"] for f in manifest["skipped"]], ["only-bad.docx"])
        diff = B.diff_against_index(self.root)
        self.assertEqual((diff["added"], diff["changed"], diff["removed"]), ([], [], []))
        events = []
        dirs = C.normalize_dirs([{"name": "reg", "path": self.root}])
        with mock.patch.object(B, "emit", lambda o: events.append(o)), \
                mock.patch.object(R, "probe_ollama", lambda timeout=2.0: fake_probe()), \
                mock.patch.object(R, "embed_many", fake_embed_many):
            B.run_watch(dirs, interval=1, silence=0, once=True)
        kinds = [e.get("event") for e in events]
        self.assertNotIn("pending", kinds)
        self.assertNotIn("reindex-start", kinds)
        self.assertNotIn("reindex", kinds)

    def test_watch_removing_last_good_file_keeps_skipped_fingerprint(self):
        # 边角回归：已有索引的目录删掉最后一个可解析文件后只剩坏文件，
        # 空索引分支也必须保留 skipped 指纹，watcher 不再触发下一轮重建。
        write(os.path.join(self.root, "good.md"), "可解析文档。" * 10)
        with open(os.path.join(self.root, "bad.docx"), "wb") as f:
            f.write(b"not a valid docx " * 5)
        with mock.patch.object(R, "embed_many", fake_embed_many):
            self.assertEqual(R.cmd_index(ns(dir=self.root, rebuild=True)), 0)
        os.remove(os.path.join(self.root, "good.md"))
        self.assertEqual(R.cmd_index(ns(dir=self.root, rebuild=False)), 0)
        meta = R.load_index(self.root)
        self.assertEqual(meta["files"], [])
        self.assertEqual(meta["chunks"], 0)
        import json
        with open(R.manifest_path(self.root), "r", encoding="utf-8") as f:
            manifest = json.load(f)
        self.assertEqual([f["path"] for f in manifest["skipped"]], ["bad.docx"])
        diff = B.diff_against_index(self.root)
        self.assertEqual((diff["added"], diff["changed"], diff["removed"]), ([], [], []))

    def test_embed_failure_keeps_existing_index(self):
        write(os.path.join(self.root, "keep.md"), "已有索引必须在嵌入失败时保持完整可读。" * 3)
        with mock.patch.object(R, "embed_many", fake_embed_many):
            self.assertEqual(R.cmd_index(ns(dir=self.root, rebuild=True)), 0)
        before = R.load_index(self.root)
        self.assertEqual([f["path"] for f in before["files"]], ["keep.md"])
        write(os.path.join(self.root, "new.md"), "新文件触发重建，但嵌入服务中途不可用。" * 3)

        def fail(_texts):
            raise R.EmbedUnavailable("Ollama 中途停止")

        with mock.patch.object(R, "embed_many", fail):
            with self.assertRaises(R.EmbedUnavailable):
                R.cmd_index(ns(dir=self.root, rebuild=True))
        after = R.load_index(self.root)
        self.assertIsNotNone(after)
        self.assertEqual([f["path"] for f in after["files"]], ["keep.md"])
        self.assertEqual(after["chunks"], before["chunks"])
        hits = R.search_detail(meta=after, query="保持完整", k=3, hybrid=True,
                               query_vec=fake_vec("保持完整"))
        self.assertTrue(hits)


class BridgeCliTests(unittest.TestCase):
    def test_exclude_rules_from_cli_or_settings(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = os.path.join(tmp, "settings.json")
            with open(settings, "w", encoding="utf-8") as f:
                f.write('{"dirs":[],"exclude":["插件开发区","work/private"]}')
            got = B.load_exclude_for_cli(argparse.Namespace(exclude=None, dirs=None, settings=settings))
            self.assertEqual(got, ["插件开发区", "work/private"])
            got = B.load_exclude_for_cli(argparse.Namespace(exclude='["x", "y/z"]', dirs=None, settings=settings))
            self.assertEqual(got, ["x", "y/z"])
            got = B.load_exclude_for_cli(argparse.Namespace(exclude=None, dirs="[]", settings=settings))
            self.assertEqual(got, ["tests/fixtures"])

    def test_load_settings_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            settings = os.path.join(tmp, "settings.json")
            with open(settings, "w", encoding="utf-8") as f:
                f.write('{"dirs":[{"name":"示例","path":' + repr(tmp).replace("'", '"') + '}],'
                        '"watch":{"enabled":true,"intervalSec":15}}')
            dirs = B.load_dirs_for_cli(argparse.Namespace(dirs=None, settings=settings))
            self.assertEqual(len(dirs), 1)
            self.assertEqual(dirs[0]["name"], "示例")
            with mock.patch.object(R, "probe_ollama", lambda timeout=2.0: fake_probe()):
                out = B.run_status(dirs, {}, timeout=0.2)
            self.assertTrue(out["ok"])
            self.assertEqual(out["index_count"], 1)
            self.assertFalse(out["indexes"][0]["indexed"])

    def test_ensure_embed_missing_model(self):
        with mock.patch.object(R, "probe_ollama",
                               lambda timeout=2.0: fake_probe(model_present=False, available=True)):
            with self.assertRaises(B.BridgeError) as cm:
                B.ensure_embed()
            self.assertEqual(cm.exception.code, "EMBED_UNAVAILABLE")
            self.assertIn("ollama pull", str(cm.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)
