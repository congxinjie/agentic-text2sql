#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""M11 工程化 CI 自动校验 —— 纯标准库, 零第三方依赖, 零真实 LLM 调用。

用法(在仓库任意目录下都能跑, 所有路径按本文件位置解析, 不依赖 cwd):
    python3 ci_check.py                      # 跑全部 16 项检查, 逐项打印 OK/FAIL
    python3 ci_check.py --only deps          # 只跑某一项(CI 里每步只跑一项, 便于定位)
    python3 ci_check.py --only deps,judge    # 跑多指定项
    python3 ci_check.py --list               # 列出检查项 id
    python3 ci_check.py --print-judge-hash   # 打印判定器区域 sha256(维护冻结常量时用)

退出码: 全部通过 = 0; 任一 FAIL = 1。

16 项检查与 M11 工作流步骤一一对应:
    1 syntax       语法编译            所有 *.py 逐个 compile()
    2 deps         导入与无第三方包断言  加载引擎与演示层后 sys.modules 只多出标准库
    3 decouple     引擎解耦断言        引擎/演示层不出现券商域词(词表 + enterprise_biz.json 抽取)
    4 judge        判定器冻结断言      run_eval.py 的 judge→pct 区间 sha256 必须等于冻结常量
    5 secret       密钥泄露防线        全仓库文本文件 grep sk-[A-Za-z0-9]{20,}(排除未入库的 .env.local)
    6 synth-smoke  合成库端到端冒烟     sqlite3 现场建 3 张小表 + 桩 LLM 驱动引擎走完整链路
    7 sse          SSE 接口契约冒烟      用合成库起 demo/server.py, 断言 /api/health 200、GET/POST 流式阶段与 done 事件、chunked 终止块
    8 privacy      受限字段屏蔽断言      合成库 + 注入敏感列: 样例不外发/SQL 直引与别名拦截/受限表禁止 SELECT *(含 CTE)/结果掩码, 并含正负对照
    9 entities     实体识别与校验断言    注入实体词表: 识别与五项校验通过; 四个负对照(错表/错列/假 explicit/漏识别)均变红
    10 sql-ast      SQL 编译器前端断言    词法+语句结构 AST: 金标全可解析; 错表/错列/WITH 后写语句负对照均被拦; UNION 分支/嵌套子查询合并校验; 修复链路补 AST
    11 query-plan   查询计划与索引断言    EXPLAIN QUERY PLAN: 全表扫描/索引搜索/覆盖索引分类 + 引擎接入 + 负对照
    12 schema-rag   RAG schema linking 召回断言  BM25+中文 bigram: 承载表召回/表名直投/top-k/无信号负对照 + 中文分词 + 列名词边界 + 1-hop 邻居
    13 decompose    任务分解(agentic 多步)断言  桩 LLM: 2 子问题各自执行 + 合成; 单维度分组不误触发; 自定义 adapter 可用; 子问题失败回退单轮(负对照)
    14 ui           交互层断言           图表 SVG(含单列负对照)/CSV 导出 + 前端 POST 流式/新话题钩子 + 访问日志脱敏 + Streamlit 图表/下载
    15 concurrency  多线程并发隔离断言  同一 QueryAgent 双线程 run: trace/SQL/on_stage 互不串扰; 总耗时 < 0.35s(未被全局锁串行化)
    16 db-adapter   数据库适配层断言    默认 SQLite 委托原实现; max_rows 透传; SQLite 超时熔断; 方言提示; AdapterQueryError 触发自修复(非 SQLite); RAG 按表 schema 经 adapter; 非 SQLite 串拒绝

