# -*- coding: utf-8 -*-
"""SQL 编译器前端(纯标准库): 词法 -> 语句结构 AST -> 表/列/只读语义。
覆盖 SQLite SELECT/WITH/EXPLAIN 子集, 服务于: 更严谨的只读校验 / SQL 级真实表列校验 / 表列引用与输出列血缘。零第三方依赖。
"""
import re
from dataclasses import dataclass, field

QUOTE = chr(39)
KEYWORDS = {
    "SELECT", "WITH", "RECURSIVE", "AS", "FROM", "WHERE", "GROUP", "BY", "HAVING", "ORDER",
    "LIMIT", "OFFSET", "JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "FULL", "CROSS", "ON",
    "USING", "UNION", "ALL", "DISTINCT", "EXPLAIN", "QUERY", "PLAN", "AND", "OR", "NOT",
    "IN", "IS", "NULL", "LIKE", "BETWEEN", "CASE", "WHEN", "THEN", "ELSE", "END", "OVER",
    "PARTITION", "ASC", "DESC", "DELETE", "UPDATE", "INSERT", "REPLACE", "VALUES", "CREATE",
    "DROP", "ALTER", "PRAGMA", "ATTACH", "DETACH", "INTERSECT", "EXCEPT", "CAST", "TRUE", "FALSE",
    # CAST 类型名与窗口边界关键字: 不作为列引用, 避免被误判为裸列名。
    "INTEGER", "INT", "REAL", "TEXT", "NUMERIC", "BLOB", "VARCHAR", "FLOAT", "DOUBLE",
    "DECIMAL", "BOOLEAN", "DATE", "DATETIME", "TIMESTAMP", "ROWS", "RANGE", "PRECEDING",
    "FOLLOWING", "UNBOUNDED", "CURRENT", "ROW", "NULLS", "FIRST", "LAST", "FILTER", "WINDOW",
}


class SqlParseError(ValueError):
    pass


@dataclass
class Token:
    kind: str
    text: str
    up: str
    pos: int


_ID_START = re.compile(r"[A-Za-z_\u4e00-\u9fff]")
_ID_CONT = re.compile(r"[A-Za-z0-9_$\u4e00-\u9fff]")


def tokenize(sql: str) -> list:
    toks, i, n = [], 0, len(sql)
    while i < n:
        c = sql[i]
        if c.isspace():
            i += 1
            continue
        if c == "-" and sql[i:i + 2] == "--":
            j = sql.find("\n", i)
            i = n if j < 0 else j + 1
            continue
        if c == "/" and sql[i:i + 2] == "/*":
            j = sql.find("*/", i + 2)
            i = n if j < 0 else j + 2
            continue
        if c in (QUOTE, chr(34), chr(96), "["):
            close = "]" if c == "[" else c
            j, buf, closed = i + 1, [], False
            while j < n:
                if sql[j] == close:
                    if close != "]" and j + 1 < n and sql[j + 1] == close:
                        buf.append(close)
                        j += 2
                        continue
                    closed = True
                    break
                buf.append(sql[j])
                j += 1
            if not closed:
                raise SqlParseError("未闭合的字符串/引用标识符")
            if c == QUOTE:
                toks.append(Token("string", sql[i:j + 1], "", i))
            else:
                text = "".join(buf)
                toks.append(Token("ident", text, text.upper(), i))
            i = j + 1
            continue
        if c.isdigit() or (c == "." and i + 1 < n and sql[i + 1].isdigit()):
            m = re.match(r"[0-9]+(\.[0-9]+)?([eE][+-]?[0-9]+)?", sql[i:])
            toks.append(Token("number", m.group(0), "", i))
            i += len(m.group(0))
            continue
        if _ID_START.match(c):
            j = i + 1
            while j < n and _ID_CONT.match(sql[j]):
                j += 1
            text = sql[i:j]
            up = text.upper()
            toks.append(Token("keyword" if up in KEYWORDS else "ident", text, up, i))
            i = j
            continue
        two = sql[i:i + 2]
        if two in ("<=", ">=", "<>", "!=", "||"):
            toks.append(Token("punct", two, two, i))
            i += 2
            continue
        if c in "(),.;*+-/%=<>":
            toks.append(Token("punct", c, c, i))
            i += 1
            continue
        raise SqlParseError("无法识别的字符: " + c)
    return toks


