# -*- coding: utf-8 -*-
"""CLI 展示函数(纯标准库, 不 import text2sql): 宽度/表格/单问结果打印。

由 text2sql.py 原名重导出; print_answer 的 max_rows 由调用方传入(默认 100)。
"""
import unicodedata


def disp_width(s):
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
               for ch in str(s))


def pad(s, width):
    return str(s) + " " * max(0, width - disp_width(s))


def print_table(rows, headers):
    if not rows:
        print("(无结果)")
        return
    trunc = lambda v: (str(v)[:30] + "…") if len(str(v)) > 30 else str(v)
    rows = [[trunc(v) for v in r] for r in rows]
    widths = [max(disp_width(h), *(disp_width(r[i]) for r in rows))
              for i, h in enumerate(headers)]
    fmt = lambda row: "  ".join(pad(v, widths[i]) for i, v in enumerate(row))
    print(fmt(headers))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print(fmt(r))
    print(f"共 {len(rows)} 行")


def print_answer(ans, max_rows: int = 100):
    print("\n" + "=" * 64)
    print(f"问题: {ans.question}")
    if getattr(ans, "intent", ""):
        print(f"[意图] {ans.intent}")
    if getattr(ans, "decomposed", False):
        _subs = " | ".join(str(s.get("question") or "") for s in (ans.sub_answers or []))
        print("[任务分解] 子问题: " + _subs)
    if not ans.answerable:
        print(f"[拒绝回答] {ans.reject_reason}")
        print(ans.trace.render())
        return
    if ans.needs_clarification:
        print("[需要追问] 以下信息不明确, 请在交互模式下补充:")
        for m in ans.needs_clarification:
            print(f"  - {m}")
        print(ans.trace.render())
        return
    if ans.error:
        print(f"[失败] {ans.error}")
        if ans.rows:
            print("\n[已获取的查询结果]")
            print_table(ans.rows, ans.headers)
        print(ans.trace.render())
        return
    print(f"\n[SQL]\n{ans.sql}\n")
    print("[查询结果]")
    print_table(ans.rows, ans.headers)
    _qp = getattr(ans, "query_plan", {}) or {}
    if _qp:
        print("[执行计划] 全表扫描 " + str(_qp.get("n_full_scan", 0)) + " · 索引扫描 " + str(_qp.get("n_index_scan", 0)) + " · 索引搜索 " + str(_qp.get("n_search", 0)))
    if ans.truncated:
        print(f"(结果超过 {max_rows} 行, 仅显示前 {max_rows} 行)")
    if ans.entities:
        _zh = {"explicit": "问题直指", "implied": "计划隐含"}
        print("\n[实体] " + "; ".join(
            f"{e.get('name')}({_zh.get(e.get('source'), e.get('source'))}, "
            f"{e.get('table')}.{e.get('key')}, {e.get('evidence')})" for e in ans.entities))
    if ans.explanation:
        print(f"\n[结论]\n{ans.explanation}")
    print(ans.trace.render())