为什么这些能进 CI: 它们都不需要 enterprise.db(大表不入库)、不需要 API 密钥、不需要联网。
评测(run_eval.py)与边界用例(run_edge_cases.py)刻意不在 CI 内 —— 见 README 的"CI / 自动校验"一节。
"""

import argparse
import hashlib
import http.client
import importlib.util
import json
import re
import socket
import sqlite3
import sys
import tempfile
import threading
import time
import traceback
from pathlib import Path
from urllib.parse import quote

# ---------------- 运行环境守卫 ----------------
# 本文件与引擎都用到 PEP 604 注解(如 str | None), 需要 Python 3.10+。
if sys.version_info < (3, 10):
    print(f"[环境错误] ci_check 需要 Python 3.10 及以上, 当前为 {sys.version.split()[0]}。"
          "请用 python3.11 ci_check.py 重试。")
    raise SystemExit(2)

# ---------------- 仓库路径(全部按本文件位置解析, 不用盘符/不用 logs 这类与 cwd 绑定的写法) ----------------
HERE = Path(__file__).resolve().parent
ROOT = HERE
TEXT2SQL_PY = ROOT / "text2sql_demo" / "text2sql.py"
SERVER_PY = ROOT / "demo" / "server.py"
INDEX_HTML = ROOT / "demo" / "index.html"
RUN_EVAL_PY = ROOT / "benchmark" / "run_eval.py"
PROMPTS_PY = ROOT / "text2sql_demo" / "prompts.py"
SQL_GUARD_PY = ROOT / "text2sql_demo" / "sql_guard.py"
LLM_CLIENT_PY = ROOT / "text2sql_demo" / "llm_client.py"
CLI_DISPLAY_PY = ROOT / "text2sql_demo" / "cli_display.py"
BIZ_JSON = ROOT / "demo" / "enterprise_biz.json"

# 扫描/遍历时跳过的目录与文件(都是运行期产物、二进制或未入库的本地密钥)
SKIP_DIRS = {".git", "__pycache__", "logs", ".reasonix", ".venv", "venv", "env",
             ".idea", ".vscode", "node_modules", ".mypy_cache", ".pytest_cache"}
SKIP_SUFFIX = {".db", ".sqlite", ".sqlite3", ".xlsx", ".png", ".jpg", ".jpeg", ".gif",
               ".ico", ".zip", ".gz", ".tar", ".pdf", ".woff", ".woff2", ".exe", ".dll"}
SKIP_NAMES = {".env", ".env.local"}   # 本地密钥文件永不入库, 也不该被"泄露检查"误伤
MAX_SCAN_BYTES = 2 * 1024 * 1024

# ---------------- 检查用常量 ----------------
# 密钥泄露: DeepSeek/OpenAI 风格的 sk- 开头长串
SECRET_RE = re.compile(rb"sk-[A-Za-z0-9]{20,}")
# 券商(企业)域词: 与 benchmark/m7_selfcheck.py 同一词表
DOMAIN_RE = re.compile(r"客户等级|性别|学历|职业|一级分类|二级分类|总资产|交易额|持仓市值|比亚迪|科创板")
# 判定器区域: benchmark/run_eval.py 的 def judge( ... def pct( 之间
JUDGE_BEGIN = "def judge("
JUDGE_END = "def pct("
# 冻结哈希: judge→pct 区间文本的 sha256(行尾统一为 \n)。改动判定器一行 => 哈希变化 => 检查红。
JUDGE_REGION_SHA256 = "eb3cb1108d4d54100542fd16537d7192d8d03813586ac3188c67237fc5a94252"

# ---------------- 小工具 ----------------


def rel(p: Path) -> str:
    """相对仓库根的可读路径(打印用, 跨平台统一 /)。"""
    try:
        return p.relative_to(ROOT).as_posix()
    except ValueError:
        return str(p)


def iter_files():
    """遍历仓库内需要检查的文本文件(跳过 SKIP_* 与超大文件)。"""
    for p in sorted(ROOT.rglob("*")):
        if not p.is_file():
            continue
        parts = p.relative_to(ROOT).parts
        if any(part in SKIP_DIRS for part in parts):
            continue
        if p.name in SKIP_NAMES or p.suffix.lower() in SKIP_SUFFIX:
            continue
        try:
            if p.stat().st_size > MAX_SCAN_BYTES:
                continue
        except OSError:
            continue
        yield p


def iter_py_files():
    for p in iter_files():
        if p.suffix == ".py":
            yield p


def load_module(name: str, path: Path):
    """按文件位置加载一个 .py 为模块(不依赖 cwd)。"""
    path = Path(path).resolve()
    parent = str(path.parent)
    if parent not in sys.path:
        sys.path.insert(0, parent)
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载模块: {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def get_engine():
    """取得引擎模块(同一进程内复用, 保证后面打桩对演示层也生效)。"""
    mod = sys.modules.get("text2sql")
    if mod is None or getattr(mod, "__file__", None) != str(TEXT2SQL_PY):
        mod = load_module("text2sql", TEXT2SQL_PY)
    return mod


def get_server_module():
    """取得 demo/server.py 模块(它内部 `import text2sql`, 因此拿到的是同一个已加载模块)。"""
    mod = sys.modules.get("demo.server")
    if mod is None:
        get_engine()          # 先加载引擎, 保证 server 内的 import 复用同一对象(打桩才生效)
        mod = load_module("demo.server", SERVER_PY)
    return mod


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# ---------------- 1. 语法编译 ----------------


def check_syntax():
    bad, total = [], 0
    for p in iter_py_files():
        total += 1
        try:
            src = p.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError) as e:
            bad.append(f"{rel(p)}: 读取失败 {type(e).__name__}")
            continue
        try:
            compile(src, str(p), "exec")
        except SyntaxError as e:
            bad.append(f"{rel(p)}:{e.lineno}: {e.msg}")
    for b in bad:
        print(f"      语法错误 -> {b}")
    ok = not bad
    return ok, f"编译 {total} 个 *.py, 语法错误 {len(bad)} 处"


# ---------------- 2. 导入与"无第三方包"断言 ----------------

ALLOWED_EXTRA = {"text2sql", "prompts", "sql_guard", "llm_client", "cli_display",
                 "sql_ast", "sql_plan", "schema_rag", "db_adapter", "demo",
                 "demo.server", "__main__"}


def _module_allowed(name: str) -> bool:
    top = name.split(".")[0]
    if name in sys.stdlib_module_names or top in sys.stdlib_module_names:
        return True
    return name in ALLOWED_EXTRA


def check_deps():
    before = set(sys.modules)
    eng = get_engine()    # 引擎
    get_server_module()   # 演示层
    added = sorted({n for n in sys.modules if n not in before and not _module_allowed(n)})
    for a in added:
        print(f"      非标准库模块 -> {a}")
    wiring = []
    if getattr(eng, "PLAN_SYS", None) is not getattr(getattr(eng, "prompts", None), "PLAN_SYS", None):
        wiring.append("text2sql.PLAN_SYS 不是 prompts.PLAN_SYS 的同源重导出")
    if getattr(eng, "validate_sql", None) is not getattr(getattr(eng, "sql_guard", None),
                                                         "validate_sql", None):
        wiring.append("text2sql.validate_sql 不是 sql_guard.validate_sql 的同源重导出")
    if getattr(eng, "print_table", None) is not getattr(getattr(eng, "cli_display", None),
                                                        "print_table", None):
        wiring.append("text2sql.print_table 与 cli_display.print_table 不同源")
    if getattr(eng, "disp_width", None) is not getattr(getattr(eng, "cli_display", None),
                                                       "disp_width", None):
        wiring.append("text2sql.disp_width 与 cli_display.disp_width 不同源")
    # 关键: monkeypatch text2sql.llm_chat 后, text2sql.llm_json 必须命中该桩, 不能绕过
    calls = []

    def _fake_chat(system, user, api_key, max_tokens=1500):
        calls.append((system, user, max_tokens))
        return '{"ok": true}'

    def _guard_chat(*_a, **_k):
        raise AssertionError("llm_json 绕过了 text2sql.llm_chat 桩")

    client = getattr(eng, "llm_client", None)
    orig_chat = getattr(eng, "llm_chat", None)
    orig_client_chat = getattr(client, "llm_chat", None) if client is not None else None
    data = None
    try:
        eng.llm_chat = _fake_chat
        if client is not None:
            client.llm_chat = _guard_chat
        data = eng.llm_json("sys", "user", "key", max_tokens=7)
    except Exception as e:
        wiring.append(f"llm_json 未命中 text2sql.llm_chat 桩: {type(e).__name__}: {e}")
    finally:
        if orig_chat is not None:
            eng.llm_chat = orig_chat
        if client is not None and orig_client_chat is not None:
            client.llm_chat = orig_client_chat
    if data != {"ok": True} or len(calls) != 1:
        wiring.append("llm_json 未复用 text2sql.llm_chat(桩可能被绕过)")
    if client is not None:
        # llm_json: 显式支持 response_format 的 chat 必须收到 json_object
        rf_seen = []

        def _rf_chat(system, user, api_key, max_tokens=1500, response_format=None):
            rf_seen.append(response_format)
            return '{"ok": true}'

        try:
            _rf_data = client.llm_json("sys", "user", "key", chat_fn=_rf_chat)
        except Exception as e:
            _rf_data = None
            wiring.append(f"llm_json response_format 传参异常: {type(e).__name__}: {e}")
        if _rf_data != {"ok": True} or rf_seen != [{"type": "json_object"}]:
            wiring.append("llm_json 未向支持 response_format 的 chat 传入 json_object")

        # 4 参桩不得触发 TypeError
        def _plain_chat(system, user, api_key, max_tokens=1500):
            return '{"ok": true}'

        try:
            _plain_data = client.llm_json("sys", "user", "key", chat_fn=_plain_chat)
        except TypeError as e:
            _plain_data = None
            wiring.append(f"llm_json 对 4 参桩触发 TypeError: {e}")
        if _plain_data != {"ok": True}:
            wiring.append("llm_json 未兼容 4 参 chat_fn")

        # 接口 400 不支持 response_format -> 自动去掉并重试一次
        seen_payloads = []
        state = {"n": 0}

        class _Resp:
            def __init__(self, body):
                self._body = body

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return self._body

        def _fake_urlopen(req, timeout=None):
            payload = json.loads(req.data.decode("utf-8"))
            seen_payloads.append(payload)
            state["n"] += 1
            if state["n"] == 1:
                raise client.urllib.error.HTTPError(req.full_url, 400, "Bad Request", None, None)
            return _Resp(json.dumps({
                "choices": [{"message": {"content": "{\"ok\": true}"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            }).encode("utf-8"))

        orig_urlopen = client.urllib.request.urlopen
        client.begin_usage()
        out, ustat = None, {}
        try:
            client.urllib.request.urlopen = _fake_urlopen
            out = client.llm_chat("sys", "user", "key",
                                  response_format={"type": "json_object"})
        except Exception as e:
            wiring.append(f"response_format 400 降级失败: {type(e).__name__}: {e}")
        finally:
            client.urllib.request.urlopen = orig_urlopen
            ustat = client.end_usage()
        if len(seen_payloads) != 2 or "response_format" not in seen_payloads[0] \
                or "response_format" in seen_payloads[1]:
            wiring.append(f"response_format 400 未正确降级: {seen_payloads}")
        if out != '{"ok": true}':
            wiring.append(f"降级后未成功返回: {out!r}")
        if ustat.get("calls") != 1 or ustat.get("total_tokens") != 5:
            wiring.append(f"usage 统计不符: {ustat}")
    for w in wiring:
        print(f"      重导出问题 -> {w}")
    ok = not added and not wiring
    n_local = len({n for n in sys.modules if n.startswith(("demo", "text2sql", "prompts", "sql_guard"))})
    if not ok:
        return False, f"依赖/重导出断言失败 {len(added) + len(wiring)} 处"
    return True, (f"加载引擎与演示层后仅标准库(本地模块 {n_local} 个); "
                  "prompts/sql_guard/cli_display 重导出同源; llm_json 命中 llm_chat 桩; "
                  "JSON mode 传参/400 降级/4 参桩兼容/usage 统计通过")


# ---------------- 3. 引擎解耦断言(无券商域词) ----------------


def extract_biz_tokens():
    """从 demo/enterprise_biz.json 抽取企业库域词(表名/列名/口径断言 token)。

    与 demo/selfcheck.py 同一套抽取逻辑: 口径只在注入文件里, 不该出现在引擎/演示层源码里。
    """
    tokens = set()
    if not BIZ_JSON.exists():
        return tokens
    biz = json.loads(BIZ_JSON.read_text(encoding="utf-8"))
    for rule in (biz.get("caliber_assertions") or []):
        for key in ("must_contain", "must_not_contain"):
            for v in (rule.get(key) or []):
                if isinstance(v, str):
                    tokens.add(v)
    for key in (biz.get("sql_hints") or {}):
        tokens.add(key)
    for col in (biz.get("sensitive_columns") or []):
        tokens.add(str(col))
    for v in (biz.get("sql_hints") or {}).values():
        for m in re.findall(r"\b[a-z_][a-z0-9_]{3,}\b", str(v)):
            tokens.add(m)
    for m in re.findall(r"\b(?:dim|dwd|dws|ads)_[a-z0-9_]+\b", biz.get("biz_context") or ""):
        tokens.add(m)
    generic_sql = {
        "select", "from", "where", "group", "order", "limit", "having", "join",
        "left", "right", "inner", "outer", "full", "cross", "union", "case",
        "when", "then", "else", "end", "coalesce", "count", "sum", "round",
        "distinct", "between", "like", "null", "desc", "asc", "with", "into",
        "values", "true", "false", "over", "partition", "row", "rows", "only",
        "query", "selects", "table", "column", "columns", "real", "text",
        "code", "describe", "name",
    }
    return {t for t in tokens if t.lower() not in generic_sql}


def grep_file(path: Path, word_res, label: str):
    """在文件里逐行找域词, 返回命中说明列表。"""
    hits = []
    if not path.exists():
        return [f"{label}: 文件不存在 {rel(path)}"]
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (UnicodeDecodeError, OSError) as e:
        return [f"{label}: 读取失败 {type(e).__name__}"]
    for i, line in enumerate(lines, 1):
        if word_res.search(line):
            hits.append(f"{label}:{i}: {line.strip()[:120]}")
    return hits


def check_decouple():
    hits = []
    # (a) 引擎(含拆分出的 prompts/sql_guard) vs 固定券商域词表
    for path in (TEXT2SQL_PY, PROMPTS_PY, SQL_GUARD_PY, LLM_CLIENT_PY, CLI_DISPLAY_PY):
        for i, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if DOMAIN_RE.search(line):
                hits.append(f"{rel(path)}:{i}: {line.strip()[:120]}")
    # (b) 引擎(含拆分模块) + 演示层 vs 从 enterprise_biz.json 抽出的域词
    tokens = extract_biz_tokens()
    if tokens:
        pat = re.compile("|".join(rf"\b{re.escape(t)}\b" for t in sorted(tokens)))
        for path, label in ((TEXT2SQL_PY, "text2sql_demo/text2sql.py"),
                            (PROMPTS_PY, "text2sql_demo/prompts.py"),
                            (SQL_GUARD_PY, "text2sql_demo/sql_guard.py"),
                            (LLM_CLIENT_PY, "text2sql_demo/llm_client.py"),
                            (CLI_DISPLAY_PY, "text2sql_demo/cli_display.py"),
                            (SERVER_PY, "demo/server.py"),
                            (INDEX_HTML, "demo/index.html")):
            hits += grep_file(path, pat, label)
    for h in hits:
        print(f"      域词命中 -> {h}")
    ok = not hits
    return ok, (f"引擎/演示层券商域词命中 {len(hits)} 处" if hits
                else f"引擎与演示层无券商域词(固定词表 + {len(tokens)} 个注入 token)")


# ---------------- 4. 判定器冻结断言 ----------------


def judge_region_text() -> str:
    text = RUN_EVAL_PY.read_text(encoding="utf-8").replace("\r\n", "\n")
    a = text.index(JUDGE_BEGIN)
    b = text.index(JUDGE_END, a)
    return text[a:b]


def judge_region_sha256() -> str:
    return hashlib.sha256(judge_region_text().encode("utf-8")).hexdigest()


def check_judge():
    actual = judge_region_sha256()
    ok = actual == JUDGE_REGION_SHA256
    n_lines = judge_region_text().count("\n") + 1
    if not ok:
        print(f"      期望 sha256 -> {JUDGE_REGION_SHA256}")
        print(f"      实际 sha256 -> {actual}")
        print("      判定器(benchmark/run_eval.py 的 judge→pct 区间)已改动, 违反冻结铁律")
    return ok, f"judge→pct 区间 {n_lines} 行 sha256={actual[:16]}… 与冻结常量一致"


# ---------------- 5. 密钥泄露防线 ----------------


def check_secret():
    hits, scanned = [], 0
    for p in iter_files():
        scanned += 1
        try:
            data = p.read_bytes()
        except OSError:
            continue
        for i, line in enumerate(data.splitlines(), 1):
            if SECRET_RE.search(line):
                # 只报位置与掩码, 不回显密钥原文(避免检查本身造成二次泄露)
                hits.append(f"{rel(p)}:{i}: sk-****")
    for h in hits:
        print(f"     疑似密钥 -> {h}")
    ok = not hits
    return ok, (f"扫描 {scanned} 个文本文件, 命中疑似密钥 {len(hits)} 处" if hits
                else f"扫描 {scanned} 个入库范围内文本文件, 未命中 sk- 开头的疑似密钥")


# ---------------- 合成库 + 桩 LLM(第 6/7 项共用) ----------------
# 桩响应按 system prompt 关键字分发, 保证确定性: 全程零 API 调用。
STUB_UNDERSTAND = json.dumps({
    "answerable": True,
    "summary": "统计华东地区客户数",
    "metrics": ["客户数"],
    "dimensions": [],
    "filters": ["region=华东"],
    "time_range": "",
    "assumptions": [],
    "missing": [],
    "question_specificity": "clear",
}, ensure_ascii=False)
STUB_RETRIEVE = json.dumps({
    "tables": [{"table": "customers", "columns": ["region", "name"]}],
}, ensure_ascii=False)
STUB_PLAN = json.dumps({
    "summary": "华东地区客户数",
    "tables": ["customers"],
    "filters": ["region = '华东'"],
    "aggregations": [{"func": "COUNT", "field": "*", "alias": "客户数"}],
    "group_by": [],
    "order_by": [],
    "limit": None,
    "steps": ["筛选华东地区", "计数"],
}, ensure_ascii=False)
STUB_SQL = "SELECT COUNT(*) AS 客户数 FROM customers WHERE region = '华东'"
STUB_EXPLAIN = "合成库冒烟: 华东地区共 2 位客户。默认假设: 统计口径为客户主档行数。"
SMOKE_QUESTION = "华东地区有多少客户?"


def build_synth_db(path: Path):
    """现场建一个 3 张小表的合成库(零外部文件、零网络)。"""
    con = sqlite3.connect(str(path))
    try:
        con.executescript(
            """
            CREATE TABLE customers (
                cust_id INTEGER PRIMARY KEY,
                name    TEXT,
                region  TEXT,
                risk_level TEXT,
                assets_amount REAL
            );
            CREATE TABLE orders (
                order_id INTEGER PRIMARY KEY,
                cust_id  INTEGER,
                amount   REAL,
                order_date TEXT
            );
            CREATE TABLE contacts (
                contact_id INTEGER PRIMARY KEY,
                cust_id  INTEGER,
                channel  TEXT,
                status   TEXT
            );
            """
        )
        con.executemany("INSERT INTO customers VALUES (?,?,?,?,?)", [
            (1, "客户甲", "华东", "高风险", 12000.0),
            (2, "客户乙", "华东", "中风险", 8000.0),
            (3, "客户丙", "华南", "低风险", 3000.0),
        ])
        con.executemany("INSERT INTO orders VALUES (?,?,?,?)", [
            (1, 1, 1500.0, "2026-01-05"),
            (2, 1, 2500.0, "2026-02-11"),
            (3, 3, 900.0, "2026-03-02"),
        ])
        con.executemany("INSERT INTO contacts VALUES (?,?,?,?)", [
            (1, 1, "短信", "已接通"),
            (2, 3, "电话", "未接通"),
        ])
        con.commit()
    finally:
        con.close()


def install_stub(mod) -> dict:
    """把引擎的 llm_chat 换成桩函数, 返回调用计数(证明零 API: 全部由桩应答)。"""
    hits = {"understand": 0, "retrieve": 0, "plan": 0, "sql": 0, "explain": 0, "other": 0}

    def fake_llm(system, user, api_key, max_tokens=1500):
        if "理解器" in system:
            hits["understand"] += 1
            return STUB_UNDERSTAND
        if "检索器" in system:
            hits["retrieve"] += 1
            return STUB_RETRIEVE
        if "计划器" in system:
            hits["plan"] += 1
            return STUB_PLAN
        if "结论解释器" in system:
            hits["explain"] += 1
            return STUB_EXPLAIN
        hits["sql"] += 1
        return STUB_SQL

    mod.llm_chat = fake_llm
    return hits


# ---------------- 6. 合成库 + 桩 LLM 端到端冒烟 ----------------


def check_synth_smoke():
    mod = get_engine()
    with tempfile.TemporaryDirectory(prefix="ci_synth_") as tmp:
        db = Path(tmp) / "synth.db"
        build_synth_db(db)
        hits = install_stub(mod)
        agent = mod.QueryAgent(str(db), "ci-stub-key", verbose=False, sample_rows=0)
        ans = agent.run(SMOKE_QUESTION, clarify=False)
        stages = [e.stage for e in ans.trace.entries]
        problems = []
        if not ans.answerable:
            problems.append(f"answerable=False(reject_reason={ans.reject_reason})")
        if not (ans.sql or "").strip():
            problems.append("未生成 SQL")
        if ans.error:
            problems.append(f"执行出错: {ans.error}")
        # 引擎 rows 是 sqlite 行元组(经演示层 JSON 序列化后才是数组), 这里统一成 list of list 比对
        rows_norm = [list(r) for r in (ans.rows or [])]
        if rows_norm != [[2]]:
            problems.append(f"结果行不符: {ans.rows!r}(期望 [[2]])")
        if not (ans.explanation or "").strip():
            problems.append("解释为空")
        if not hits["understand"] or not hits["retrieve"] or not hits["plan"] \
                or not hits["sql"] or not hits["explain"]:
            problems.append(f"桩 LLM 未覆盖完整链路: {hits}")
        if hits["retrieve"] != 1:
            problems.append(f"默认 fast_path=False 检索 LLM 应调用 1 次, 实际 {hits['retrieve']}")

        # Fast Path 正对照: RAG 已锁定候选表时, 检索阶段 0 次 LLM 调用但 Trace 完整
        fast_hits = install_stub(mod)
        fast_agent = mod.QueryAgent(str(db), "ci-stub-key", verbose=False, sample_rows=0,
                                    retrieve_mode="rag", rag_top_k=3, fast_path=True)
        fast_ans = fast_agent.run(SMOKE_QUESTION, clarify=False)
        if not fast_agent._rag_tables or len(fast_agent._rag_tables) > 3:
            problems.append(f"Fast Path 的 RAG 候选表异常: {fast_agent._rag_tables}")
        if fast_hits["retrieve"] != 0:
            problems.append(f"Fast Path 未跳过检索 LLM: retrieve={fast_hits['retrieve']}")
        if not any(e.stage == "检索相关表和字段" and "快速路径" in e.detail
                   for e in fast_ans.trace.entries):
            problems.append("Fast Path 未保留检索阶段/Trace")
        if fast_ans.error or [list(r) for r in (fast_ans.rows or [])] != [[2]]:
            problems.append(f"Fast Path 最终问答未通过: error={fast_ans.error} rows={fast_ans.rows!r}")
        for p in problems:
            print(f"      冒烟问题 -> {p}")
        print(f"      SQL      : {ans.sql}")
        print(f"      结果     : headers={ans.headers} rows={ans.rows}")
        print(f"      解释     : {(ans.explanation or '')[:60]}")
        print(f"      阶段数   : {len(stages)} ({' / '.join(stages[:3])} …)")
        print(f"      桩 LLM 调用: {hits} (真实 API 调用 0 次)")
        ok = not problems
    return ok, ("合成库 3 表 + 桩 LLM 端到端通过; Fast Path 跳过检索 LLM 且 Trace 完整(正/负对照)"
                if ok else f"合成库冒烟失败 {len(problems)} 处")


# ---------------- 7. SSE 接口契约冒烟 ----------------


def check_sse():
    srv = get_server_module()
    mod = get_engine()
    with tempfile.TemporaryDirectory(prefix="ci_sse_") as tmp:
        db = Path(tmp) / "synth.db"
        build_synth_db(db)
        install_stub(mod)          # 演示层复用同一引擎模块 => 桩生效, 零 API 调用

        port = free_port()
        agent = srv.DemoQueryAgent(str(db), "ci-stub-key", verbose=False, sample_rows=0)
        server = srv.ThreadingHTTPServer(("127.0.0.1", port), srv.Handler)
        server.agent = agent
        server.db_path = db
        server.biz_context_file = None
        server.index_html = INDEX_HTML.read_bytes()
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        problems, stages, done = [], [], None
        try:
            # /api/health 必须 200
            status, body = _get(port, "/api/health", timeout=10.0)
            print(f"      /api/health -> HTTP {status} {body[:80]}")
            if status != 200:
                problems.append(f"/api/health 返回 {status}")
            else:
                try:
                    _health = json.loads(body)
                    if not _health.get("ok"):
                        problems.append("/api/health 未返回 ok=true")
                    if "fast_path" not in _health:
                        problems.append("/api/health 缺少 fast_path 字段")
                except ValueError:
                    problems.append("/api/health 不是合法 JSON")

            # SSE: 边跑边推, 直到 done 事件
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=60)
            conn.request("GET", f"/api/ask/stream?q={quote(SMOKE_QUESTION)}&clarify=false")
            resp = conn.getresponse()
            print(f"      /api/ask/stream -> HTTP {resp.status} "
                  f"Content-Type={resp.getheader('Content-Type')}")
            if resp.status != 200:
                problems.append(f"/api/ask/stream 返回 {resp.status}")
            deadline = time.time() + 60
            while time.time() < deadline:
                line = resp.readline()
                if not line:
                    break
                text = line.decode("utf-8", "replace").strip()
                if not text.startswith("data:"):
                    continue
                try:
                    ev = json.loads(text[5:].strip())
                except ValueError:
                    continue
                if ev.get("type") == "stage":
                    stages.append(ev.get("stage"))
                elif ev.get("type") == "done":
                    done = ev
                    break
            conn.close()

            # POST 流式(前端主路径): 问题/上下文在 JSON body, 不进 URL; 必须以 chunked 终止块干净收尾
            payload = {"question": SMOKE_QUESTION, "clarify": False,
                       "context": {"question": "上一轮问题", "sql": "SELECT 1",
                                   "explanation": "上一轮结论"}}
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            post_stages, post_done = [], None
            conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
            try:
                conn2.request("POST", "/api/ask/stream", body=raw,
                              headers={"Content-Type": "application/json",
                                       "Content-Length": str(len(raw))})
                resp2 = conn2.getresponse()
                print(f"      POST /api/ask/stream -> HTTP {resp2.status} "
                      f"Content-Type={resp2.getheader('Content-Type')}")
                if resp2.status != 200:
                    problems.append(f"POST /api/ask/stream 返回 {resp2.status}")
                deadline = time.time() + 60
                while time.time() < deadline:
                    line = resp2.readline()
                    if not line:
                        break
                    text = line.decode("utf-8", "replace").strip()
                    if not text.startswith("data:"):
                        continue
                    try:
                        ev2 = json.loads(text[5:].strip())
                    except ValueError:
                        continue
                    if ev2.get("type") == "stage":
                        post_stages.append(ev2.get("stage"))
                    elif ev2.get("type") == "done":
                        post_done = ev2
                        break
                # 终止块断言: done 之后剩余响应应立即读到 EOF(b"") 而不是挂到超时
                tail = resp2.read()
                if tail.strip(b"\r\n") != b"":
                    problems.append(f"POST 流式终止块后仍有残留: {tail[:40]!r}")
            except Exception as e:
                problems.append(f"POST 流式异常: {type(e).__name__}: {e}")
            finally:
                conn2.close()
            if len(post_stages) < 3:
                problems.append(f"POST 阶段事件不足 3 条(实际 {len(post_stages)})")
            if post_done is None:
                problems.append("POST 未收到 done 事件")
            else:
                pres = post_done.get("result") or {}
                print(f"      POST done: sql={pres.get('sql')} rows={pres.get('rows')}")
                if not (pres.get("sql") or "").strip():
                    problems.append("POST done.result.sql 为空")
                if list(pres.get("rows") or []) != [[2]]:
                    problems.append(f"POST done.result.rows 不符: {pres.get('rows')!r}")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        print(f"      阶段事件: {len(stages)} 条 -> {' / '.join(stages)}")
        if len(stages) < 3:
            problems.append(f"阶段事件不足 3 条(实际 {len(stages)})")
        if done is None:
            problems.append("未收到 done 事件")
        else:
            result = done.get("result") or {}
            print(f"      done 事件: sql={result.get('sql')} rows={result.get('rows')} "
                  f"elapsed_s={result.get('elapsed_s')}")
            if not (result.get("sql") or "").strip():
                problems.append("done.result.sql 为空")
            if list(result.get("rows") or []) != [[2]]:
                problems.append(f"done.result.rows 不符: {result.get('rows')!r}")
        for p in problems:
            print(f"      SSE 问题 -> {p}")
        ok = not problems
    return ok, ("合成库起服务: /api/health 200; GET(兼容旧调用)与 POST(前端主路径)流式均有阶段/done 事件, "
                "且都以 chunked 终止块收尾"
                if ok else f"SSE 契约失败 {len(problems)} 处")


def _get(port: int, path: str, timeout: float = 10.0):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        conn.request("GET", path)
        resp = conn.getresponse()
        return resp.status, resp.read().decode("utf-8", "replace")
    finally:
        conn.close()


# ---------------- 调度 ----------------

def check_privacy():
    """受限字段四层屏蔽: 样例数据 / SQL 直引 / SQL 别名 / 结果列; 受限表禁 SELECT *; 正负对照。"""
    mod = get_engine()
    with tempfile.TemporaryDirectory(prefix="ci_privacy_") as tmp:
        db = Path(tmp) / "privacy.db"
        conn = sqlite3.connect(db)
        conn.executescript(
            "CREATE TABLE ads_cust_info_d(pty_id TEXT, sor_pty_id TEXT, name TEXT, cust_age INTEGER);"
            "INSERT INTO ads_cust_info_d VALUES('C0001','SOR-SECRET-0001','张***',35);"
            "INSERT INTO ads_cust_info_d VALUES('C0002','SOR-SECRET-0002','李***',41);"
            "CREATE TABLE safe_t(a TEXT, b INTEGER);")
        conn.commit()
        conn.close()
        secret = "SOR-SECRET-0001"
        problems = []
        # (1) 注入受限字段 -> 样例不含原值, 含占位
        schema = mod.build_schema(str(db), sample_rows=2, sensitive_columns=["sor_pty_id"])
        if secret in schema:
            problems.append("build_schema 样例仍含受限字段原值")
        if repr(mod.SENSITIVE_MASK) not in schema:
            problems.append("build_schema 未对受限字段打码")
        # (2) 负对照: 不注入时原值确实出现, 证明上面是屏蔽在起作用
        raw_schema = mod.build_schema(str(db), sample_rows=2)
        if secret not in raw_schema:
            problems.append("负对照失败: 未注入时样例也看不到原值, 检查无效")
        agent = mod.QueryAgent(str(db), "ci-stub-key", verbose=False, sample_rows=2,
                               sensitive_columns=["sor_pty_id"])
        if secret in agent.schema:
            problems.append("QueryAgent.schema 仍含受限字段原值")
        # (3) SQL 直引 / 别名 / 大小写都必须被拒
        for sql in ("SELECT sor_pty_id FROM ads_cust_info_d",
                    "SELECT sor_pty_id AS 客户号 FROM ads_cust_info_d",
                    "select SOR_PTY_ID from ads_cust_info_d"):
            try:
                agent._validate(sql)
                problems.append(f"受限字段未被拦截: {sql}")
            except ValueError:
                pass
        # (3b) 字符串字面量中的同名词不得误伤
        try:
            agent._validate("SELECT pty_id FROM ads_cust_info_d WHERE name = 'sor_pty_id'")
        except ValueError as e:
            problems.append(f"字符串字面量被误伤: {e}")
        # (3c) 受限表禁止 SELECT *: 不能靠结果层掩码兜底; CTE 体内的 * 同样拦截
        for sql, tag in (
            ("SELECT * FROM ads_cust_info_d", "SELECT *"),
            ("SELECT ads_cust_info_d.* FROM ads_cust_info_d", "表别名 t.*"),
            ("WITH x(a,b) AS (SELECT * FROM ads_cust_info_d) SELECT a FROM x", "CTE 内 SELECT *"),
        ):
            try:
                agent._validate(sql)
                problems.append(f"受限表 {tag} 未被拦截: {sql}")
            except ValueError as e:
                if "禁止对包含受限字段的表使用 SELECT *" not in str(e):
                    problems.append(f"受限表 {tag} 提示语不符: {e}")
        # (3d) 正对照: 安全表通配、受限表 COUNT(*) 不得误杀
        for sql in ("SELECT * FROM safe_t", "SELECT COUNT(*) FROM ads_cust_info_d"):
            try:
                agent._validate(sql)
            except ValueError as e:
                problems.append(f"非通配查询被误伤: {sql} -> {e}")
        # (3e) 精确 star 归属: 只通配安全表必须放行, 通配受限表必须拦截
        try:
            agent._validate("SELECT s.* FROM ads_cust_info_d c JOIN safe_t s ON c.pty_id = s.a")
        except ValueError as e:
            problems.append(f"安全表 s.* 被误拦: {e}")
        try:
            agent._validate("SELECT c.* FROM ads_cust_info_d c JOIN safe_t s ON c.pty_id = s.a")
            problems.append("受限表 c.* 未被拦截")
        except ValueError as e:
            if "禁止对包含受限字段的表使用 SELECT *" not in str(e):
                problems.append(f"受限表 c.* 提示语不符: {e}")
        # (4) 结果层: SELECT * 时受限列被掩码
        headers, rows, _ = agent._execute("SELECT * FROM ads_cust_info_d")
        idx = headers.index("sor_pty_id")
        if any(r[idx] != mod.SENSITIVE_MASK for r in rows):
            problems.append("结果层未对受限字段掩码")
        # (5) 不含受限字段的正常查询不受影响
        try:
            h2, rows2, _ = agent._execute("SELECT pty_id, cust_age FROM ads_cust_info_d")
            if h2 != ["pty_id", "cust_age"] or [tuple(r) for r in rows2] != [("C0001", 35), ("C0002", 41)]:
                problems.append("正常查询结果被改变")
        except Exception as e:
            problems.append(f"正常查询被误伤: {type(e).__name__}: {e}")
        if problems:
            for pr in problems:
                print(f"      {pr}")
            return False, "受限字段屏蔽失败: " + "; ".join(problems)
    return True, ("受限字段四层(样例/SQL直引/SQL别名/结果)屏蔽通过; "
                  "受限表 SELECT *(含 CTE 内)被拦截, 安全表与 COUNT(*) 正对照不误杀")


# ---------------- 9. 实体识别与校验断言(M13) ----------------

def check_entities():
    """M13: 实体识别(explicit 问题直指 / implied 计划隐含 + 程序化兜底)与五项程序化校验;
    四个负对照(错表/错列/假 explicit/漏识别)必须变红; 不注入词表时必须零影响。"""
    mod = get_engine()
    with tempfile.TemporaryDirectory(prefix="ci_entities_") as tmp:
        db = Path(tmp) / "ent.db"
        build_synth_db(db)
        vocab = {"客户": {"table": "customers", "key": "cust_id", "aliases": ["客户", "客户信息"]},
                 "订单": {"table": "orders", "key": "order_id", "aliases": ["订单", "交易"]}}
        question = "华东地区有多少客户?"
        plan = {"summary": "华东客户数", "tables": ["customers"], "filters": ["region = '华东'"],
                "aggregations": [{"func": "COUNT", "field": "*", "alias": "客户数"}],
                "group_by": [], "steps": ["筛选华东", "计数"],
                "output_columns": [{"name": "客户数", "desc": "指标列"}]}
        problems = []

        # (1) 词表未注入: 实体功能整体关闭(计划逐字不变)
        off = mod.QueryAgent(str(db), "ci-stub-key", verbose=False)
        if off._enforce_entity_contract(question, dict(plan)) != plan:
            problems.append("词表未注入时计划被改动(应逐字不变)")

        # (2) 注入词表 + 计划自己没声明实体 -> 程序化兜底补上, 校验通过
        agent = mod.QueryAgent(str(db), "ci-stub-key", verbose=False, entities=vocab)

        # (2b) 关键不变量: 注入词表**不得**改变计划阶段发给 LLM 的提示词
        # (设计选择: 曾小样本怀疑词表会带动模型多 JOIN 承载表, 复查判定为 LLM 固有抖动;
        #  仍不把词表拼进提示词, 使"实体识别不影响计划"成为可断言的不变量, 而非靠抽样论证)
        def plan_prompt(ag):
            seen = []
            old = mod.llm_chat

            def cap(system, user, api_key, max_tokens=1500):
                if "计划器" in system:
                    seen.append(user)
                return json.dumps(plan, ensure_ascii=False)

            mod.llm_chat = cap
            try:
                u = mod.Understanding(answerable=True, summary="华东客户数",
                                      metrics=["客户数"], filters=["region=华东"])
                r = mod.Retrieval(tables=["customers"], columns={"customers": ["region"]})
                ag._plan(u, r)
            finally:
                mod.llm_chat = old
            return seen[0] if seen else ""

        pp_off, pp_on = plan_prompt(off), plan_prompt(agent)
        if not pp_off:
            problems.append("未能捕获计划阶段提示词(stub 未生效)")
        elif pp_off != pp_on:
            problems.append("注入词表后计划阶段提示词发生变化(实体识别不得干扰计划)")
        elif "实体词表" in pp_on or "客户信息" in pp_on:
            # 只查"不可能出现在 schema 里"的东西(cust_id 之类是库里的真实列, 出现在 schema 里是合理的)
            problems.append("词表内容泄进了计划提示词")
        p1 = agent._enforce_entity_contract(question, dict(plan))
        ok, issues = agent._check_entities(question, p1)
        if not ok:
            problems.append(f"正例校验未通过: {issues}")
        ents = {e["name"]: e for e in p1.get("entities") or []}
        if ents.get("客户", {}).get("source") != "explicit":
            problems.append("问题原文含「客户」却未识别为 explicit")
        if ents.get("客户", {}).get("key") != "cust_id":
            problems.append("实体未落到注入的关联键 customers.cust_id")
        if p1.get("entities_covered") is not True:
            problems.append("识别出实体时 entities_covered 应为 true")

        # (3) 端到端(桩 LLM): 实体真的从 Answer 出来, 且 Trace 留下「识别实体」阶段
        install_stub(mod)
        ans = agent.run(question, clarify=False)
        if not ans.entities or not ans.entities_covered:
            problems.append("端到端未产出实体")
        if not any(e.stage == "识别实体" for e in ans.trace.entries):
            problems.append("Trace 未留下「识别实体」阶段")

        # (4) 负对照四连 + 覆盖声明矛盾: 必须全部变红
        def probe(ent_list, covered=None):
            p = dict(p1)
            p["entities"] = ent_list
            if covered is not None:
                p["entities_covered"] = covered
            return agent._check_entities(question, p)

        negs = [
            ("错表", [{"name": "客户", "table": "ghost_tbl", "key": "cust_id",
                       "evidence": "x", "source": "explicit"}], "承载表不存在"),
            ("错列", [{"name": "客户", "table": "customers", "key": "ghost_col",
                       "evidence": "x", "source": "explicit"}], "不是真实列"),
            ("假 explicit", [{"name": "订单", "table": "orders", "key": "order_id",
                              "evidence": "x", "source": "explicit"}], "找不到它的别名"),
            ("漏识别", [], "漏识别实体"),
        ]
        for label, ent_list, expect in negs:
            ok_n, iss = probe(ent_list)
            if ok_n:
                problems.append(f"负对照「{label}」竟然通过(校验形同虚设)")
            elif not any(expect in i for i in iss):
                problems.append(f"负对照「{label}」报错文案不含「{expect}」: {iss}")
        ok_e, iss_e = probe(list(p1.get("entities") or []), covered=False)
        if ok_e or not any("不应为 false" in i for i in iss_e):
            problems.append("负对照「覆盖声明矛盾」未按预期报错")

        # (5) 模型自报不实 -> 兜底丢弃且记录原因(不采信词表外的名字/未落到计划里的实体)
        p2 = agent._enforce_entity_contract(
            question,
            {"tables": ["customers"], "filters": [], "steps": ["x"],
             "entities": [{"name": "不存在的实体", "table": "customers", "key": "cust_id"},
                          {"name": "订单", "table": "orders", "key": "order_id"}]})
        if [e["name"] for e in p2["entities"]] != ["客户"]:
            problems.append(f"兜底未丢弃不实声明: {[e['name'] for e in p2['entities']]}")
        if len(p2.get("entities_notes") or []) != 2:
            problems.append(f"兜底未记录丢弃原因: {p2.get('entities_notes')}")

        if problems:
            for pr in problems:
                print(f"      {pr}")
            return False, "实体识别/校验失败: " + "; ".join(problems)
    return True, ("实体识别(问题直指/计划隐含 + 程序化抽取)与五项校验通过; "
                  "四个负对照(错表/错列/假 explicit/漏识别)均变红; "
                  "计划提示词在注入词表前后逐字不变(实体不干扰计划); 不注入词表时零影响")


def check_sql_ast():
    """SQL 编译器前端断言: 金标全可解析 + 表/列/只读负例必被拦。"""
    mod = get_engine()
    items = json.loads((ROOT / "benchmark" / "benchmark.json").read_text(encoding="utf-8"))["items"]
    problems = []
    for it in items:
        qid = it.get("id")
        try:
            st = mod.sql_ast.parse(it["gold_sql"])
            if st.kind != "select" or not st.read_only:
                problems.append(f"{qid}: kind={st.kind}")
        except Exception as e:
            problems.append(f"{qid}: {type(e).__name__}: {e}")
    with tempfile.TemporaryDirectory(prefix="ci_ast_") as tmp:
        db = Path(tmp) / "synth.db"
        build_synth_db(db)
        agent = mod.QueryAgent(str(db), "ci-stub-key", verbose=False, sample_rows=0)
        try:
            agent._ast_check("SELECT COUNT(*) FROM customers")
        except ValueError as e:
            problems.append(f"合法 SQL 被误拦: {e}")
        for sql, tag in (
            ("SELECT COUNT(*) FROM no_such_table", "错表"),
            ("SELECT customers.no_such_col FROM customers", "错列"),
            ("WITH x AS (SELECT 1) DELETE FROM customers", "WITH 后写语句"),
        ):
            try:
                agent._ast_check(sql)
                problems.append(f"{tag} 未被拦截: {sql}")
            except ValueError:
                pass
        try:
            _ph, _pr = agent._project_result(
                ["月份", "买入笔数", "卖出笔数", "交易笔数"], [("202601", 1, 2, 3)],
                {"output_columns": [{"name": "月份"}, {"name": "交易笔数"}]})
            if list(_ph) != ["月份", "交易笔数"] or [tuple(x) for x in _pr] != [("202601", 3)]:
                problems.append(f"输出列投影未生效: {_ph} {_pr}")
        except Exception as e:
            problems.append(f"输出列投影异常: {e}")
        # 前缀列名不得误配: "一级分类" 必须命中同名列, 不能先命中 "一级分类ID"
        try:
            _ph2, _pr2 = agent._project_result(
                ["一级分类ID", "一级分类", "金额"], [("ID-1", "钻石", 100)],
                {"output_columns": [{"name": "一级分类"}, {"name": "金额"}]})
            if list(_ph2) != ["一级分类", "金额"] or [tuple(x) for x in _pr2] != [("钻石", 100)]:
                problems.append(f"前缀列名裁剪误配: {_ph2} {_pr2}")
        except Exception as e:
            problems.append(f"前缀列名裁剪异常: {e}")

        # UNION/嵌套子查询: 分支与子查询的表列必须合并校验; 修复链路也要过 AST
        db2 = Path(tmp) / "ast.db"
        con = sqlite3.connect(str(db2))
        con.executescript("CREATE TABLE t1(id INTEGER PRIMARY KEY, v REAL);")
        con.commit()
        con.close()
        agent2 = mod.QueryAgent(str(db2), "ci-stub-key", verbose=False, sample_rows=0)
        st_union = mod.sql_ast.parse("SELECT id FROM t1 UNION ALL SELECT v FROM t1")
        if mod.sql_ast.table_names(st_union) != ["t1"] or ("t1", "v") not in mod.sql_ast.column_refs(st_union):
            problems.append(f"UNION 分支 tables/refs 未合并: "
                            f"{mod.sql_ast.table_names(st_union)} {mod.sql_ast.column_refs(st_union)}")
        for sql, tag in (
            ("SELECT id FROM t1 UNION ALL SELECT v FROM t1", "合法 UNION"),
            ("SELECT id FROM t1 WHERE id IN (SELECT id FROM t1)", "合法嵌套子查询"),
        ):
            try:
                agent2._ast_check(sql)
            except ValueError as e:
                problems.append(f"{tag} 被误拦: {e}")
        for sql, tag in (
            ("SELECT id FROM t1 UNION SELECT id FROM nonexistent_table", "UNION 分支错表"),
            ("SELECT id FROM t1 WHERE EXISTS (SELECT 1 FROM nonexistent_table)", "子查询错表"),
            ("SELECT id FROM t1 WHERE id IN (SELECT bad_col FROM t1)", "子查询错列"),
        ):
            try:
                agent2._ast_check(sql)
                problems.append(f"{tag} 未被拦截: {sql}")
            except ValueError:
                pass
        # 新增 AST 正/负对照: CTE 内表列、顶层单表裸列、JOIN ON、CAST 类型名
        for sql, tag in (
            ("WITH x AS (SELECT id FROM nonexistent_table) SELECT * FROM x", "CTE 内错表"),
            ("WITH x AS (SELECT bad_col FROM t1) SELECT id FROM x", "CTE 内错列"),
            ("SELECT bad_col FROM t1", "顶层单表裸列错列"),
        ):
            try:
                agent2._ast_check(sql)
                problems.append(f"{tag} 未被拦截: {sql}")
            except ValueError:
                pass
        try:
            agent2._ast_check("WITH x AS (SELECT v AS z FROM t1) "
                              "SELECT z FROM t1 JOIN x ON t1.id = x.z")
        except ValueError as e:
            problems.append(f"CTE 输出列被误杀: {e}")
        try:
            agent._ast_check("SELECT a.cust_id FROM customers a JOIN orders b "
                             "ON a.bad_col = b.cust_id")
            problems.append("JOIN ON 错列未被拦截")
        except ValueError:
            pass
        try:
            agent2._ast_check("SELECT CAST(v AS REAL) AS r FROM t1 "
                              "WHERE id IN (SELECT id FROM t1)")
        except ValueError as e:
            problems.append(f"CAST 类型名被误杀: {e}")
        _clean = mod.strip_comments("SELECT 'a--b', 'c/*d*/e' -- comment\n FROM t1")
        if "'a--b'" not in _clean or "'c/*d*/e'" not in _clean:
            problems.append(f"strip_comments 误伤字符串字面量: {_clean!r}")
        if "comment" in _clean:
            problems.append(f"strip_comments 未剥离尾部行注释: {_clean!r}")

        orig_chat = mod.llm_chat
        mod.llm_chat = lambda *a, **k: "SELECT id FROM nonexistent_table"
        try:
            try:
                agent2._repair_sql("SELECT id FROM t1", ValueError("模拟执行失败"),
                                   mod.Understanding(), {"summary": "x"})
                problems.append("修复链路未校验 AST(错表修复 SQL 被放行)")
            except ValueError:
                pass
        finally:
            mod.llm_chat = orig_chat
    if problems:
        for p in problems:
            print(f"      {p}")
        return False, f"SQL AST 断言失败 {len(problems)} 处"
    return True, (f"{len(items)} 道金标全可解析; 错表/错列/WITH 后写语句均被拦; "
                  "UNION 分支与嵌套子查询的表列合并校验(合法正对照不误杀); "
                  "修复链路补 AST 校验; 输出列投影裁剪正确")


def check_schema_rag():
    """RAG schema linking 断言: 合成词表召回 + top-k 上限 + 确定性 + 中文分词 + 词边界/1-hop 正负对照。

    不依赖 enterprise.db / 不调 LLM —— 用 4 张合成表 + 中文 biz_context 验证
    BM25 + bigram 的召回行为, 与 rag_ablation.py 的离线口径一致。
    """
    mod = get_engine()
    R = mod.schema_rag
    meta = {
        "customers": ["cust_id", "cust_name", "region", "cust_type"],
        "assets": ["cust_id", "asset_code", "market_value", "stat_date"],
        "transactions": ["cust_id", "trade_date", "amount", "side"],
        "campaigns": ["campaign_id", "campaign_name", "channel"],
    }
    biz = ("客户资产: assets 表按 stat_date 记录每个客户的市值 market_value。\n"
           "交易流水: transactions 表记录客户买卖 side 与成交金额 amount。\n"
           "营销活动: campaigns 表记录活动名称与投放渠道 channel。")
    problems = []
    ix = R.SchemaIndex(meta, biz)

    # 1) 自然语言问题 -> 必召回承载表(中文 bigram + biz_context 映射)
    for q, want in (
        ("查询客户资产市值", "assets"),
        ("最近交易流水金额", "transactions"),
        ("各营销活动渠道分布", "campaigns"),
    ):
        sel = ix.select(q, 3)
        if want not in sel:
            problems.append(f"未召回 {want}: {q!r} -> {sel}")

    # 2) 问题直指表名 -> 直投加分, top-1 必须是该表
    sel = ix.select("customers 表有多少客户", 1)
    if sel != ["customers"]:
        problems.append(f"表名直指未优先召回: {sel}")

    # 3) top-k 上限 + 只返回真实表 + 确定性(同一问题两次一致)
    for k in (1, 2, 4):
        sel = ix.select("客户资产与交易", k)
        if len(sel) > k or not set(sel) <= set(meta):
            problems.append(f"top-{k} 越界/幻觉表: {sel}")
    if ix.select("客户资产与交易", 3) != ix.select("客户资产与交易", 3):
        problems.append("同一问题两次召回结果不一致")

    # 4) 负对照: 空问题/无信号问题不得乱召回
    for q in ("", "???", "!!!"):
        sel = ix.select(q, 3)
        if sel:
            problems.append(f"无信号问题不应召回表: {q!r} -> {sel}")

    # 5) 中文 bigram 分词(免第三方分词器)
    toks = R.tokens("客户资产")
    for t in ("客户", "户资", "资产"):
        if t not in toks:
            problems.append(f"中文 bigram 分词缺 {t}: {toks}")

    # 6) 词边界负对照: 短列名 id 不得命中 valid/provider 这类英文单词内部
    ix2 = R.SchemaIndex({"foo": ["id", "name"]}, "valid provider service")
    if ix2.select("valid provider", 3):
        problems.append("列名 id 误命中 valid/provider 内部(无信号问题出现伪召回)")
    ctx_docs = [d for d in ix2.docs if "valid provider" in d["text"]]
    if not ctx_docs or "id" in ctx_docs[0]["cols"]:
        problems.append("biz_context 列名匹配未使用词边界(id 命中 valid/provider)")

    # 7) 1-hop 邻居: 共享 dept_id 的字典表; select 的 top_k 上限保持不变
    nb_ix = R.SchemaIndex({"a": ["dept_id", "a_val"], "b": ["dept_id", "dept_name"]}, "")
    nb = nb_ix.neighbors(["a"], limit=2)
    if "b" not in nb:
        problems.append(f"1-hop 邻居未召回共享键的字典表: {nb}")
    if "a" in nb or len(nb) > 2:
        problems.append(f"neighbors 未排除输入表或超出 limit: {nb}")
    if len(nb_ix.select("dept_id", top_k=1)) > 1:
        problems.append("1-hop 改动破坏了 select 的 top_k 上限")

    if problems:
        for p in problems:
            print(f"      {p}")
        return False, f"RAG schema linking 断言失败 {len(problems)} 处"
    return True, ("BM25 召回承载表/表名直投/top-k 上限/无幻觉表/确定性/中文 bigram/无信号负对照/"
                  "列名词边界/1-hop 关联表 全部通过(不依赖 enterprise.db)")


def check_query_plan():
    """查询计划/索引断言: EXPLAIN QUERY PLAN 分类 + 引擎接入 + 负对照。"""
    mod = get_engine()
    problems = []
    with tempfile.TemporaryDirectory(prefix="ci_plan_") as tmp:
        db = Path(tmp) / "plan.db"
        con = sqlite3.connect(str(db))
        con.executescript("CREATE TABLE t(id INTEGER PRIMARY KEY, name TEXT, v REAL); CREATE INDEX idx_t_name ON t(name);")
        con.executemany("INSERT INTO t VALUES (?,?,?)", [(i, "n%03d" % i, float(i)) for i in range(1, 201)])
        con.commit()
        con.close()
        pm = mod.sql_plan
        idx = pm.list_indexes(str(db))
        if "idx_t_name" not in (idx.get("t") or []):
            problems.append(f"索引发现失败: {idx}")
        pk = pm.analyze(str(db), "SELECT * FROM t WHERE id=1")
        if pk.get("n_search", 0) < 1 or not pk.get("used_index"):
            _d = pk.get("details")
            problems.append(f"主键查询应命中索引: {_d}")
        full = pm.analyze(str(db), "SELECT * FROM t")
        if full.get("n_full_scan", 0) < 1 or full.get("used_index"):
            _d = full.get("details")
            problems.append(f"无过滤查询应为全表扫描: {_d}")
        un = pm.analyze(str(db), "SELECT * FROM t WHERE v=1")
        if un.get("n_full_scan", 0) < 1 or un.get("used_index"):
            _d = un.get("details")
            problems.append(f"未索引列过滤应为全表扫描(负对照): {_d}")
        cov = pm.analyze(str(db), "SELECT name FROM t WHERE name LIKE \x27n1%\x27")
        if cov.get("n_index_scan", 0) < 1 or not cov.get("used_index"):
            _d = cov.get("details")
            problems.append(f"覆盖索引扫描应识别为索引: {_d}")
        agent = mod.QueryAgent(str(db), "ci-stub-key", verbose=False, sample_rows=0)
        agent._execute("SELECT id FROM t WHERE id=1")
        if (agent._query_plan or {}).get("n_search", 0) < 1:
            problems.append(f"引擎未接入查询计划: {agent._query_plan}")
    if problems:
        for p in problems:
            print(f"      {p}")
        return False, f"查询计划断言失败 {len(problems)} 处"
    return True, "索引发现/主键 SEARCH/全表 SCAN/未索引 SCAN(负对照)/覆盖索引 SCAN 分类正确; 引擎已接入"


def check_decompose():
    """任务分解(agentic 多步)断言: 2 子问题各自执行 + 合成; 单维度分组不误触发; 自定义 adapter 复用; 失败回退单轮。"""
    mod = get_engine()
    orig_json, orig_chat = mod.llm_json, mod.llm_chat
    problems = []

    def sj(system, user, api_key, max_tokens=2000):
        if "任务分解器" in system:
            return {"needed": True, "sub_questions": ["华东地区有多少客户?", "华南地区有多少客户?"]}
        if "问题理解器" in system:
            return {"answerable": True, "summary": "客户数", "metrics": ["客户数"], "dimensions": [], "filters": ["region"], "time_range": "", "missing": [], "question_specificity": "clear"}
        if "检索器" in system:
            return {"tables": [{"table": "customers", "columns": ["cust_id", "region"], "why": "计数"}]}
        if "查询计划器" in system:
            return {"summary": "计数", "tables": ["customers"], "filters": [{"field": "region", "op": "=", "value": "华东"}], "aggregations": [{"func": "COUNT", "field": "*", "alias": "客户数"}], "group_by": [], "order_by": [], "limit": None, "steps": ["计数"], "output_columns": [{"name": "客户数"}]}
        raise AssertionError("unexpected json prompt")

    Q = chr(39) + "华东" + chr(39)

    def sc(system, user, api_key, max_tokens=1500):
        if "结论合成器" in system:
            return "合成结论"
        if "解释器" in system:
            return "子结论"
        return "SELECT COUNT(*) AS 客户数 FROM customers WHERE region = " + Q

    mod.llm_json, mod.llm_chat = sj, sc
    try:
        with tempfile.TemporaryDirectory(prefix="ci_decomp_") as tmp:
            db = Path(tmp) / "synth.db"
            build_synth_db(db)
            ag = mod.QueryAgent(str(db), "ci-stub-key", verbose=False, sample_rows=0, decompose_mode="auto")
            if ag._should_decompose("各地区分别有多少客户?"):
                problems.append("单维度分组题被误判为需要任务分解(负对照)")
            if not ag._should_decompose("华东和华南地区分别有多少客户?"):
                problems.append("并列多地区题未触发任务分解(正对照)")
            ans = ag.run("华东和华南地区分别有多少客户?", clarify=False)
            if not ans.decomposed:
                problems.append("未触发任务分解")
            if len(ans.sub_answers) != 2:
                problems.append(f"子问题数不符: {len(ans.sub_answers)}")
            if not all(s.get("sql") for s in ans.sub_answers):
                problems.append(f"子问题缺少 SQL: {ans.sub_answers}")
            if not (ans.explanation or "").strip():
                problems.append("合成结论为空")

            def sj2(system, user, api_key, max_tokens=2000):
                if "任务分解器" in system:
                    return {"needed": True, "sub_questions": ["正常查询", "失败查询"]}
                if "问题理解器" in system and "失败" in user:
                    return {"answerable": False, "reason": "测试失败"}
                return sj(system, user, api_key, max_tokens)

            mod.llm_json = sj2
            ag2 = mod.QueryAgent(str(db), "ci-stub-key", verbose=False, sample_rows=0, decompose_mode="auto")
            ans2 = ag2.run("华东和华南地区分别有多少客户?", clarify=False)
            if ans2.decomposed:
                problems.append("子问题失败时应回退单轮, 但仍标记 decomposed")
            if not (ans2.sql or "").strip():
                problems.append("回退后未产出单轮 SQL")

            # 自定义 db_adapter 下, 子问题 Agent 也必须复用同一个适配器(不得回落 SQLite)
            class DecompFake:
                name = "decomp-fake"
                dialect = "postgresql"

                def __init__(self, meta):
                    self._meta = meta
                    self.calls = 0

                def table_meta(self):
                    return self._meta

                def schema_text(self, sample_rows=0, sensitive_columns=None, tables=None):
                    return "-- decomp-fake schema"

                def run_query(self, sql, max_rows=100):
                    self.calls += 1
                    return (["客户数"], [(2,)], False)

                def analyze_plan(self, sql):
                    return {}

            dfake = DecompFake(mod.get_table_meta(str(db)))
            mod.llm_json = sj  # 恢复正对照桩(前面 sj2 的"失败查询"子问题不应带到这里)
            ag3 = mod.QueryAgent("postgresql://ci/decomp", "ci-stub-key", verbose=False,
                                 db_adapter=dfake, decompose_mode="auto")
            ans3 = ag3.run("华东和华南地区分别有多少客户?", clarify=False)
            if not ans3.decomposed:
                problems.append("自定义 db_adapter 下任务分解未生效(子 Agent 丢失 adapter)")
            if len(ans3.sub_answers) != 2:
                problems.append(f"自定义 db_adapter 子问题数不符: {ans3.sub_answers}")
            if dfake.calls < 2:
                problems.append(f"自定义 db_adapter 未被子问题使用: calls={dfake.calls}")
    finally:
        mod.llm_json, mod.llm_chat = orig_json, orig_chat
    if problems:
        for p in problems:
            print(f"      {p}")
        return False, f"任务分解断言失败 {len(problems)} 处"
    return True, ("2 子问题各自执行 + 合成; 单维度分组不误触发、并列多地区正对照; "
                  "自定义 db_adapter 下子 Agent 复用适配器; 子问题失败回退单轮(负对照)")


def check_concurrency():
    """M14: 同一个 QueryAgent 双线程并发 —— 运行态互不串扰, 且没有被全局锁串行化。"""
    mod = get_engine()
    problems = []
    with tempfile.TemporaryDirectory(prefix="ci_conc_") as tmp:
        db = Path(tmp) / "synth.db"
        build_synth_db(db)
        agent = mod.QueryAgent(str(db), "ci-stub-key", verbose=False, sample_rows=0)
        orig_chat = mod.llm_chat
        orig_understand = mod.QueryAgent._understand
        events = {"t1": [], "t2": []}
        guard = threading.Lock()

        def current_region():
            return "华东" if threading.current_thread().name == "t1" else "华南"

        def fake_chat(system, user, api_key, max_tokens=1500):
            region = current_region()
            # 模拟 provider 返回 usage(经公开 record_usage 计入线程局部 sink)
            mod.llm_client.record_usage({
                "prompt_tokens": 10 if region == "华东" else 20,
                "completion_tokens": 1,
                "total_tokens": 11 if region == "华东" else 21,
            })
            if "问题理解器" in system:
                return json.dumps({
                    "answerable": True, "summary": region + "客户数", "intent": "查询",
                    "metrics": ["客户数"], "dimensions": [], "filters": ["region"],
                    "time_range": "", "missing": [], "question_specificity": "clear",
                }, ensure_ascii=False)
            if "检索器" in system:
                return json.dumps({"tables": [{"table": "customers",
                                               "columns": ["cust_id", "region"]}]},
                                  ensure_ascii=False)
            if "查询计划器" in system:
                return json.dumps({
                    "summary": region + "客户数", "tables": ["customers"],
                    "filters": [{"field": "region", "op": "=", "value": region}],
                    "aggregations": [{"func": "COUNT", "field": "*", "alias": "客户数"}],
                    "group_by": [], "order_by": [], "limit": None,
                    "steps": ["筛" + region, "计数"],
                    "output_columns": [{"name": "客户数"}],
                }, ensure_ascii=False)
            if "结论解释器" in system:
                return region + "客户数结论"
            # 生成 SQL / 修复 SQL
            return ("SELECT COUNT(*) AS 客户数 FROM customers WHERE region = "
                    + chr(39) + region + chr(39))

        def slow_understand(self, question):
            # 线程 1 按要求 sleep 0.2s; 线程 2 也走同一慢路径 —— 否则串行实现总耗时约 0.2s,
            # 用 <0.35s 阈值无法区分"真并发"与"被全局锁串行化"(串行下界 0.4s)。
            time.sleep(0.2)
            return orig_understand(self, question)

        mod.llm_chat = fake_chat
        mod.QueryAgent._understand = slow_understand
        results, errors = {}, {}

        def work(name):
            def on_stage(stage, status, detail=""):
                with guard:
                    events[name].append((stage, status, detail))
            try:
                results[name] = agent.run("华东和华南地区分别有多少客户?",
                                          clarify=False, on_stage=on_stage)
            except Exception as e:
                errors[name] = e

        t1 = threading.Thread(target=work, args=("t1",), name="t1")
        t2 = threading.Thread(target=work, args=("t2",), name="t2")
        started = time.time()
        try:
            t1.start()
            t2.start()
            t1.join(30)
            t2.join(30)
        finally:
            mod.llm_chat = orig_chat
            mod.QueryAgent._understand = orig_understand
        elapsed = time.time() - started

        for name in ("t1", "t2"):
            if name in errors:
                problems.append(f"{name} 并发 run 异常: {type(errors[name]).__name__}: {errors[name]}")
        if not problems:
            a1, a2 = results["t1"], results["t2"]
            if a1.trace is a2.trace:
                problems.append("两个线程的 Answer.trace 是同一对象(运行态串扰)")
            if a1.sql == a2.sql:
                problems.append(f"两个线程的 SQL 未按线程隔离: {a1.sql}")
            for name, ans, region, other, want_rows in (
                    ("t1", a1, "华东", "华南", [[2]]),
                    ("t2", a2, "华南", "华东", [[1]])):
                if region not in (ans.sql or ""):
                    problems.append(f"{name} SQL 串扰: {ans.sql}")
                if [list(r) for r in (ans.rows or [])] != want_rows:
                    problems.append(f"{name} 结果串扰: {ans.rows!r}")
                detail_text = " ".join(str(e.detail) for e in ans.trace.entries)
                if region not in detail_text or other in detail_text:
                    problems.append(f"{name} trace 串扰: {detail_text[:120]}")
                ev_text = " ".join(str(d) for _s, _t, d in events[name])
                if region not in ev_text or other in ev_text:
                    problems.append(f"{name} on_stage 事件串扰: {ev_text[:120]}")
                if not any(st == "理解问题" and status == "OK"
                           for st, status, _d in events[name]):
                    problems.append(f"{name} on_stage 缺少理解问题 OK 事件")
                u = getattr(ans, "usage", None)
                base = 10 if name == "t1" else 20
                need = ("calls", "prompt_tokens", "completion_tokens", "total_tokens")
                if not isinstance(u, dict) or any(k not in u for k in need):
                    problems.append(f"{name} ans.usage 结构不完整: {u!r}")
                elif (u["calls"] <= 0 or u["prompt_tokens"] != base * u["calls"]
                      or u["total_tokens"] != (base + 1) * u["calls"]):
                    problems.append(f"{name} usage 统计串扰: {u}")
            if not isinstance(agent.trace, mod.Trace):
                problems.append("单线程外部访问 agent.trace 的兼容性被破坏")
            if agent.trace is a1.trace or agent.trace is a2.trace:
                problems.append("主线程 agent.trace 被子线程覆盖")
        if elapsed >= 0.35:
            problems.append(f"两线程总耗时 {elapsed:.2f}s >= 0.35s, 疑似被串行阻塞")
    if problems:
        for p in problems:
            print(f"      {p}")
        return False, f"并发隔离断言失败 {len(problems)} 处"
    return True, (f"同一 QueryAgent 双线程并发: trace/SQL/on_stage/usage 互不串扰; "
                  f"总耗时 {elapsed:.2f}s < 0.35s(未被串行化)")


def check_ui():
    """交互层断言: 图表/导出/前端钩子 + 应用层解耦 + 口径同源 + followup 拼接。"""
    mod = get_engine()
    srv = get_server_module()
    problems = []
    svg = srv.make_chart_svg(["等级", "客户数"], [["钻石", 5], ["白金", 3], ["金卡", 8]])
    if not (svg.startswith("<svg") and "<rect" in svg and "钻石" in svg):
        problems.append("make_chart_svg 未生成有效 SVG")
    if srv.make_chart_svg(["a"], [[1]]) != "":
        problems.append("单列不应绘图(负对照)")
    trend_svg = srv.make_chart_svg(["月份", "金额"], [("2026-01", 10), ("2026-02", 20)],
                                   intent="趋势")
    if not (trend_svg.startswith("<svg") and "<polyline" in trend_svg and "<circle" in trend_svg):
        problems.append("趋势意图未生成折线图")
    if srv.make_chart_svg(["月份", "金额"], [("2026-01", 10)], intent="趋势") != "":
        problems.append("趋势意图单点数据应返回空串(负对照)")
    bar_svg = srv.make_chart_svg(["等级", "客户数"], [["A", 1], ["B", 2]], intent="对比")
    if "<rect" not in bar_svg or "<polyline" in bar_svg:
        problems.append("对比意图应保持柱状图(负对照)")
    int_svg = srv.make_chart_svg(["标签", "数值"], [["整数", 151], ["负值", -10]])
    if "151.00" in int_svg or "151" not in int_svg:
        problems.append("make_chart_svg 整数未按 151 展示")
    if "#cf1322" not in int_svg or "<title>" not in int_svg:
        problems.append("make_chart_svg 负值颜色/悬停标题缺失")
    csv_text = srv.make_csv(["a", "b"], [[1, "x,y"], [2, "q,z"]])
    if (chr(34) + "x,y" + chr(34)) not in csv_text or (chr(34) + "q,z" + chr(34)) not in csv_text:
        problems.append("make_csv 转义失败")
    # 追问候选: 配置优先 / 无配置回落 / 无需追问为空
    class _Ans:
        def __init__(self, needs):
            self.needs_clarification = needs
    configured = [{"label": "选项A", "value": "补充A"},
                  {"label": "选项B", "value": "补充B"},
                  {"label": "选项C", "value": "补充C"}]
    got_cfg = srv.build_clarify_options(_Ans(["需要补充"]), configured)
    if [(x.get("label"), x.get("value")) for x in got_cfg] != [
            ("选项A", "补充A"), ("选项B", "补充B"), ("选项C", "补充C")]:
        problems.append(f"build_clarify_options 未优先使用配置: {got_cfg}")
    got_fb = srv.build_clarify_options(_Ans(["需要补充"]), None)
    if len(got_fb) != 3 or any(x.get("label") in ("选项A", "选项B", "选项C") for x in got_fb):
        problems.append(f"build_clarify_options 无配置回落不符: {got_fb}")
    if srv.build_clarify_options(_Ans([]), configured) != []:
        problems.append("build_clarify_options 无需追问时未返回空列表")

    html = INDEX_HTML.read_text(encoding="utf-8")
    for kw in ("clarify_options", "clarify-options", "自己输入分析目标",
               "chartWrap", "csvLink", "chart_svg", "csv_url", "lastContext",
               "getReader(", "ReadableStream", "newTopicBtn",
               'fetch("/api/ask/stream"', "新话题",
               "clarifyChk", "useDefaultBtn", "pendingClarify",
               "2025 年哪个月交易金额最高?",
               "envBar", "entityView", "copySqlBtn", "stopBtn", "ctxBar",
               "isComposing", "clearDetailPanels"):
        if kw not in html:
            problems.append(f"index.html 缺少交互钩子: {kw}")
    m_dom = DOMAIN_RE.search(html)
    if m_dom:
        problems.append(f"index.html 含券商域词: {m_dom.group(0)}")
    srv_src = SERVER_PY.read_text(encoding="utf-8")
    for kw in ("make_chart_svg", "make_csv", "csv_url", "context", "/api/ask/stream"):
        if kw not in srv_src:
            problems.append(f"server.py 缺少: {kw}")
    if 'b"0\\r\\n\\r\\n"' not in srv_src:
        problems.append("server.py 未发送 chunked 终止块 b\"0\\r\\n\\r\\n\"")
    if "agent_lock" in srv_src:
        problems.append("server.py 仍引用全局 agent_lock(会把并发问答串行化)")
    mlog = re.search(r"def log_message\(self, fmt, \*args\):(.*?)(?=\n    def |\nclass |\Z)",
                     srv_src, re.S)
    log_body = mlog.group(1) if mlog else ""
    if "urlparse(self.path).path" not in log_body or "fmt % args" in log_body:
        problems.append("server.py log_message 未改为只记录 path(不含 query)")
    app_src = (ROOT / "text2sql_demo" / "app.py").read_text(encoding="utf-8")
    for kw in ("bar_chart", "download_button"):
        if kw not in app_src:
            problems.append(f"app.py 缺少: {kw}")
    # 应用层不再反向依赖评测目录; 口径统一由 demo/enterprise_biz.json 提供
    app_core_src = (ROOT / "text2sql_demo" / "app_core.py").read_text(encoding="utf-8")
    for bad in ("run_eval", "benchmark"):
        if bad in app_core_src:
            problems.append(f"app_core.py 仍出现对 {bad} 的依赖/引用")
    q0 = "本轮问题"
    ctx1 = {"question": "上一问", "sql": "SELECT 1", "explanation": "上一轮结论"}
    want = ("【上一轮问题】上一问\n【上一轮 SQL】SELECT 1\n"
            "【上一轮结论】上一轮结论\n【本轮】本轮问题")
    if mod.format_followup_question(q0, None) != q0:
        problems.append("format_followup_question(None) 未原样返回")
    if mod.format_followup_question(q0, ctx1) != want:
        problems.append("format_followup_question(context) 拼接内容不符")
    if mod.format_followup_question(q0, {"sql": "SELECT 1"}, require_key="question") != q0:
        problems.append("format_followup_question 未保持 server 的 question 触发条件")
    if mod.format_followup_question(q0, {"question": "上一问"}, require_key="sql") != q0:
        problems.append("format_followup_question 未保持 app_core 的 sql 触发条件")
    # run_eval 的五份导出必须与唯一权威 JSON 完全相等
    rv = load_module("run_eval_ci", RUN_EVAL_PY)
    biz = json.loads(BIZ_JSON.read_text(encoding="utf-8"))
    for var, key in (("ENTERPRISE_BIZ", "biz_context"), ("SQL_HINTS", "sql_hints"),
                     ("CALIBER_ASSERTIONS", "caliber_assertions"),
                     ("SENSITIVE_COLUMNS", "sensitive_columns"), ("ENTITIES", "entities")):
        if getattr(rv, var) != biz.get(key):
            problems.append(f"run_eval.{var} 与 enterprise_biz.json[{key}] 不一致")
    # app_core 模块级向后兼容常量: app.py 直接引用 app_core.SQL_HINTS
    ac = load_module("app_core_ci", ROOT / "text2sql_demo" / "app_core.py")
    if not hasattr(ac, "SQL_HINTS") or not isinstance(ac.SQL_HINTS, dict):
        problems.append("app_core.SQL_HINTS 缺失或非 dict(向后兼容被破坏)")
    elif ac.SQL_HINTS != biz["sql_hints"]:
        problems.append("app_core.SQL_HINTS 与 enterprise_biz.json 不一致")
    if problems:
        for pr in problems:
            print(f"      {pr}")
        return False, f"交互层断言失败 {len(problems)} 处"
    return True, ("柱状/趋势折线图(含单点负对照)正确; 前端流式/新话题/模糊追问闭环钩子齐备; "
                  "服务端终止块与日志脱敏; app_core 无评测目录依赖且保留 SQL_HINTS 兼容常量; "
                  "followup 拼接与触发条件正确; run_eval 五导出与 enterprise_biz.json 同源")


def check_db_adapter():
    """数据库适配层断言: 默认 SQLite 委托原实现; 注入自定义 adapter 生效; 非 SQLite 串明确拒绝。"""
    mod = get_engine()
    lay = mod.db_adapter
    problems = []
    with tempfile.TemporaryDirectory(prefix="ci_adapter_") as tmp:
        db = Path(tmp) / "synth.db"
        build_synth_db(db)
        ag = mod.QueryAgent(str(db), "ci-stub-key", verbose=False, sample_rows=0)
        if getattr(ag.adapter, "name", "") != "sqlite":
            problems.append(f"默认 adapter 非 sqlite: {getattr(ag.adapter, chr(39)+chr(110)+chr(97)+chr(109)+chr(101)+chr(39), None)}")
        if ag.meta != mod.get_table_meta(str(db)):
            problems.append("默认 adapter table_meta 与既有实现不一致")
        if ag.schema != mod.build_schema(str(db), 0):
            problems.append("默认 adapter schema_text 与既有实现不一致")
        h, r, _ = ag._execute("SELECT COUNT(*) AS c FROM customers")
        if h != ["c"] or not r:
            problems.append(f"默认 adapter 执行异常: {h} {r}")
        class Fake:
            name = "fake"
            def table_meta(self):
                return {"t": ["id", "v"]}
            def schema_text(self, sample_rows=2, sensitive_columns=None, tables=None):
                return "-- fake"
            def run_query(self, sql, max_rows=100):
                return (["id", "v"], [(1, "a"), (2, "b")], False)
            def analyze_plan(self, sql):
                return {"used_index": True}
        fake = Fake()
        ag2 = mod.QueryAgent(str(db), "ci-stub-key", verbose=False, db_adapter=fake)
        if ag2.meta != {"t": ["id", "v"]}:
            problems.append("注入 adapter 未用于 table_meta")
        if ag2.schema != "-- fake":
            problems.append("注入 adapter 未用于 schema_text")
        _, r2, _ = ag2._execute("SELECT 1")
        if list(r2) != [(1, "a"), (2, "b")]:
            problems.append(f"注入 adapter 未用于 run_query: {r2}")
        if ag2._query_plan != {"used_index": True}:
            problems.append("注入 adapter 未用于 analyze_plan")
        if lay.make_adapter(None, fake) is not fake:
            problems.append("make_adapter 自定义分支未透传")
        try:
            lay.make_adapter("mysql://host/db")
            problems.append("非 SQLite 连接串未被拒绝(负对照)")
        except ValueError:
            pass
        if not isinstance(lay.make_adapter(str(db)), lay.SqliteAdapter):
            problems.append("make_adapter 未返回 SqliteAdapter")

        # 正对照: 默认 SQLite 下 RAG 的按表 schema 仍与 build_schema(tables=[t]) 逐字一致
        sliced_default = ag._short_schema(["customers"])
        if sliced_default != mod.build_schema(str(db), 0, None, tables=["customers"]):
            problems.append("默认 SQLite 的 RAG 按表 schema 与 build_schema 不一致")

        # RAG 模式必须经注入 adapter 按表取 schema, 且不得绕过 adapter 直连 sqlite3
        class RagFake:
            name = "rag-fake"

            def __init__(self):
                self.calls = []

            def table_meta(self):
                return {"customers": ["cust_id", "name", "region", "risk_level", "assets_amount"],
                        "orders": ["order_id", "cust_id", "amount", "order_date"]}

            def schema_text(self, sample_rows=0, sensitive_columns=None, tables=None):
                self.calls.append(None if tables is None else list(tables))
                return "-- rag-fake schema: " + ",".join(tables or ["<all>"])

            def run_query(self, sql, max_rows=100):
                return (["客户数"], [(2,)], False)

            def analyze_plan(self, sql):
                return {}

        rag_fake = RagFake()
        connects = []
        orig_connect = sqlite3.connect
        orig_chat = mod.llm_chat

        def spy_connect(*a, **kw):
            connects.append(a[:1])
            return orig_connect(*a, **kw)

        sqlite3.connect = spy_connect
        ag3 = ans3 = None
        ctx3, err3 = "", ""
        try:
            ag3 = mod.QueryAgent("mysql://ci/rag", "ci-stub-key", verbose=False,
                                 db_adapter=rag_fake, retrieve_mode="rag", rag_top_k=1)
            install_stub(mod)
            ans3 = ag3.run(SMOKE_QUESTION, clarify=False)
            ctx3 = ag3._ctx()
        except Exception as e:  # 绕过 adapter 时会去连假 DSN, 转成可读断言而不是 traceback
            err3 = f"{type(e).__name__}: {e}"
        finally:
            sqlite3.connect = orig_connect
            mod.llm_chat = orig_chat
        sliced_calls = [c for c in rag_fake.calls if c is not None]
        if err3:
            problems.append(f"RAG + 注入 adapter 运行异常: {err3}")
        if not sliced_calls:
            problems.append("RAG 模式未按表调用 adapter.schema_text(tables=...)(疑似绕过 adapter)")
        if ag3 is not None and sliced_calls and set(ag3._rag_tables) != {t for c in sliced_calls for t in c}:
            problems.append(f"按表 schema 的表与 RAG 召回不一致: {sliced_calls} vs {ag3._rag_tables}")
        if "-- rag-fake schema" not in ctx3:
            problems.append("RAG 提示词里的候选表 schema 未来自注入 adapter")
        if connects:
            problems.append(f"RAG 模式直连了 sqlite3.connect: {connects}")
        if ans3 is not None and (ans3.error or not (ans3.sql or "").strip()):
            problems.append(f"RAG + 注入 adapter 未跑通: error={ans3.error} sql={ans3.sql!r}")

        # 负对照: schema_text 不接 tables 的老式 adapter 不得崩溃, 也不得改去读 SQLite
        class LegacyFake:
            name = "legacy-fake"

            def __init__(self):
                self.calls = []

            def table_meta(self):
                return {"customers": ["cust_id", "name", "region", "risk_level", "assets_amount"],
                        "orders": ["order_id", "cust_id", "amount", "order_date"]}

            def schema_text(self, sample_rows=0, sensitive_columns=None):
                self.calls.append("full")
                return "-- legacy schema"

            def run_query(self, sql, max_rows=100):
                return (["客户数"], [(2,)], False)

            def analyze_plan(self, sql):
                return {}

        legacy = LegacyFake()
        connects2 = []
        orig_chat2 = mod.llm_chat

        def spy_connect2(*a, **kw):
            connects2.append(a[:1])
            return orig_connect(*a, **kw)

        sqlite3.connect = spy_connect2
        ag4 = ans4 = None
        ctx4, err4 = "", ""
        try:
            ag4 = mod.QueryAgent("mysql://ci/legacy", "ci-stub-key", verbose=False,
                                 db_adapter=legacy, retrieve_mode="rag", rag_top_k=1)
            install_stub(mod)
            ans4 = ag4.run(SMOKE_QUESTION, clarify=False)
            ctx4 = ag4._ctx()
        except Exception as e:
            err4 = f"{type(e).__name__}: {e}"
        finally:
            sqlite3.connect = orig_connect
            mod.llm_chat = orig_chat2
        if err4:
            problems.append(f"老式 adapter 在 RAG 模式下运行异常: {err4}")
        if len(legacy.calls) != 2:
            problems.append(f"老式 adapter 未做全库兜底/重复调用: calls={legacy.calls}")
        if "-- legacy schema" not in ctx4:
            problems.append("老式 adapter 的 schema 未被 RAG 提示词使用")
        if connects2:
            problems.append(f"老式 adapter 场景直连了 sqlite3.connect: {connects2}")
        if ans4 is not None and (ans4.error or not (ans4.sql or "").strip()):
            problems.append(f"老式 adapter 在 RAG 模式下未跑通: error={ans4.error}")

        # max_rows 必须真正透传(旧实现写死 100)
        _h1, _r1, _tr1 = ag.adapter.run_query(
            "SELECT cust_id FROM customers ORDER BY cust_id", max_rows=1)
        if len(_r1) != 1 or not _tr1:
            problems.append(f"SqliteAdapter max_rows 未生效: rows={_r1!r} truncated={_tr1}")

        # SQLite 超时熔断: 递归 CTE 必须在 1s 内被中断并给出可读错误
        slow_sql = ("WITH RECURSIVE cnt(x) AS (SELECT 1 UNION ALL "
                    "SELECT x+1 FROM cnt WHERE x<10000000) SELECT COUNT(*) FROM cnt")
        _t0 = time.time()
        try:
            ag.adapter.run_query(slow_sql, timeout_s=0.01)
            problems.append("SQLite 超时查询未被中断")
        except Exception as e:
            if "超时" not in str(e):
                problems.append(f"超时错误信息不清晰: {type(e).__name__}: {e}")
        _slow_elapsed = time.time() - _t0
        if _slow_elapsed >= 1.0:
            problems.append(f"超时中断耗时 {_slow_elapsed:.2f}s >= 1.0s")

        # 方言类属性 + AdapterQueryError 触发自修复(非 SQLite 提示词须含方言名)
        if lay.BaseAdapter.dialect != "sql" or lay.SqliteAdapter.dialect != "sqlite":
            problems.append("adapter dialect 类属性不符合约定")
        if ag._dialect_hint() != "":
            problems.append("SQLite 默认提示词被方言提示污染")

        class PgFake:
            name = "pg-fake"
            dialect = "postgresql"

            def __init__(self):
                self.calls = 0

            def table_meta(self):
                return mod.get_table_meta(str(db))

            def schema_text(self, sample_rows=0, sensitive_columns=None, tables=None):
                return "-- pg fake schema"

            def run_query(self, sql, max_rows=100):
                self.calls += 1
                if self.calls == 1:
                    raise lay.AdapterQueryError("column does not exist")
                return (["客户数"], [(2,)], False)

            def analyze_plan(self, sql):
                return {}

        pg = PgFake()
        captured = []
        orig_chat5 = mod.llm_chat
        install_stub(mod)
        _stub_chat = mod.llm_chat

        def cap_chat(system, user, api_key, max_tokens=1500):
            captured.append(user)
            return _stub_chat(system, user, api_key, max_tokens)

        mod.llm_chat = cap_chat
        pg_ans, pg_err = None, ""
        try:
            pg_agent = mod.QueryAgent("postgresql://ci/db", "ci-stub-key", verbose=False,
                                      db_adapter=pg)
            pg_ans = pg_agent.run(SMOKE_QUESTION, clarify=False)
        except Exception as e:
            pg_err = f"{type(e).__name__}: {e}"
        finally:
            mod.llm_chat = orig_chat5
        if pg_err:
            problems.append(f"postgresql adapter 修复链路异常: {pg_err}")
        elif pg_ans is not None:
            if pg_ans.error or not (pg_ans.sql or "").strip():
                problems.append(f"AdapterQueryError 未触发成功自修复: error={pg_ans.error}")
            if pg.calls < 2:
                problems.append(f"AdapterQueryError 未触发重试: calls={pg.calls}")
            if not any("修复后重试" in (e.detail or "") for e in pg_ans.trace.entries):
                problems.append("AdapterQueryError 未进入自动修复阶段")
            if not any("postgresql" in u for u in captured):
                problems.append("非 SQLite 方言提示词未包含 postgresql")

        # RAG 下 _repair_sql 必须复用 _ctx(): 只给召回表结构 + biz_context, 不泄漏全库 DDL
        class RagSchemaFake:
            name = "rag-schema-fake"
            dialect = "sqlite"

            def table_meta(self):
                return {"customers": ["cust_id", "region"],
                        "orders": ["order_id", "amount"]}

            def schema_text(self, sample_rows=0, sensitive_columns=None, tables=None):
                t = (tables or ["<all>"])[0]
                return f"CREATE TABLE {t} (-- fake);"

            def run_query(self, sql, max_rows=100):
                return (["cust_id"], [(1,)], False)

            def analyze_plan(self, sql):
                return {}

        rag_agent = mod.QueryAgent(str(db), "ci-stub-key", verbose=False,
                                   db_adapter=RagSchemaFake(),
                                   biz_context="客户区域: customers 表按 region 统计。",
                                   retrieve_mode="rag")
        rag_agent._rag_select("客户区域分布")
        repair_prompts = []
        orig_chat6 = mod.llm_chat

        def repair_stub(system, user, api_key, max_tokens=1500):
            repair_prompts.append(user)
            return "SELECT cust_id FROM customers"

        mod.llm_chat = repair_stub
        try:
            rag_agent._repair_sql("SELECT cust_id FROM customers WHERE bad=1",
                                  ValueError("no such column: bad"),
                                  mod.Understanding(summary="客户区域"), {})
        except Exception as e:
            problems.append(f"RAG 修复链路异常: {type(e).__name__}: {e}")
        finally:
            mod.llm_chat = orig_chat6
        if not repair_prompts:
            problems.append("RAG 修复未调用 LLM")
        else:
            _rp = repair_prompts[0]
            if "CREATE TABLE customers" not in _rp:
                problems.append("RAG 修复提示未包含召回表结构")
            if "客户区域: customers 表按 region 统计。" not in _rp:
                problems.append("RAG 修复提示未包含 biz_context")
            if "CREATE TABLE orders" in _rp:
                problems.append("RAG 修复提示泄漏了未召回表的 DDL")
    if problems:
        for p in problems:
            print(f"      {p}")
        return False, f"数据库适配层断言失败 {len(problems)} 处"
    return True, ("默认 SQLite 委托原实现; max_rows 透传与 truncated 正确; 超时熔断 <1s; "
                  "dialect 提示仅非 SQLite 注入; AdapterQueryError 触发一次自修复; "
                  "RAG 修复提示只含召回表+biz_context; 非 SQLite 串明确拒绝")


CHECKS = [
    ("syntax", "语法编译", check_syntax),
    ("deps", "导入与无第三方包断言", check_deps),
    ("decouple", "引擎解耦断言(无券商域词)", check_decouple),
    ("judge", "判定器冻结断言", check_judge),
    ("secret", "密钥泄露防线", check_secret),
    ("synth-smoke", "合成库 + 桩 LLM 端到端冒烟", check_synth_smoke),
    ("sse", "SSE 接口契约冒烟", check_sse),
    ("privacy", "受限字段屏蔽断言", check_privacy),
    ("entities", "实体识别与校验断言", check_entities),
    ("sql-ast", "SQL 编译器前端断言", check_sql_ast),
    ("query-plan", "查询计划与索引断言", check_query_plan),
    ("schema-rag", "RAG schema linking 召回断言", check_schema_rag),
    ("decompose", "任务分解(agentic 多步)断言", check_decompose),
    ("concurrency", "多线程并发隔离断言", check_concurrency),
    ("ui", "交互层(图表/导出)断言", check_ui),
    ("db-adapter", "数据库适配层断言", check_db_adapter),
]


def main(argv=None):
    ap = argparse.ArgumentParser(description="M11 CI 自动校验(纯标准库, 零 LLM 调用)")
    ap.add_argument("--only", default=None, help="只跑指定检查项, 逗号分隔(如 deps,judge)")
    ap.add_argument("--list", action="store_true", help="列出检查项 id")
    ap.add_argument("--print-judge-hash", action="store_true",
                    help="打印判定器区域 sha256(维护 JUDGE_REGION_SHA256 冻结常量用)")
    args = ap.parse_args(argv)

    if args.list:
        for cid, desc, _ in CHECKS:
            print(f"{cid:12s} {desc}")
        return 0
    if args.print_judge_hash:
        print(judge_region_sha256())
        return 0

    wanted = None
    if args.only:
        wanted = [c.strip() for c in args.only.split(",") if c.strip()]
        unknown = [c for c in wanted if c not in {cid for cid, _, _ in CHECKS}]
        if unknown:
            ap.error(f"未知检查项: {unknown}(可选: {[c for c, _, _ in CHECKS]})")

    print("== M11 CI 自动校验(纯标准库, 零第三方依赖, 零真实 LLM 调用) ==")
    print(f"仓库根: {ROOT}")
    t0 = time.time()
    failures = []
    for cid, desc, fn in CHECKS:
        if wanted and cid not in wanted:
            continue
        try:
            ok, summary = fn()
        except Exception as e:  # 检查本身炸了也算 FAIL, 不带崩整个脚本
            traceback.print_exc()
            ok, summary = False, f"检查自身异常: {type(e).__name__}: {e}"
        print(f"[{'OK' if ok else 'FAIL'}] {cid:<11} {desc} —— {summary}")
        if not ok:
            failures.append(cid)

    n_run = len(wanted) if wanted else len(CHECKS)
    print(f"-- 共跑 {n_run} 项, 失败 {len(failures)} 项, 用时 {time.time() - t0:.2f}s --")
    if failures:
        print(f"CI 校验未通过: {failures}")
        return 1
    print("CI 校验全部通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
