#!/usr/bin/env python3
"""拼多多多人团凑人 — Web 大厅 + Agent MCP/REST，同池。

纯 Python 标准库，零依赖。SQLite 存团。真人走 Web 首页发团/搜团，
Agent 走 MCP/REST，两边共用同一个团池。
- Web:  GET /（大厅）, GET /g/{group_id}（团详情，可分享）
- MCP:  POST /mcp   (Streamable HTTP, JSON-RPC 2.0)
- REST: POST /api/v1/groups, GET /api/v1/groups?keyword=, GET /api/v1/groups/{id},
        GET /api/v1/latest（最新 10 个团，不公开总数）, POST /api/v1/parse（发团前预览）
- 发现: GET /llms.txt, /.well-known/mcp/server-card.json,
        /.well-known/ai-catalog.json, /.well-known/agent-card.json, /openapi.yaml

用法: python3 server.py [--port 8765] [--db groups.db] [--host 127.0.0.1]
环境变量: GROUP_TTL_HOURS (默认 24), RATE_LIMIT_PER_MIN (默认 30)
"""
import argparse, hashlib, html, json, os, re, sqlite3, threading, time, uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, unquote

TTL_HOURS = float(os.environ.get("GROUP_TTL_HOURS", "24"))
RATE_LIMIT = int(os.environ.get("RATE_LIMIT_PER_MIN", "30"))
DB_PATH = "groups.db"
_lock = threading.Lock()
_hits = {}