@dataclass
class SelectItem:
    text: str = ""
    alias: str = ""
    star: bool = False
    # 裸 * 为空串; t.* / db.t.* 记录星号前的限定词(用于精确 star_tables)。
    star_qualifier: str = ""
    refs: list = field(default_factory=list)


@dataclass
class Statement:
    kind: str = ""
    read_only: bool = False
    ctes: list = field(default_factory=list)
    tables: list = field(default_factory=list)
    items: list = field(default_factory=list)
    refs: list = field(default_factory=list)
    limit: object = None
    # 当前层 FROM 是否引用了 CTE 名; 用于避免把 CTE 输出列错误归到唯一真实表。
    uses_cte: bool = False
    # 该语句(含 CTE 体/嵌套子查询)里被 SELECT * / t.* 通配覆盖的真实表(去重保序)。
    # 供上层做"受限表禁止 SELECT *"校验; 不影响 table_names/column_refs 的返回。
    star_tables: list = field(default_factory=list)


_CLAUSE_KWS = ("FROM", "WHERE", "GROUP", "HAVING", "ORDER", "LIMIT", "UNION", "INTERSECT", "EXCEPT", "WINDOW")


def _match_paren(toks, start):
    depth = 0
    for k in range(start, len(toks)):
        if toks[k].text == "(":
            depth += 1
        elif toks[k].text == ")":
            depth -= 1
            if depth == 0:
                return k
    raise SqlParseError("括号不匹配")


def _split_clauses(toks):
    out, cur, buf, depth = {}, "SELECT", [], 0
    i = 0
    while i < len(toks):
        t = toks[i]
        if t.text == "(":
            depth += 1
        elif t.text == ")":
            depth -= 1
        if depth == 0 and t.kind == "keyword" and t.up in _CLAUSE_KWS:
            if buf:
                out[cur] = buf
            name = t.up
            if name in ("GROUP", "ORDER") and i + 1 < len(toks) and toks[i + 1].up == "BY":
                i += 1
            cur, buf = name, []
            i += 1
            continue
        buf.append(t)
        i += 1
    if buf:
        out[cur] = buf
    return out


def _at(toks, i, up):
    return i < len(toks) and toks[i].kind == "keyword" and toks[i].up == up


