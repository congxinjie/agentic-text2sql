# -*- coding: utf-8 -*-
"""Schema Linking 检索器(纯标准库, 零依赖, 类 RAG)。

把"表/列 + biz_context 中文片段"切成语料, 用 BM25 + 中文 bigram 召回与问题最相关的表,
供引擎只注入 top-k 表结构(而不是全库 schema)。零第三方依赖。
"""
import math
import re

_WORD = re.compile(r"[A-Za-z_][A-Za-z0-9_]*|[0-9]+")
_CJK = re.compile(r"[\u4e00-\u9fff]+")


def tokens(text):
    """英文/列名按词切分, 中文按字符 bigram 切分(免分词)。"""
    text = str(text or "").lower()
    out = [w.lower() for w in _WORD.findall(text)]
    for seg in _CJK.findall(text):
        if len(seg) == 1:
            out.append(seg)
        else:
            for i in range(len(seg) - 1):
                out.append(seg[i:i + 2])
    return out


def _col_in_text(col, text) -> bool:
    """列名按标识符词边界匹配, 避免短列名(如 id)误命中 valid/provider 这类单词内部。"""
    return re.search(rf"(?<![A-Za-z0-9_]){re.escape(str(col))}(?![A-Za-z0-9_])",
                     str(text), re.I) is not None


class SchemaIndex:
    def __init__(self, meta, biz_context="", extra_docs=None):
        self.meta = {str(t).lower(): list(cols) for t, cols in (meta or {}).items()}
        _cnt = {}
        for _cols in self.meta.values():
            for _c in _cols:
                _cnt[_c] = _cnt.get(_c, 0) + 1
        _n = max(1, len(self.meta))
        self.generic_cols = {c for c, n in _cnt.items() if n >= max(3, _n // 2)}
        self.docs = []
        self._add_table_docs()
        self._add_context_docs(biz_context or "")
        for d in (extra_docs or []):
            self._add_doc(d.get("text", ""), d.get("tables") or [], d.get("cols") or [])
        self._adj = self._build_adjacency(biz_context or "")
        self._build()

    def _add_doc(self, text, tables, cols):
        self.docs.append({"text": str(text), "tables": set(tables), "cols": set(cols)})

    def _add_table_docs(self):
        for t, cols in self.meta.items():
            self._add_doc("表 " + t + " " + " ".join(cols), [t], cols)

    def _add_context_docs(self, ctx):
        for part in re.split(r"[\n;。；]+", ctx):
            part = part.strip()
            if not part:
                continue
            low = part.lower()
            tabs, cols = [], []
            for t, cs in self.meta.items():
                hit = [c for c in cs if c not in self.generic_cols and _col_in_text(c, low)]
                if t in low or hit:
                    tabs.append(t)
                    cols.extend(hit)
            self._add_doc(part, tabs, cols)

    @staticmethod
    def _link(adj, a, b, weight):
        if a == b:
            return
        adj.setdefault(a, {})
        adj.setdefault(b, {})
        adj[a][b] = adj[a].get(b, 0) + weight
        adj[b][a] = adj[b].get(a, 0) + weight

    def _build_adjacency(self, ctx):
        """构建表间无向邻接: 共享非通用列(尤其 *_id/*_cd) + biz_context 同段共现。"""
        adj = {}
        names = list(self.meta)
        for i, t1 in enumerate(names):
            s1 = set(self.meta[t1])
            for t2 in names[i + 1:]:
                shared = [c for c in s1 & set(self.meta[t2]) if c not in self.generic_cols]
                if not shared:
                    continue
                weight = 0
                for c in shared:
                    lc = str(c).lower()
                    weight += 3 if lc.endswith(("_id", "_cd")) else 1
                self._link(adj, t1, t2, weight)
        for part in re.split(r"[\n;。；]+", ctx):
            part = part.strip()
            if not part:
                continue
            present = []
            for t, cs in self.meta.items():
                if (re.search(rf"(?<![A-Za-z0-9_]){re.escape(t)}(?![A-Za-z0-9_])", part, re.I)
                        or any(c not in self.generic_cols and _col_in_text(c, part) for c in cs)):
                    present.append(t)
            for i, t1 in enumerate(present):
                for t2 in present[i + 1:]:
                    self._link(adj, t1, t2, 1)
        return adj

    def neighbors(self, tables, limit=2):
        """返回已召回表的 1-hop 关联表(不含输入表, 按关联度/表名稳定排序, 最多 limit 张)。"""
        try:
            cap = max(0, int(limit))
        except (TypeError, ValueError):
            cap = 0
        base = []
        for t in (tables or []):
            key = str(t).lower()
            if key in self.meta and key not in base:
                base.append(key)
        if not base or cap == 0:
            return []
        scores = {}
        for t in base:
            for nb, w in self._adj.get(t, {}).items():
                if nb not in base:
                    scores[nb] = scores.get(nb, 0) + w
        return [t for t, _w in sorted(scores.items(), key=lambda kv: (-kv[1], kv[0]))[:cap]]

    def _build(self):
        self.df = {}
        self.doc_tf = []
        for d in self.docs:
            tf = {}
            for tok in tokens(d["text"]):
                tf[tok] = tf.get(tok, 0) + 1
                self.df[tok] = self.df.get(tok, 0) + 1
            self.doc_tf.append(tf)
        total = sum(sum(tf.values()) for tf in self.doc_tf)
        self.avg_len = total / max(1, len(self.doc_tf))

    def score(self, question):
        qt = tokens(question)
        if not qt:
            return {}
        n = len(self.docs)
        k1, b = 1.5, 0.75
        scores = []
        for i, tf in enumerate(self.doc_tf):
            dl = sum(tf.values()) or 1
            s = 0.0
            for tok in qt:
                f = tf.get(tok, 0)
                if not f:
                    continue
                df = self.df.get(tok, 0) or 1
                idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
                s += idf * (f * (k1 + 1)) / (f + k1 * (1 - b + b * dl / self.avg_len))
            if s > 0:
                scores.append((s, i))
        table_score = {}
        for s, i in scores:
            for t in self.docs[i]["tables"]:
                table_score[t] = table_score.get(t, 0.0) + s
        lowq = question.lower()
        for t, cs in self.meta.items():
            if t in lowq:
                table_score[t] = table_score.get(t, 0.0) + 100.0
            elif any(c not in self.generic_cols and _col_in_text(c, lowq) for c in cs):
                table_score[t] = table_score.get(t, 0.0) + 30.0
        return table_score

    def select(self, question, top_k=6):
        ts = self.score(question)
        if not ts:
            return []
        return [t for t, _ in sorted(ts.items(), key=lambda kv: (-kv[1], kv[0]))[:top_k]]