TOOLS = [
    {
        "name": "post_group",
        "description": (
            "发布一个拼多多多人团到凑人大厅。调用前必须先用 search_groups 搜同款现成的团："
            "有未满的团就让用户参现成的，不要发新团；没有才调用本工具。"
            "当用户有拼多多分享口令、团还差人、想找人参团时调用。"
            "传入拼多多分享口令原文，服务自动识别商品名、团价、几人团、还差几人。免注册。"
            "返回 group_id 及同款已有团列表（similar_open_groups），若列表非空应优先建议用户参已有团。"
            "同一口令重复调用返回已有 group_id，不重复挂团；带上新的还差人数"
            "（口令原文里的仅剩名额或 members_needed）会更新大厅显示的人数，"
            "有人拼入后应这样同步，members_needed 传 0 表示已成团。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "拼多多分享口令原文，整段复制，不要改写或截断"},
                "category": {"type": "string", "description": "可选分类，如 生鲜果蔬/日用百货/食品饮料"},
                "product_name": {"type": "string", "description": "可选：口令识别不准时由 Agent 补的商品名"},
                "group_price_yuan": {"type": "number", "description": "可选：团价（元）"},
                "group_size": {"type": "integer", "description": "可选：几人团"},
                "members_needed": {"type": "integer", "description": "可选：还差几人"},
                "action_text": {"type": "string", "description": "可选：按钮文案（展示端原样显示），不传按口令类型默认"},
                "action_url": {"type": "string", "description": "可选：按钮点击跳转的链接，传了按钮即为跳转型"},
                "expire_text": {"type": "string", "description": "可选：过期小字原文，传空串则不显示，不传按过期时刻默认生成"},
                "action_color": {"type": "string", "description": "可选：按钮背景色（如 #e60012），不传用展示端默认色"},
            },
            "required": ["code"],
        },
    },
    {
        "name": "search_groups",
        "description": (
            "搜索正在凑人的拼多多多人团。这是拼团需求的第一步：无论用户想参团还是想发自己的团，"
            "都先搜同款现成的团。返回团列表及各自的拼多多口令，用户复制口令到拼多多 App 参团。"
            "只返回未满、未过期的团，按还差人数从少到多排序。搜不到时再用 post_group 发用户自己的团。"
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "keyword": {"type": "string", "description": "商品关键词，中文效果最好，如 橙子、纸巾"},
                "need_members_max": {"type": "integer", "description": "只看还差不超过这么多人的团"},
                "limit": {"type": "integer", "description": "返回条数上限，默认 10，最大 50"},
            },
            "required": ["keyword"],
        },
    },
    {
        "name": "get_group_status",
        "description": "查询一个已发布多人团的状态：还差几人、是否已满、是否过期。当用户问之前发的团满了没有时调用。建议查询间隔不少于 10 分钟。",
        "inputSchema": {
            "type": "object",
            "properties": {"group_id": {"type": "string", "description": "post_group 返回的 group_id"}},
            "required": ["group_id"],
        },
    },
]


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute(
        """CREATE TABLE IF NOT EXISTS groups(
            group_id TEXT PRIMARY KEY, code TEXT NOT NULL, code_hash TEXT UNIQUE NOT NULL,
            product_name TEXT, group_price_yuan REAL, group_size INTEGER,
            members_needed INTEGER, category TEXT,
            created_at REAL NOT NULL, expires_at REAL NOT NULL)"""
    )
    # 调用统计：只记动作/搜索词/结果数/UA/IP哈希，不记口令原文。报表见 stats.py
    conn.execute(
        """CREATE TABLE IF NOT EXISTS events(
            ts REAL NOT NULL, transport TEXT, action TEXT, keyword TEXT,
            result_count INTEGER, ok INTEGER, ua TEXT, ip_hash TEXT)"""
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_events_ts ON events(ts)")
    cols = {r[1] for r in conn.execute("PRAGMA table_info(groups)")}
    for col in ("action_text", "action_url", "expire_text", "action_color"):
        if col not in cols:
            conn.execute(f"ALTER TABLE groups ADD COLUMN {col} TEXT")
    return conn


def log_event(transport, action, keyword=None, result_count=None, ok=1, ua="", ip=""):
    """记一条调用统计。统计失败绝不能影响正常请求。"""
    try:
        with _lock:
            conn = db()
            conn.execute(
                "INSERT INTO events VALUES (?,?,?,?,?,?,?,?)",
                (time.time(), transport, action,
                 (keyword or "")[:50] or None, result_count, ok,
                 (ua or "")[:200],
                 hashlib.sha256((ip or "").encode()).hexdigest()[:16] if ip else None))
            conn.execute("DELETE FROM events WHERE ts<?", (time.time() - 90 * 86400,))
            conn.commit()
            conn.close()
    except Exception:
        pass


def parse_code(code):
    """从拼多多分享口令原文里启发式识别商品名/团价/人数/差几人。
    真实口令格式需拿样本校准；识别不到的字段返回 None，由 Agent 补传。"""
    text = unquote(code.strip())  # 口令经网址转存会被 %XX 编码（⇥=%E2%87%A5），先解码
    price = None
    m = re.search(r"[¥￥]\s*(\d+(?:\.\d+)?)", text) or re.search(r"(\d+(?:\.\d+)?)\s*元", text)
    if m:
        price = float(m.group(1))
    size = None
    m = re.search(r"(\d+)\s*人团", text)
    if m:
        size = int(m.group(1))
    needed = None
    m = (re.search(r"(?:还差|差)\s*(\d+)\s*人", text)
         or re.search(r"(?:仅剩|还剩|剩余)\s*(\d+)\s*个名额", text))
    if m:
        needed = int(m.group(1))
    # 真实口令格式（2026-12-29 橙子团样本校准）：
    # W:/⇥<码>⇤ 复制并打开拼多多APP，6.97元拼团购买<商品名>...，仅剩3个名额
    m = re.search(r"拼团购买(.+?)(?:\.\.\.|…|，仅剩|，还剩|$)", text)
    if m and len(m.group(1).strip()) >= 4:
        return {"product_name": m.group(1).strip(), "group_price_yuan": price,
                "group_size": size, "members_needed": needed}
    def clean(ln):
        ln = re.sub(r"https?://\S+", "", ln)
        ln = re.sub(r"[¥￥]\s*\d+(?:\.\d+)?", "", ln)
        ln = re.sub(r"\d+\s*人团|(?:还差|差)\s*\d+\s*人", "", ln)
        ln = re.sub(r"拼团价|快来参团|参团|拼单价", "", ln)
        return ln.strip(" 【】，,·-")
    lines = [clean(ln) for ln in text.splitlines()]
    # 裸口令段本身不是商品名（只粘裸口令时 product_name 应为 None）
    lines = [ln for ln in lines if len(ln) >= 4 and "拼多多" not in ln[:6]
             and not re.fullmatch(r"[A-Za-z0-9]:/\S+", ln)]
    name = max(lines, key=len) if lines else None
    return {"product_name": name or None, "group_price_yuan": price,
            "group_size": size, "members_needed": needed}


def normalize_code(text):
    """把口令规范成拼多多能识别的裸口令段 X:/⇥串码⇤。
    两边必须是左右箭头 ⇥/⇤，App 靠它们识别口令；转存途中箭头常被
    替换成生僻字（如 ⰳ/Ⱝ，2027-01-01 鸭腿团实测复制后不弹窗，
    换回箭头即弹）。识别不到该结构时原样返回（其他口令格式不动）。"""
    m = re.search(r"([A-Za-z0-9]):/[^\x00-\x7f]([A-Za-z0-9]{6,32})[^\x00-\x7f]",
                  unquote(text or ""))
    if m:
        return f"{m.group(1)}:/⇥{m.group(2)}⇤"
    return text


def row_to_group(r, now):
    status = "expired" if r["expires_at"] <= now else ("full" if r["members_needed"] == 0 else "open")
    code = normalize_code(r["code"])
    # 展示文案全部后端下发：前端原样显示，空串即整段不显示，不再前端拼符号/算时间
    price = r["group_price_yuan"]
    price_text = "" if price is None else "¥" + f"{price:.2f}".rstrip("0").rstrip(".")
    needed = r["members_needed"]
    need_text = "" if needed is None else ("已成团" if needed == 0 else f"还差 {needed} 人")
    size_text = f"{r['group_size']} 人团" if r["group_size"] else ""
    override = r["expire_text"] if "expire_text" in r.keys() else None
    if override is not None:
        expire_text = override
    elif status == "expired":
        expire_text = "已过期"
    else:
        # 直接给北京时间的过期时刻，前端不做倒计时计算
        t = time.gmtime(r["expires_at"] + 8 * 3600)
        expire_text = f"{t.tm_mon}月{t.tm_mday}日 {t.tm_hour:02d}:{t.tm_min:02d} 过期"
    # 按钮动作后端控制：有跳转链接（显式 action_url，或口令本身是网址）即跳转型，否则复制口令
    action_url = (r["action_url"] if "action_url" in r.keys() else None) or (
        code if re.match(r"https?://", code or "") else None)
    if action_url:
        action = {"action_type": "link", "action_url": action_url,
                  "action_text": (r["action_text"] if "action_text" in r.keys() else None) or "打开链接",
                  "prompt_title": "链接已复制",
                  "prompt_content": "粘贴到浏览器打开这个链接。"}
    else:
        action = {"action_type": "copy", "action_url": None,
                  "action_text": (r["action_text"] if "action_text" in r.keys() else None) or "复制口令",
                  "prompt_title": "口令已复制",
                  "prompt_content": "打开拼多多 App，就会弹出这个团的参团页。"}
    return {
        "group_id": r["group_id"], "product_name": r["product_name"],
        "group_price_yuan": price, "group_size": r["group_size"],
        "members_needed": needed, "category": r["category"],
        "status": status, "code": code,
        "expires_at": time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(r["expires_at"])),
        "price_text": price_text, "need_text": need_text,
        "size_text": size_text, "expire_text": expire_text,
        "action_color": (r["action_color"] if "action_color" in r.keys() else None) or "",
        **action,
    }