def parse_statement(sql, _inherited_ctes=None):
    toks = tokenize(sql) if isinstance(sql, str) else list(sql)
    stmt = Statement()
    # 嵌套子查询可引用外层 CTE 名: 继承进来的名字只用于"不当成真实表", 不写回外层 Statement。
    stmt.ctes = list(_inherited_ctes or [])
    cte_tables, cte_refs = [], []
    i = 0
    if _at(toks, i, "EXPLAIN"):
        i += 1
        if _at(toks, i, "QUERY"):
            i += 1
        if _at(toks, i, "PLAN"):
            i += 1
    if _at(toks, i, "WITH"):
        i += 1
        if _at(toks, i, "RECURSIVE"):
            i += 1
        while True:
            if i >= len(toks) or toks[i].kind != "ident":
                raise SqlParseError("CTE 名称非法")
            stmt.ctes.append(toks[i].text)
            i += 1
            if i < len(toks) and toks[i].text == "(":
                i = _match_paren(toks, i) + 1
            if not _at(toks, i, "AS") or i + 1 >= len(toks) or toks[i + 1].text != "(":
                raise SqlParseError("CTE 缺少 AS(...)")
            j = _match_paren(toks, i + 1)
            sub = parse_statement(toks[i + 2:j], list(stmt.ctes))
            if sub.kind != "select":
                raise SqlParseError("CTE 体内不是只读 SELECT")
            # CTE 体内的单表列引用先落到真实表, 外层合并后才能做真实列校验。
            _qualify_single_table(sub)
            cte_names = {c.lower() for c in stmt.ctes}
            for x in sub.tables:
                if x.lower() not in cte_names and x not in cte_tables:
                    cte_tables.append(x)
            cte_refs.extend(sub.refs)
            # CTE 体内的 SELECT * 也要上报给外层: 受限表禁止通配投影。
            for x in sub.star_tables:
                if x not in stmt.star_tables:
                    stmt.star_tables.append(x)
            i = j + 1
            if i < len(toks) and toks[i].text == ",":
                i += 1
                continue
            break
    if i >= len(toks):
        raise SqlParseError("SQL 为空")
    t = toks[i]
    if t.kind == "keyword" and t.up in ("SELECT", "VALUES"):
        stmt.kind, stmt.read_only = "select", True
        _parse_select(toks[i:], stmt)
        # CTE 体的表/列引用属于整条语句: 外层 _parse_select 不能把它们覆盖丢弃。
        for x in cte_tables:
            if x not in stmt.tables:
                stmt.tables.append(x)
        stmt.refs = _dedup(stmt.refs + cte_refs)
    elif t.kind == "keyword" and t.up in ("DELETE", "UPDATE", "INSERT", "REPLACE"):
        stmt.kind = "write"
    else:
        stmt.kind = "other"
    return stmt


_SET_OPS = ("UNION", "INTERSECT", "EXCEPT")


def _split_setops(toks):
    """按顶层集合操作符拆分分支; 括号内的 UNION 等不拆, 留给子查询递归处理。"""
    out, cur, depth, after_op = [], [], 0, False
    for t in toks:
        if t.text == "(":
            depth += 1
        elif t.text == ")":
            depth -= 1
        if after_op:
            after_op = False
            if t.kind == "keyword" and t.up in ("ALL", "DISTINCT"):
                continue
        if depth == 0 and t.kind == "keyword" and t.up in _SET_OPS:
            out.append(cur)
            cur = []
            after_op = True
            continue
        cur.append(t)
    out.append(cur)
    return out


def _parse_select(toks, stmt):
    """解析一条 SELECT/VALUES(含 UNION/INTERSECT/EXCEPT 复合查询)。

    每个分支必须本身是只读 SELECT/VALUES; 分支的 tables/refs 去重保序合并,
    输出列(items)取第一个分支, LIMIT 取最后一个声明了 LIMIT 的分支。
    """
    branches = _split_setops(toks)
    if len(branches) == 1:
        _parse_branch(branches[0], stmt)
        _qualify_single_table(stmt)
        return
    tables, refs, first_items, limit, stars = [], [], None, None, []
    for br in branches:
        sub = Statement(ctes=list(stmt.ctes))
        _parse_branch(br, sub)
        if sub.kind != "select" or not sub.read_only:
            raise SqlParseError("集合操作分支不是只读 SELECT")
        _qualify_single_table(sub)
        if first_items is None:
            first_items = sub.items
        for t in sub.tables:
            if t not in tables:
                tables.append(t)
        refs.extend(sub.refs)
        for t in sub.star_tables:
            if t not in stars:
                stars.append(t)
        if sub.limit is not None:
            limit = sub.limit
    stmt.tables = tables
    stmt.items = first_items or []
    stmt.refs = _dedup(refs)
    stmt.limit = limit
    for t in stars:  # 保留 parse_statement 已汇总的 CTE 体内 star
        if t not in stmt.star_tables:
            stmt.star_tables.append(t)


