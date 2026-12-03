# -*- coding: utf-8 -*-
"""数据库只读访问、SQL 安全校验与追问上下文拼接(纯标准库, 不 import text2sql)。

拆分自 text2sql.py; 由 text2sql.py 原名重导出, 外部 text2sql.xxx 用法不变。
"""
import re
import sqlite3
import time


# ================= 数据库与安全 =================
def build_schema(db_path: str, sample_rows: int = 0,
                 sensitive_columns: list | None = None,
                 tables: list | None = None,
                 sensitive_mask: str = "***") -> str:
    """从 sqlite_master 提取表结构; sample_rows>0 时每表附 N 行样例数据(默认 0, 真实数据场景安全)。

    M9 合规整改(2026-10-10): 默认改为 0 —— 不把任何真实数据行拼进 schema 文本, 也不发往外部 LLM。
    评测 runner 与早期 demo 通过显式 sample_rows=2 锁住既有口径(详见 benchmark/run_eval.py)。
    privacy: sample_rows=0 时 sensitive_columns 仍生效(若 sample_rows>0 也不发送真实值, 一律 *** 占位)。
    隐私: sensitive_columns 中的列(库内真实列名, 由调用方注入)样例行一律以 *** 占位,
          这些列的真实值绝不进入 schema, 也就不会发往外部 LLM。
    """
    sensitive = {str(c).strip().lower() for c in (sensitive_columns or []) if str(c).strip()}
    want = {str(t).strip().lower() for t in (tables or []) if str(t).strip()} or None
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        parts = []
        objects = conn.execute(
            "SELECT type, name, sql FROM sqlite_master "
            "WHERE type IN ('table','view') AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        sample_n = max(0, int(sample_rows))
        for ttype, name, ddl in objects:
            if want is not None and str(name).lower() not in want:
                continue
            if ddl:
                parts.append(f"-- {ttype}: {name}\n{ddl};")
            if sample_n <= 0:  # 关闭样例数据出境
                continue
            try:
                quoted_name = name.replace('"', '""')
                sample_cur = conn.execute(f'SELECT * FROM "{quoted_name}" LIMIT {sample_n}')
                rows = sample_cur.fetchall()
                col_names = [d[0] for d in (sample_cur.description or ())]
                for r in rows:
                    vals = []
                    for col, v in zip(col_names, r):
                        if col.lower() in sensitive:
                            vals.append(repr(sensitive_mask))  # 受限字段: 样例值不外发
                        elif v is None:
                            vals.append("NULL")
                        else:
                            vals.append(repr(str(v)[:24]))
                    parts.append(f"-- 样例: ({', '.join(vals)})")
            except sqlite3.Error:
                pass
        return "\n\n".join(parts)
    finally:
        conn.close()

def get_table_meta(db_path: str) -> dict:
    """返回 {表名: [列名, ...]} 用于程序化字段校验。"""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        tables = [r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        meta = {}
        for t in tables:
            quoted = t.replace('"', '""')
            meta[t] = [r[1] for r in conn.execute(f'PRAGMA table_info("{quoted}")')]
        return meta
    finally:
        conn.close()

def strip_comments(sql: str) -> str:
    """剥离字符串字面量之外的 -- 行注释与 /* ... */ 块注释(保留换行)。"""
    out, i, n, in_str = [], 0, len(sql), False
    while i < n:
        c = sql[i]
        if in_str:
            out.append(c)
            if c == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    out.append(sql[i + 1])
                    i += 2
                    continue
                in_str = False
            i += 1
            continue
        if c == "'":
            in_str = True
            out.append(c)
            i += 1
            continue
        if c == "-" and i + 1 < n and sql[i + 1] == "-":
            out.append(" ")
            i += 2
            while i < n and sql[i] not in "\r\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and sql[i + 1] == "*":
            out.append(" ")
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                if sql[i] in "\r\n":
                    out.append(sql[i])
                i += 1
            i = min(n, i + 2)
            continue
        out.append(c)
        i += 1
    return "".join(out)

def split_statements(sql: str) -> list[str]:
    """按分号切分语句, 忽略单引号字符串字面量内的分号(含 '' 转义)。"""
    stmts, cur, in_str = [], [], False
    i = 0
    while i < len(sql):
        c = sql[i]
        if in_str:
            cur.append(c)
            if c == "'":
                if i + 1 < len(sql) and sql[i + 1] == "'":
                    cur.append(sql[i + 1])
                    i += 1
                else:
                    in_str = False
        else:
            if c == "'":
                in_str = True
                cur.append(c)
            elif c == ";":
                stmts.append("".join(cur))
                cur = []
            else:
                cur.append(c)
        i += 1
    stmts.append("".join(cur))
    return [s.strip() for s in stmts if s.strip()]


def _mask_string_literals(sql: str) -> str:
    """把 '...' 字符串字面量替换为占位, 便于做语法结构扫描。"""
    out, i, n = [], 0, len(sql)
    while i < n:
        c = sql[i]
        if c == "'":
            out.append("'x'")
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _column_ref_re(column: str):
    """匹配 SQL 中的列引用(前后不再是标识符字符), 用于受限字段的语句级拦截。"""
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(column)}(?![A-Za-z0-9_])", re.I)


def _with_main_verb(sql: str):
    """识别 WITH 语句的主语句动词(SELECT/DELETE/UPDATE/INSERT/REPLACE/VALUES)。

    SQLite 允许 WITH 前置 DML(如 `WITH x AS (...) DELETE FROM t`),
    仅凭前缀校验会放行写语句, 这里必须解析出 CTE 之后真正的主语句动词。
    返回动词大写; 无法解析返回 None(调用方应保守拒绝)。
    """
    s = _mask_string_literals(sql)
    m = re.match(r"^\s*WITH\b", s, re.I)
    if not m:
        return None
    s = s[m.end():]
    s = re.sub(r"^\s*RECURSIVE\b", "", s, count=1, flags=re.I)
    verbs = {"SELECT", "DELETE", "UPDATE", "INSERT", "REPLACE", "VALUES"}
    i, n, depth = 0, len(s), 0
    while i < n:
        c = s[i]
        if c == "(":
            depth += 1
            i += 1
            continue
        if c == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0 and (c.isalpha() or c == "_"):
            j = i
            while j < n and (s[j].isalnum() or s[j] == "_"):
                j += 1
            tok = s[i:j].upper()
            k = j
            while k < n and s[k].isspace():
                k += 1
            # 情况1: `cte_name AS (select)` -> CTE 定义, 跳过 AS 后的括号块
            m_as = re.match(r"AS\s*\(", s[k:], re.I)
            if m_as:
                d, k2 = 1, k + m_as.end()
                while k2 < n and d > 0:
                    if s[k2] == "(":
                        d += 1
                    elif s[k2] == ")":
                        d -= 1
                    k2 += 1
                i = k2
                continue
            # 情况2: `cte_name (col1, col2) AS (select)` -> 先跳列名括号, 再确认 AS(
            if s[k] == "(":
                d, k2 = 1, k + 1
                while k2 < n and d > 0:
                    if s[k2] == "(":
                        d += 1
                    elif s[k2] == ")":
                        d -= 1
                    k2 += 1
                while k2 < n and s[k2].isspace():
                    k2 += 1
                if re.match(r"AS\s*\(", s[k2:], re.I):
                    i = k2
                    continue
            # 其他顶层 token: 主语句动词
            if tok in verbs:
                return tok
            i = j
            continue
        i += 1
    return None


def validate_sql(sql: str) -> str:
    """校验并规整 SQL: 只允许单条只读语句。返回清理后的 SQL。"""
    cleaned = strip_comments(sql).strip()
    if not cleaned:
        raise ValueError("LLM 返回空内容")
    stmts = split_statements(cleaned)
    if len(stmts) > 1:
        raise ValueError(f"多语句输入被拒绝(共 {len(stmts)} 条)")
    first_stmt = stmts[0]
    if not re.match(r"^(SELECT|WITH|EXPLAIN)\b", first_stmt, re.I):
        raise ValueError(f"非只读语句被拒绝: {first_stmt[:60]!r}")
    # WITH 可前置 DML, 必须确认主语句是只读的
    if re.match(r"^WITH\b", first_stmt, re.I):
        verb = _with_main_verb(first_stmt)
        if verb is None:
            raise ValueError("无法确认 WITH 语句的主操作类型, 保守拒绝")
        if verb not in ("SELECT", "VALUES"):
            raise ValueError(f"WITH 后接非只读主语句被拒绝: {verb}")
    return first_stmt


def run_query(db_path: str, sql: str, max_rows: int = 100,
              timeout_s: float | None = 15.0):
    """在只读连接上执行 SQL, 返回 (列名, 行列表, 是否截断)。

    max_rows: 结果行上限(默认 100, 兼容原无参调用); truncated 表示是否被截断。
    timeout_s: >0 时启用 SQLite 进度回调熔断; None/<=0 表示不限时(兼容旧行为)。
    """
    limit = max(1, int(max_rows))
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    deadline = None
    if timeout_s is not None and float(timeout_s) > 0:
        deadline = time.monotonic() + float(timeout_s)

    def _on_progress() -> int:
        return 1 if deadline is not None and time.monotonic() > deadline else 0

    try:
        conn.execute("PRAGMA query_only=ON")
        if deadline is not None:
            conn.set_progress_handler(_on_progress, 10000)
        try:
            cur = conn.execute(sql)
            if cur.description is None:
                raise ValueError("语句不产生查询结果")
            headers = [d[0] for d in cur.description]
            rows = cur.fetchmany(limit + 1)
        except sqlite3.Error as e:
            if "interrupt" in str(e).lower():
                # 超时统一转成可读 ValueError: 与其它执行错误一样进入一次自动修复;
                # 若仍超时, run() 会以可读的 Answer.error 返回(不把 "interrupted" 原文暴露给用户)。
                raise ValueError(f"SQL 查询超时(超过 {float(timeout_s):g} 秒), 已中断") from e
            raise
        truncated = len(rows) > limit
        return headers, rows[:limit], truncated
    finally:
        try:
            conn.set_progress_handler(None, 0)
        except sqlite3.Error:
            pass
        conn.close()


def format_followup_question(question: str, context: dict | None,
                             require_key: str | None = None) -> str:
    """把上一轮上下文拼进本轮问题(纯通用机制, 不含任何业务语义)。

    context 为非空 dict 且含 question/sql 之一时, 按固定格式拼接; 否则原样返回。
    require_key 可指定额外的触发条件(该键必须为真值), 用于保留各调用方原有行为:
    demo/server.py 传 "question", text2sql_demo/app_core.py 传 "sql"。
    """
    if not isinstance(context, dict) or not context:
        return question
    if require_key is not None:
        if not context.get(require_key):
            return question
    elif not (context.get("question") or context.get("sql")):
        return question
    return ("【上一轮问题】" + str(context.get("question") or "") + "\n"
            + "【上一轮 SQL】" + str(context.get("sql") or "") + "\n"
            + "【上一轮结论】" + str(context.get("explanation") or "") + "\n"
            + "【本轮】" + question)