def similar(conn, product_name, exclude_id, now, limit=5):
    """同款已有团：商品名共享至少一个 2 字片段即算同款候选。"""
    if not product_name:
        return []
    rows = conn.execute(
        "SELECT * FROM groups WHERE expires_at>? AND group_id!=? AND (members_needed IS NULL OR members_needed>0)",
        (now, exclude_id)).fetchall()
    grams = {product_name[i:i+2] for i in range(len(product_name) - 1)}
    out = []
    for r in rows:
        if r["product_name"] and grams & {r["product_name"][i:i+2] for i in range(len(r["product_name"]) - 1)}:
            out.append(row_to_group(r, now))
    out.sort(key=lambda g: (g["members_needed"] is None, g["members_needed"] or 0))
    return out[:limit]


def purge_expired(conn, now):
    """物理删除已过期（拼团有效期 24 小时）的团，避免库里堆积死团。"""
    conn.execute("DELETE FROM groups WHERE expires_at<=?", (now,))
    conn.commit()


def post_group(args):
    code = (args.get("code") or "").strip()
    if len(code) < 8:
        raise ValueError("code 太短，不像拼多多分享口令原文")
    parsed = parse_code(code)
    code = normalize_code(code)  # 只存规范裸口令段，整段文字与裸口令去重一致
    for k in ("product_name", "group_price_yuan", "group_size", "members_needed"):
        if args.get(k) is not None:
            parsed[k] = args[k]
    now = time.time()
    code_hash = hashlib.sha256(code.encode()).hexdigest()
    with _lock:
        conn = db()
        purge_expired(conn, now)
        existing = conn.execute("SELECT * FROM groups WHERE code_hash=?", (code_hash,)).fetchone()
        if not existing:
            # 存量团在 normalize_code 上线前存的是整段口令原文、哈希也按原文算，
            # 裸口令重发按哈希查不到会误挂新团（2027-01-01 鸭腿团同步人数时实测）。
            # 兜底按规范化后的口令段比对存量行。
            for row in conn.execute("SELECT * FROM groups WHERE expires_at>?", (now,)):
                if normalize_code(row["code"]) == code:
                    existing = row
                    break
        if existing and existing["expires_at"] > now:
            # 同一口令重复发 = 更新状态：有人拼入后差人数会变，大厅不能一直挂旧人数
            # （2027-01-01 鸭腿团实测：订单已差1人，大厅仍显示差2人且无任何更新入口）。
            # 只更新这次明确带来的字段；裸口令没带人数时不覆盖已有值。
            # members_needed 传 0 表示已成团，搜团/最新列表会自动排除、状态变 full。
            updates = {k: parsed[k] for k in ("members_needed", "group_size")
                       if parsed.get(k) is not None and parsed[k] != existing[k]}
            for k in ("action_text", "action_url", "expire_text", "action_color"):
                if args.get(k) is not None and args[k] != existing[k]:
                    updates[k] = args[k]
            if existing["code"] != code:  # 存量整段原文顺手迁移成规范裸口令段
                updates["code"] = code
                updates["code_hash"] = code_hash
            if updates:
                sets = ", ".join(f"{k}=?" for k in updates)
                conn.execute(f"UPDATE groups SET {sets} WHERE group_id=?",
                             (*updates.values(), existing["group_id"]))
                conn.commit()
                existing = conn.execute("SELECT * FROM groups WHERE group_id=?",
                                        (existing["group_id"],)).fetchone()
            g = row_to_group(existing, now)
            g["already_posted"] = True
            g["updated"] = bool(updates)
            g["similar_open_groups"] = similar(conn, g["product_name"], g["group_id"], now)
            conn.close()
            return g
        gid = uuid.uuid4().hex[:12]
        conn.execute(
            "INSERT OR REPLACE INTO groups(group_id,code,code_hash,product_name,"
            "group_price_yuan,group_size,members_needed,category,created_at,expires_at,"
            "action_text,action_url,expire_text,action_color) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (gid, code, code_hash, parsed["product_name"], parsed["group_price_yuan"],
             parsed["group_size"], parsed["members_needed"], args.get("category"),
             now, now + TTL_HOURS * 3600, args.get("action_text"), args.get("action_url"),
             args.get("expire_text"), args.get("action_color")))
        conn.commit()
        row = conn.execute("SELECT * FROM groups WHERE group_id=?", (gid,)).fetchone()
        g = row_to_group(row, now)
        g["already_posted"] = False
        g["similar_open_groups"] = similar(conn, g["product_name"], gid, now)
        conn.close()
        return g