def _parse_branch(toks, stmt):
    if not toks:
        raise SqlParseError("集合操作分支为空")
    t = toks[0]
    if t.kind == "keyword" and t.up == "SELECT":
        stmt.kind, stmt.read_only = "select", True
        _parse_select_branch(toks[1:], stmt)
    elif t.kind == "keyword" and t.up == "VALUES":
        stmt.kind, stmt.read_only = "select", True
    elif t.kind == "keyword" and t.up == "WITH":
        sub = parse_statement(toks, list(stmt.ctes))
        if sub.kind != "select" or not sub.read_only:
            raise SqlParseError("集合操作分支不是只读 SELECT")
        stmt.kind, stmt.read_only = "select", True
        stmt.ctes = list(sub.ctes)
        stmt.tables = list(sub.tables)
        stmt.items = list(sub.items)
        stmt.refs = list(sub.refs)
        stmt.limit = sub.limit
        stmt.uses_cte = sub.uses_cte
        stmt.star_tables = list(sub.star_tables)
    else:
        raise SqlParseError("集合操作分支不是只读 SELECT/VALUES: " + t.text)


def _parse_select_branch(toks, stmt):
    cl = _split_clauses(toks)
    head = cl.pop("SELECT", [])
    if head and head[0].kind == "keyword" and head[0].up in ("DISTINCT", "ALL"):
        head = head[1:]
    tables, alias, from_refs, from_stars, uses_cte = _from(cl.get("FROM", []), stmt.ctes)
    stmt.tables = tables
    stmt.uses_cte = uses_cte
    items = _items(head, alias, stmt.ctes)
    stmt.items = items
    # SELECT * / t.* 只覆盖本层 FROM 作用域的表; 更深层由子查询自己汇报后并入。
    for t in from_stars:
        if t not in stmt.star_tables:
            stmt.star_tables.append(t)
    for it in items:
        if not it.star:
            continue
        if it.star_qualifier:
            target = alias.get(it.star_qualifier.lower(), it.star_qualifier)
            if target and target not in stmt.star_tables:
                stmt.star_tables.append(target)
        else:
            for t in tables:
                if t not in stmt.star_tables:
                    stmt.star_tables.append(t)
    refs = list(from_refs)
    for it in items:
        refs.extend(it.refs)
    for key in ("WHERE", "HAVING", "GROUP", "ORDER", "ON"):
        refs.extend(_refs(cl.get(key, []), alias, stmt.ctes))
    stmt.refs = _dedup(refs)
    # 嵌套子查询: SELECT 列表 / WHERE / HAVING / GROUP / ORDER。
    # FROM/ON/JOIN 里的子查询已在 _from 内递归解析并合并, 这里不重复扫描。
    for part in (head, cl.get("WHERE", []), cl.get("HAVING", []),
                 cl.get("GROUP", []), cl.get("ORDER", [])):
        sub_tables, sub_refs, sub_stars = _collect_subqueries(part, stmt.ctes)
        for t in sub_tables:
            if t not in stmt.tables:
                stmt.tables.append(t)
        for t in sub_stars:
            if t not in stmt.star_tables:
                stmt.star_tables.append(t)
        if sub_refs:
            stmt.refs = _dedup(stmt.refs + sub_refs)
    lim = cl.get("LIMIT", [])
    if lim and lim[0].kind == "number":
        stmt.limit = int(lim[0].text)


def _qualify_single_table(stmt):
    """子查询只有一张真实表时, 把未限定列名落到该表上, 供上层做真实列校验。

    多表时保持 (None, 列) 原样(不猜归属); 只引用 CTE 时没有真实表可落;
    输出列别名(GROUP/ORDER/HAVING 可引用)不参与列校验。
    """
    if len(stmt.tables) != 1 or stmt.uses_cte:
        return
    tname = stmt.tables[0]
    aliases = {it.alias.lower() for it in stmt.items if it.alias}
    stmt.refs = [(tname, c) if tbl is None and c.lower() not in aliases else (tbl, c)
                 for tbl, c in stmt.refs]


