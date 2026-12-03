# -*- coding: utf-8 -*-
"""UI 与测试共用的核心(不含 streamlit): 构造 QueryAgent + 单问处理(含追问上下文合并)。

券商库口径从 demo/enterprise_biz.json 同源注入(与演示层、评测 harness 共用同一份),
遵守铁律 2: 券商语义不硬编码进 text2sql.py; 应用层也不反向依赖评测目录。
"""
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "text2sql_demo"))

import text2sql  # noqa: E402

DB = str(ROOT / "Agentic智能问数在客户营销场景的应用数据集" / "enterprise.db")
BIZ_FILE = ROOT / "demo" / "enterprise_biz.json"
MAX_CLARIFY_ROUNDS = 3


def load_biz() -> dict:
    """读取唯一权威口径配置(demo/enterprise_biz.json)。"""
    with BIZ_FILE.open(encoding="utf-8") as f:
        return json.load(f)


_BIZ = load_biz()

# 向后兼容的模块级常量(与评测 harness 同名同源, 供 app.py 等旧调用方直接引用)。
# 注意: 只从 JSON 派生, 绝不重新依赖评测目录。
ENTERPRISE_BIZ = _BIZ["biz_context"]
SQL_HINTS = _BIZ["sql_hints"]
CALIBER_ASSERTIONS = _BIZ.get("caliber_assertions") or []
SENSITIVE_COLUMNS = _BIZ["sensitive_columns"]
ENTITIES = _BIZ["entities"]


def build_agent() -> text2sql.QueryAgent:
    """构造企业库 Agent: 库=enterprise.db(只读), 语义=biz_context + sql_hints 注入。"""
    return text2sql.QueryAgent(DB, text2sql.load_api_key(), verbose=False,
                               biz_context=ENTERPRISE_BIZ, sql_hints=SQL_HINTS,
                               caliber_assertions=CALIBER_ASSERTIONS,
                               sensitive_columns=SENSITIVE_COLUMNS, entities=ENTITIES)


def answer(agent: text2sql.QueryAgent, question: str, pending: dict | None = None,
           context: dict | None = None) -> dict:
    """处理一轮提问, 返回 UI 可直接渲染的结构。

    pending: 上一轮追问上下文 {"question": 累计问题, "rounds": 已追问轮数}
    返回: {"kind": "ok"|"clarify"|"reject"|"error", "text": str, "payload": dict}
    """
    if pending:
        q = f"{pending['question']}\n[补充信息] {question}"
        rounds = pending["rounds"] + 1
    else:
        # 统一走引擎的通用拼接; app_core 原有触发条件是"上一轮 SQL 存在"。
        q = text2sql.format_followup_question(question, context, require_key="sql")
        rounds = 0
    clarify = rounds < MAX_CLARIFY_ROUNDS
    t0 = time.time()
    ans = agent.run(q, clarify=clarify)
    elapsed = round(time.time() - t0, 1)

    if ans.needs_clarification:
        return {"kind": "clarify",
                "text": "需要补充信息才能继续: " + "、".join(ans.needs_clarification),
                "payload": {"question": q, "rounds": rounds, "elapsed_s": elapsed}}
    if not ans.answerable:
        return {"kind": "reject", "text": f"[拒绝回答] {ans.reject_reason}",
                "payload": {"elapsed_s": elapsed}}
    if ans.error:
        return {"kind": "error", "text": f"[失败] {ans.error}",
                "payload": {"elapsed_s": elapsed}}
    return {"kind": "ok",
            "text": ans.explanation or "(无结论)",
            "payload": {"sql": ans.sql, "headers": ans.headers, "rows": ans.rows,
                        "truncated": ans.truncated, "trace": ans.trace.render(),
                        "intent": getattr(ans, "intent", ""),
                        "entities": list(getattr(ans, "entities", []) or []),
                        "query_plan": getattr(ans, "query_plan", {}) or {},
                        "decomposed": bool(getattr(ans, "decomposed", False)),
                        "sub_answers": list(getattr(ans, "sub_answers", []) or []),
                        "entities_covered": bool(getattr(ans, "entities_covered", False)),
                        "elapsed_s": elapsed}}