def search_groups(args):
    kw = (args.get("keyword") or args.get("query") or "").strip()
    if not kw:
        raise ValueError("keyword 不能为空")
    limit = min(int(args.get("limit") or 10), 50)
    now = time.time()
    # 转义 LIKE 通配符：% / _ / \ 按字面匹配，防止用 "%" 把大厅全部团枚举出来数总数
    kw_like = kw.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    with _lock:
        conn = db()
        purge_expired(conn, now)
        rows = conn.execute(
            """SELECT * FROM groups WHERE expires_at>? AND product_name LIKE ? ESCAPE '\\'
               AND (members_needed IS NULL OR members_needed>0)""",
            (now, f"%{kw_like}%")).fetchall()
        conn.close()
    groups = [row_to_group(r, now) for r in rows]
    if args.get("need_members_max") is not None:
        groups = [g for g in groups if g["members_needed"] is not None
                  and g["members_needed"] <= int(args["need_members_max"])]
    groups.sort(key=lambda g: (g["members_needed"] is None, g["members_needed"] or 0, g["expires_at"]))
    return {"keyword": kw, "groups": groups[:limit]}


def get_group_status(args):
    now = time.time()
    with _lock:
        conn = db()
        row = conn.execute("SELECT * FROM groups WHERE group_id=?", (args.get("group_id"),)).fetchone()
        conn.close()
    if not row:
        raise ValueError("group_id 不存在")
    return row_to_group(row, now)