def _collect_subqueries(toks, ctes):
    """递归解析括号内以 SELECT/WITH 开头的子查询, 返回 (tables, refs, star_tables)。

    整段括号一次跳过, 更深的子查询由 parse_statement 内部继续递归。
    """
    tables, refs, stars = [], [], []
    cset = {c.lower() for c in ctes}
    i, n = 0, len(toks)
    while i < n:
        t = toks[i]
        if t.text == "(":
            j = _match_paren(toks, i)
            nxt = toks[i + 1] if i + 1 < n else None
            if nxt is not None and nxt.kind == "keyword" and nxt.up in ("SELECT", "WITH"):
                sub = parse_statement(toks[i + 1:j], list(ctes))
                if sub.kind != "select" or not sub.read_only:
                    raise SqlParseError("子查询不是只读 SELECT")
                _qualify_single_table(sub)
                for x in sub.tables:
                    if x.lower() not in cset and x not in tables:
                        tables.append(x)
                refs.extend(sub.refs)
                for x in sub.star_tables:
                    if x not in stars:
                        stars.append(x)
                i = j + 1
                continue
        i += 1
    return tables, refs, stars


def _items(toks, alias, ctes):
    out, buf, depth = [], [], 0
    for t in toks:
        if t.text == "(":
            depth += 1
        elif t.text == ")":
            depth -= 1
        if t.text == "," and depth == 0:
            if buf:
                out.append(_item(buf, alias, ctes))
            buf = []
        else:
            buf.append(t)
    if buf:
        out.append(_item(buf, alias, ctes))
    return out


def _item(seg, alias, ctes):
    text = " ".join(t.text for t in seg)
    # 只有通配投影(* / t.* / db.t.*)才算 star; COUNT(*) 等函数参数里的 * 不是通配列。
    star = ((len(seg) == 1 and seg[0].text == "*")
            or (len(seg) >= 3 and len(seg) % 2 == 1 and seg[-1].text == "*"
                and all(seg[i].text == "." for i in range(1, len(seg), 2))))
    star_qualifier = ""
    if star and len(seg) >= 3:
        star_qualifier = seg[-3].text
    name = ""
    k = len(seg) - 1
    if k >= 0 and seg[k].kind == "ident":
        if k >= 1 and seg[k - 1].kind == "keyword" and seg[k - 1].up == "AS":
            name = seg[k].text
            seg = seg[:k - 1]
        elif k >= 1 and seg[k - 1].text != ".":
            name = seg[k].text
            seg = seg[:k]
    return SelectItem(text=text, alias=name, star=star, star_qualifier=star_qualifier,
                      refs=_refs(seg, alias, ctes))


def _dedup(refs):
    seen, out = set(), []
    for r in refs:
        if not r or r in seen:
            continue
        seen.add(r)
        out.append(r)
    return out