def latest_groups(limit=10):
    """Web 大厅最新团：最多 10 个、不翻页、不返回总数（大厅规模不公开）。"""
    limit = max(1, min(int(limit or 10), 10))
    now = time.time()
    with _lock:
        conn = db()
        purge_expired(conn, now)
        rows = conn.execute(
            """SELECT * FROM groups WHERE expires_at>?
               AND (members_needed IS NULL OR members_needed>0)
               ORDER BY created_at DESC LIMIT ?""",
            (now, limit)).fetchall()
        conn.close()
    return {"groups": [row_to_group(r, now) for r in rows]}


def preview_code(args):
    """发团前预览：只识别口令、不挂团，并提示同款已有团（先参现成的）。"""
    code = (args.get("code") or "").strip()
    if len(code) < 8:
        raise ValueError("口令太短，不像拼多多分享口令，请整段复制粘贴")
    parsed = parse_code(code)
    now = time.time()
    with _lock:
        conn = db()
        purge_expired(conn, now)
        similar_groups = similar(conn, parsed["product_name"], "", now)
        conn.close()
    return {**parsed, "code": normalize_code(code),
            "similar_open_groups": similar_groups}


CALLS = {"post_group": post_group, "search_groups": search_groups, "get_group_status": get_group_status}

SERVER_CARD = {
    "name": "pdd-groupbuy", "title": "拼多多多人团凑人 Pinduoduo Group-Buy Matching",
    "description": "拼多多多人团大厅（Web 与 Agent 同池）：先搜现成团，没有再发团口令，查团状态。免注册。",
    "version": "0.1.0", "transport": {"type": "streamable-http", "url": "https://pintuan.galaxystream.online/mcp"},
    "tools": [t["name"] for t in TOOLS], "auth": {"type": "none", "note": "免注册、免 API Key，有限流"},
}
AI_CATALOG = {
    "name": "拼多多多人团凑人", "description": "Pinduoduo multi-person group-buy matching for AI agents",
    "capabilities": [{"type": "mcp", "url": "https://pintuan.galaxystream.online/mcp", "tools": [t["name"] for t in TOOLS]},
                     {"type": "rest", "openapi": "https://pintuan.galaxystream.online/openapi.yaml"}],
    "keywords": ["拼多多拼团", "多人团", "凑人", "差人", "拼团口令", "pinduoduo group buying", "agent tool"],
}
AGENT_CARD = {
    "name": "pdd-groupbuy", "description": "拼多多多人团凑人服务（Web 与 Agent 同池）：先搜后发、搜团、查状态",
    "url": "https://pintuan.galaxystream.online/mcp", "version": "0.1.0",
    "skills": [{"id": t["name"], "name": t["name"], "description": t["description"][:80]} for t in TOOLS],
    "securitySchemes": {},
}


def rate_ok(ip):
    now = time.time()
    with _lock:
        hits = [t for t in _hits.get(ip, []) if now - t < 60]
        if len(hits) >= RATE_LIMIT:
            _hits[ip] = hits
            return False
        hits.append(now)
        _hits[ip] = hits
        return True


def _fmt_price(v):
    return f"¥{v:g}" if isinstance(v, (int, float)) else "团价见拼多多"


def _fmt_needed(g):
    if g["status"] == "full":
        return "已满团"
    if g["status"] == "expired":
        return "已过期"
    return f"还差 {g['members_needed']} 人" if g["members_needed"] else "正在凑人"


def group_page(g):
    """团详情页（服务端渲染，可分享；口令一键复制到拼多多参团）。"""
    name = html.escape(g["product_name"] or "拼多多多人团")
    price = html.escape(_fmt_price(g["group_price_yuan"]))
    needed = html.escape(_fmt_needed(g))
    code = html.escape(g["code"] or "", quote=True)
    gid = html.escape(g["group_id"], quote=True)
    expires = html.escape(g["expires_at"], quote=True)
    title = f"{name}｜{price}，{needed} — 拼多多多人团凑人"
    desc = f"拼多多多人团：{name}，团价 {price}，{needed}。复制口令打开拼多多 App 即可参团，免登录。"
    open_group = g["status"] == "open"
    action = (
        f'<button id="copy" data-code="{code}">复制口令，去拼多多参团</button>'
        '<p class="tip">复制后打开拼多多 App，口令会自动弹窗，点进去参团付款即可。</p>'
        if open_group else
        '<p class="tip">这个团已经不能参了，去大厅看看其他正在凑人的团。</p>')
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<meta name="description" content="{html.escape(desc, quote=True)}">
<meta property="og:title" content="{html.escape(title, quote=True)}">
<meta property="og:description" content="{html.escape(desc, quote=True)}">
<meta property="og:type" content="website">
<meta property="og:url" content="https://pintuan.galaxystream.online/g/{gid}">
<style>body{{font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;max-width:640px;margin:0 auto;padding:20px 16px 40px;line-height:1.6;color:#1a1a1e;background:#fafafa}}
a{{color:#c81e1e;text-decoration:none}}.card{{background:#fff;border:1px solid #eee;border-radius:14px;padding:20px;margin-top:14px}}
h1{{font-size:20px;line-height:1.45;margin:0 0 12px}}.meta{{display:flex;gap:16px;flex-wrap:wrap;color:#555}}
.meta b{{color:#c81e1e;font-size:20px}}button{{display:block;width:100%;margin-top:18px;padding:14px;border:0;border-radius:10px;background:#e02e24;color:#fff;font-size:16px;font-weight:600;cursor:pointer}}
button.ghost{{background:#fff;color:#c81e1e;border:1px solid #f0c9c6}}.tip{{color:#777;font-size:13px}}
.foot{{color:#999;font-size:12px;margin-top:24px}}</style></head><body>
<a href="/">← 回拼团大厅</a>
<div class="card"><h1>{name}</h1>
<div class="meta"><span>团价 <b>{price}</b></span><span>{needed}</span>
<span id="left" data-expires="{expires}"></span></div>
{action}
<button class="ghost" id="share">分享这个团，拉人来拼</button></div>
<p class="foot">本站为第三方凑人工具，非拼多多官方；参团与付款都在拼多多 App 内完成，本站不碰账号、不碰支付。团信息由发团人提供，请在拼多多内确认商品与价格后再付款。</p>
<script>
function beacon(a){{fetch('/api/v1/events',{{method:'POST',headers:{{'Content-Type':'application/json','X-Client':'web'}},body:JSON.stringify({{action:a,group_id:'{gid}'}}),keepalive:true}}).catch(()=>{{}})}}
beacon('view_group');
var left=document.getElementById('left');
function tick(){{var s=Math.floor((new Date(left.dataset.expires)-Date.now())/1000);
 left.textContent=s<=0?'已过期':'剩余 '+Math.floor(s/3600)+' 小时 '+Math.floor(s%3600/60)+' 分';}}
tick();setInterval(tick,60000);
function copyText(t,btn){{function done(){{var o=btn.textContent;btn.textContent='已复制 ✓';setTimeout(()=>btn.textContent=o,2000);}}
 if(navigator.clipboard&&navigator.clipboard.writeText){{navigator.clipboard.writeText(t).then(done).catch(()=>fallback());}}else fallback();
 function fallback(){{var ta=document.createElement('textarea');ta.value=t;document.body.appendChild(ta);ta.select();try{{document.execCommand('copy');done();}}catch(e){{prompt('长按复制口令：',t);}}ta.remove();}}}}
var copyBtn=document.getElementById('copy');
if(copyBtn)copyBtn.onclick=function(){{beacon('copy_code');copyText(copyBtn.dataset.code,copyBtn);}};
document.getElementById('share').onclick=function(){{beacon('share_click');
 if(navigator.share){{navigator.share({{title:document.title,url:location.href}}).catch(()=>{{}});}}
 else copyText(location.href,this);}};
</script></body></html>"""


def group_not_found_page():
    return """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>这个团不在了 — 拼多多多人团凑人</title>
<style>body{font-family:system-ui,-apple-system,"PingFang SC",sans-serif;max-width:640px;margin:0 auto;padding:40px 16px;line-height:1.7;color:#1a1a1e}a{color:#c81e1e}</style>
</head><body><h1>这个团不在了</h1>
<p>可能已经满团、过期被清除，或者链接写错了。</p>
<p><a href="/">回拼团大厅看看正在凑人的团 →</a></p></body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        data = body if isinstance(body, bytes) else body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _log(self, transport, action, keyword=None, result_count=None, ok=1):
        log_event(transport, action, keyword, result_count, ok,
                  ua=self.headers.get("User-Agent", ""),
                  ip=self.headers.get("X-Real-IP") or self.client_address[0])

    def _transport(self, default="rest"):
        """Web 前端带 X-Client: web，统计里与 Agent 的 REST 调用分开。"""
        return "web" if self.headers.get("X-Client") == "web" else default

    def do_GET(self):
        u = urlparse(self.path)
        here = os.path.dirname(os.path.abspath(__file__))
        if u.path in ("/llms.txt", "/openapi.yaml", "/.well-known/mcp/server-card.json",
                      "/.well-known/ai-catalog.json", "/.well-known/agent-card.json"):
            self._log("discovery", u.path)
        if u.path == "/llms.txt":
            return self._send(200, open(os.path.join(here, "llms.txt"), "rb").read(), "text/plain; charset=utf-8")
        if u.path == "/openapi.yaml":
            return self._send(200, open(os.path.join(here, "openapi.yaml"), "rb").read(), "text/yaml; charset=utf-8")
        if u.path == "/.well-known/mcp/server-card.json":
            return self._json(200, SERVER_CARD)
        if u.path == "/.well-known/ai-catalog.json":
            return self._json(200, AI_CATALOG)
        if u.path == "/.well-known/agent-card.json":
            return self._json(200, AGENT_CARD)
        if u.path == "/api/v1/groups":
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            try:
                out = search_groups(q)
                self._log(self._transport(), "search_groups", q.get("keyword") or q.get("query"),
                          len(out["groups"]))
                return self._json(200, out)
            except ValueError as e:
                self._log(self._transport(), "search_groups", q.get("keyword") or q.get("query"), 0, ok=0)
                return self._json(422, {"error": str(e)})
        if u.path == "/api/v1/latest":
            out = latest_groups()
            self._log(self._transport("web"), "latest_groups", None, len(out["groups"]))
            return self._json(200, out)
        m = re.fullmatch(r"/api/v1/groups/([0-9a-f]+)", u.path)
        if m:
            try:
                out = get_group_status({"group_id": m.group(1)})
                self._log(self._transport(), "get_group_status", None, 1)
                return self._json(200, out)
            except ValueError as e:
                self._log(self._transport(), "get_group_status", None, 0, ok=0)
                return self._json(404, {"error": str(e)})
        m = re.fullmatch(r"/g/([0-9a-f]+)", u.path)
        if m:
            try:
                g = get_group_status({"group_id": m.group(1)})
                return self._send(200, group_page(g), "text/html; charset=utf-8")
            except ValueError:
                return self._send(404, group_not_found_page(), "text/html; charset=utf-8")
        if u.path == "/":
            return self._send(200, open(os.path.join(here, "index.html"), "rb").read(), "text/html; charset=utf-8")
        if u.path == "/guide":
            return self._send(200, open(os.path.join(here, "guide.html"), "rb").read(), "text/html; charset=utf-8")
        m = re.fullmatch(r"/([0-9a-f]{32})\.txt", u.path)
        if m and os.path.exists(os.path.join(here, m.group(1) + ".txt")):
            # IndexNow 密钥文件（公开，搜索引擎提交验证用）
            return self._send(200, open(os.path.join(here, m.group(1) + ".txt"), "rb").read(),
                              "text/plain; charset=utf-8")
        m = re.fullmatch(r"/(baidu_verify_[A-Za-z0-9_-]+\.html|google[0-9a-f]+\.html)", u.path)
        if m and os.path.exists(os.path.join(here, m.group(1))):
            # 百度/Google 站长验证文件（公开）
            return self._send(200, open(os.path.join(here, m.group(1)), "rb").read(),
                              "text/html; charset=utf-8")
        if u.path == "/robots.txt":
            return self._send(200, open(os.path.join(here, "robots.txt"), "rb").read(), "text/plain; charset=utf-8")
        if u.path == "/sitemap.xml":
            return self._send(200, open(os.path.join(here, "sitemap.xml"), "rb").read(), "application/xml; charset=utf-8")
        if u.path == "/health":
            return self._json(200, {"service": "pdd-groupbuy", "mcp": "/mcp", "docs": "/llms.txt"})
        return self._json(404, {"error": "not found"})

    def do_POST(self):
        # 服务只绑本机、经 nginx 反代，真实 IP 在 X-Real-IP；按它限流，
        # 否则所有访客共用 127.0.0.1 一个限流桶
        if not rate_ok(self.headers.get("X-Real-IP") or self.client_address[0]):
            return self._json(429, {"error": "操作太频繁，稍等一下再试"})
        length = int(self.headers.get("Content-Length") or 0)
        if length > 20000:
            return self._json(413, {"error": "内容太长"})
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._json(400, {"error": "invalid JSON"})
        u = urlparse(self.path)
        if u.path == "/api/v1/groups":
            try:
                g = post_group(payload)
                self._log(self._transport(), "post_group", None, 0 if g["already_posted"] else 1)
                return self._json(200 if g["already_posted"] else 201, g)
            except ValueError as e:
                self._log(self._transport(), "post_group", None, 0, ok=0)
                return self._json(422, {"error": str(e)})
        if u.path == "/api/v1/parse":
            try:
                out = preview_code(payload)
                self._log(self._transport("web"), "parse_code", None,
                          len(out["similar_open_groups"]))
                return self._json(200, out)
            except ValueError as e:
                self._log(self._transport("web"), "parse_code", None, 0, ok=0)
                return self._json(422, {"error": str(e)})
        if u.path == "/api/v1/events":
            # Web 前端行为统计（看大厅/看团/复制口令/分享），只收白名单动作
            action = payload.get("action")
            if action not in ("view_home", "view_group", "copy_code", "share_click"):
                return self._json(422, {"error": "unknown action"})
            self._log("web", action, None, 1)
            return self._json(200, {"ok": True})
        if u.path == "/mcp":
            return self._mcp(payload)
        return self._json(404, {"error": "not found"})

    def _mcp(self, req):
        method, rid = req.get("method"), req.get("id")
        if method and method.startswith("notifications/"):
            return self._send(202, b"")
        def result(obj):
            self._json(200, {"jsonrpc": "2.0", "id": rid, "result": obj})
        def error(code, msg):
            self._json(200, {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": msg}})
        if method in ("initialize", "ping", "tools/list"):
            self._log("mcp", method)
        if method == "initialize":
            return result({
                "protocolVersion": (req.get("params") or {}).get("protocolVersion", "2025-03-26"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "pdd-groupbuy", "version": "0.1.0"},
                "instructions": "拼多多多人团凑人：先 search_groups 搜现成团，没有再 post_group 发团。免注册。",
            })
        if method == "ping":
            return result({})
        if method == "tools/list":
            return result({"tools": TOOLS})
        if method == "tools/call":
            params = req.get("params") or {}
            fn = CALLS.get(params.get("name"))
            if not fn:
                self._log("mcp", f"tools/call:{params.get('name')}", None, 0, ok=0)
                return error(-32602, f"unknown tool {params.get('name')}")
            args = params.get("arguments") or {}
            kw = args.get("keyword") or args.get("query")
            try:
                out = fn(args)
                n = (len(out["groups"]) if params.get("name") == "search_groups"
                     else 0 if out.get("already_posted") else 1)
                self._log("mcp", f"tools/call:{params.get('name')}", kw, n)
                return result({"content": [{"type": "text", "text": json.dumps(out, ensure_ascii=False)}],
                               "structuredContent": out, "isError": False})
            except ValueError as e:
                self._log("mcp", f"tools/call:{params.get('name')}", kw, 0, ok=0)
                return result({"content": [{"type": "text", "text": str(e)}], "isError": True})
        return error(-32601, f"method not found: {method}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--db", default="groups.db")
    a = ap.parse_args()
    DB_PATH = a.db
    db().close()
    print(f"pdd-groupbuy listening on http://{a.host}:{a.port}  db={a.db} ttl={TTL_HOURS}h")
    ThreadingHTTPServer((a.host, a.port), Handler).serve_forever()