def _from(toks, ctes):
    tables, alias, refs, stars = [], {}, [], []
    on_segments = []
    cur_on = None
    uses_cte = False
    cset = {c.lower() for c in ctes}
    join_boundary = ("JOIN", "LEFT", "RIGHT", "INNER", "OUTER", "FULL", "CROSS", "NATURAL")
    expect, just_table, derived, i = True, False, False, 0
    while i < len(toks):
        t = toks[i]
        if t.kind == "keyword" and t.up == "ON":
            if cur_on is not None:
                on_segments.append(cur_on)
            cur_on = []
            just_table, derived = False, False
            i += 1
            continue
        if cur_on is not None:
            if (t.kind == "keyword" and t.up in join_boundary) or t.text == ",":
                on_segments.append(cur_on)
                cur_on = None
            else:
                cur_on.append(t)
                i += 1
                continue
        if t.text == "(":
            j = _match_paren(toks, i)
            nxt = toks[i + 1] if i + 1 < len(toks) else None
            if nxt is not None and nxt.kind == "keyword" and nxt.up in ("SELECT", "WITH"):
                sub = parse_statement(toks[i + 1:j], list(ctes))
                if sub.kind != "select" or not sub.read_only:
                    raise SqlParseError("FROM 子查询不是只读 SELECT")
                _qualify_single_table(sub)
                for x in sub.tables:
                    if x.lower() not in cset and x not in tables:
                        tables.append(x)
                refs.extend(sub.refs)
                for x in sub.star_tables:
                    if x not in stars:
                        stars.append(x)
            i = j + 1
            expect, just_table, derived = False, True, True
            continue
        if t.kind == "keyword" and t.up in ("FROM", "JOIN", "NATURAL"):
            expect, just_table, derived = True, False, False
            i += 1
            continue
        if t.kind == "keyword" and t.up == "AS" and just_table:
            i += 1
            if i < len(toks) and toks[i].kind == "ident":
                # 派生表别名不登记成"指向某张内层表"的别名: 避免把内层表误当外层表校验列。
                if not derived:
                    alias[toks[i].text.lower()] = tables[-1] if tables else ""
                i += 1
            just_table, derived = False, False
            continue
        if t.kind == "keyword" and t.up in ("LEFT", "RIGHT", "INNER", "OUTER", "FULL", "CROSS", "ON", "USING", "AS"):
            just_table, derived = False, False
            i += 1
            continue
        if t.text == ",":
            expect, just_table, derived = True, False, False
            i += 1
            continue
        if expect and t.kind == "ident":
            name = t.text
            if name.lower() not in cset:
                tables.append(name)
            else:
                uses_cte = True
            expect, just_table, derived = False, True, False
            i += 1
            continue
        if just_table and t.kind == "ident":
            if not derived:
                alias[t.text.lower()] = tables[-1] if tables else ""
            just_table, derived = False, False
            i += 1
            continue
        just_table, derived = False, False
        i += 1
    if cur_on is not None:
        on_segments.append(cur_on)

    # ON 条件在别名表全部建立后再解析, 避免先引用后定义导致列归属丢失。
    for seg in on_segments:
        refs.extend(_refs(seg, alias, ctes))
        sub_tables, sub_refs, sub_stars = _collect_subqueries(seg, ctes)
        for x in sub_tables:
            if x.lower() not in cset and x not in tables:
                tables.append(x)
        refs.extend(sub_refs)
        for x in sub_stars:
            if x not in stars:
                stars.append(x)
    return tables, alias, refs, stars, uses_cte


def _refs(toks, alias, ctes):
    out, i, n = [], 0, len(toks)
    cset = {c.lower() for c in ctes}
    while i < n:
        t = toks[i]
        if t.text == "(":
            # 子查询整体跳过: 内层表/列由子查询自己解析并合并, 避免把内层表名当外层列。
            nxt = toks[i + 1] if i + 1 < n else None
            if nxt is not None and nxt.kind == "keyword" and nxt.up in ("SELECT", "WITH"):
                i = _match_paren(toks, i) + 1
                continue
        if t.kind == "ident":
            nxt = toks[i + 1] if i + 1 < n else None
            if nxt and nxt.text == ".":
                third = toks[i + 2] if i + 2 < n else None
                if third and third.kind == "ident":
                    out.append((alias.get(t.text.lower(), t.text), third.text))
                    i += 3
                    continue
                if third and third.text == "*":
                    i += 3
                    continue
            prv = toks[i - 1] if i > 0 else None
            if prv and prv.text == ".":
                i += 1
                continue
            if nxt and nxt.text == "(":
                i += 1
                continue
            if t.up in KEYWORDS or t.text.lower() in cset:
                i += 1
                continue
            out.append((None, t.text))
        i += 1
    return out


def parse(sql):
    return parse_statement(sql)


def table_names(stmt):
    return list(stmt.tables)


def column_refs(stmt):
    return list(stmt.refs)


def select_aliases(stmt):
    return [it.alias for it in stmt.items if it.alias]


def output_columns(stmt):
    return [it.alias or it.text for it in stmt.items]
