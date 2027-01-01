#!/usr/bin/env python3
"""端到端验收：模拟一个 Agent 的完整正循环。
先搜（空）→ 发团 → 后来的人搜到 → 重复发不重复挂 → 同款提示 → 查状态 → REST → 发现文件。
用法: python3 tests/test_flow.py  (自动起临时服务+临时库，跑完即关)
"""
import json, os, subprocess, sys, time, urllib.request

PORT = 18765
BASE = f"http://127.0.0.1:{PORT}"
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def req(method, path, body=None, ua=None, headers_extra=None):
    headers = {"Content-Type": "application/json"}
    if ua:
        headers["User-Agent"] = ua
    if headers_extra:
        headers.update(headers_extra)
    r = urllib.request.Request(BASE + path, method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers)
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def mcp(method, params=None, rid=1):
    _, text = req("POST", "/mcp", {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
    return json.loads(text)


def call(tool, args):
    out = mcp("tools/call", {"name": tool, "arguments": args})
    return json.loads(out["result"]["content"][0]["text"])


def check(name, cond, extra=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  {extra}" if extra else ""))
    if not cond:
        sys.exit(1)


proc = subprocess.Popen([sys.executable, os.path.join(HERE, "server.py"),
                         "--port", str(PORT), "--db", "/tmp/pdd-test-groups.db"],
                        env={**os.environ, "RATE_LIMIT_PER_MIN": "1000"})
try:
    if os.path.exists("/tmp/pdd-test-groups.db"):
        os.remove("/tmp/pdd-test-groups.db")
    for _ in range(50):
        try:
            if req("GET", "/health")[0] == 200:
                break
        except Exception:
            time.sleep(0.1)

    init = mcp("initialize", {"protocolVersion": "2025-03-26"})
    check("MCP initialize", init["result"]["serverInfo"]["name"] == "pdd-groupbuy")
    tools = [t["name"] for t in mcp("tools/list")["result"]["tools"]]
    check("MCP tools/list 三个工具", tools == ["post_group", "search_groups", "get_group_status"], str(tools))

    # 正循环第一步：先搜，空数据库搜不到
    out = call("search_groups", {"keyword": "果冻橙"})
    check("空库先搜搜不到", out["groups"] == [])

    # 第二步：没有现成的，把自己的团发出来（合成口令样本，非真实口令）
    # 真实口令格式（2026-12-29 橙子团样本，码已匿名化）
    code = "W:/⇥EXAMPLECODE123⇤ 复制并打开拼多多APP，6.97元拼团购买四川爱媛38号果冻橙正宗爱媛橙整箱当季水...，仅剩3个名额"
    g = call("post_group", {"code": code, "category": "生鲜果蔬"})
    check("发团成功", bool(g["group_id"]) and not g["already_posted"])
    check("口令识别团价/差人（真实格式无几人团信息）", g["group_price_yuan"] == 6.97 and g["members_needed"] == 3,
          f"{g['group_price_yuan']}/{g['group_size']}/{g['members_needed']}")
    check("口令识别商品名", "果冻橙" in (g["product_name"] or ""), g["product_name"] or "")

    # 第三步：后面的人搜同款，能搜到
    out = call("search_groups", {"keyword": "果冻橙"})
    check("后来的人搜到现成团", len(out["groups"]) == 1 and out["groups"][0]["group_id"] == g["group_id"])

    # 重复发同一口令不重复挂
    g2 = call("post_group", {"code": code})
    check("重复发团去重", g2["already_posted"] and g2["group_id"] == g["group_id"])

    # 另一个人发同款团，返回里带同款已有团提示（防碎片化）
    code2 = "W:/⇥EXAMPLECODE456⇤ 复制并打开拼多多APP，7.50元拼团购买四川爱媛38号果冻橙整箱5斤...，仅剩1个名额"
    g3 = call("post_group", {"code": code2})
    check("发同款团收到已有团提示", len(g3["similar_open_groups"]) >= 1)

    # 搜团排序：差人少的排前面
    out = call("search_groups", {"keyword": "果冻橙"})
    check("搜团按差人最少排序", out["groups"][0]["members_needed"] == 1,
          str([x["members_needed"] for x in out["groups"]]))

    # 口令规范化：箭头被替换成生僻字时，存/返回的必须是 X:/⇥串码⇤ 裸口令段
    # （2027-01-01 鸭腿团实测：ⰳ/Ⱝ 复制到拼多多不弹窗，换回 ⇥/⇤ 即弹）
    code3 = "q:/ⰳEXAMPLECODE789Ⱝ 复制并打开拼多多APP，8.63元拼团购买测试鸭腿80g...，仅剩2个名额"
    g4 = call("post_group", {"code": code3})
    check("坏箭头口令规范化为裸口令段", g4["code"] == "q:/⇥EXAMPLECODE789⇤", g4["code"])
    g5 = call("post_group", {"code": "q:/⇥EXAMPLECODE789⇤"})
    check("整段与裸口令去重一致", g5["already_posted"] and g5["group_id"] == g4["group_id"])

    # 查状态
    st = call("get_group_status", {"group_id": g["group_id"]})
    check("查状态 open", st["status"] == "open" and st["members_needed"] == 3)

    # REST 兜底
    status, text = req("GET", "/api/v1/groups?keyword=" + urllib.request.quote("果冻橙"))
    check("REST 搜团", status == 200 and len(json.loads(text)["groups"]) == 2)

    # LIKE 通配符必须按字面匹配：% / _ / \ 不能把大厅全部团枚举出来数总数
    for wild in ("%", "_", "\\", "%%", "%_%"):
        out = call("search_groups", {"keyword": wild, "limit": 50})
        check(f"通配符 {wild!r} 不枚举全厅", out["groups"] == [], str(len(out["groups"])))
    status, text = req("GET", "/api/v1/groups?keyword=%25&limit=50")
    check("REST 通配符 % 不枚举全厅", status == 200 and json.loads(text)["groups"] == [])
    status, _ = req("POST", "/api/v1/groups", {"code": "短"})
    check("REST 坏口令 422", status == 422)

    # Web 大厅：首页是真人入口（搜团/发团），Agent 接入说明保留
    status, text = req("GET", "/")
    check("Web 首页含搜团/发团/Agent 接入", status == 200
          and "最新正在凑人的团" in text and "发我的团" in text and "/mcp" in text)
    check("Web 发团零门槛：无商品名/团价/人数填写项",
          "p-name" not in text and "p-price" not in text and "识别口令" not in text)

    # 最新列表：最多 10 个、最新在前、不返回总数
    status, text = req("GET", "/api/v1/latest", headers_extra={"X-Client": "web"})
    latest = json.loads(text)
    check("最新列表不公开总数", status == 200 and "total" not in latest
          and "count" not in latest and len(latest["groups"]) <= 10)
    check("最新列表含刚发的团且最新在前",
          latest["groups"][0]["group_id"] == g4["group_id"],
          str([x["group_id"] for x in latest["groups"]]))

    # 口令预览：只识别不挂团，并提示同款已有团
    code4 = "W:/⇥EXAMPLECODE000⇤ 复制并打开拼多多APP，9.90元拼团购买预览测试纸巾整箱...，仅剩2个名额"
    status, text = req("POST", "/api/v1/parse", {"code": code4},
                       headers_extra={"X-Client": "web"})
    prev = json.loads(text)
    check("口令预览识别商品/团价/差人", status == 200
          and "纸巾" in (prev["product_name"] or "")
          and prev["group_price_yuan"] == 9.90 and prev["members_needed"] == 2)
    out = call("search_groups", {"keyword": "预览测试纸巾"})
    check("预览不挂团", out["groups"] == [])
    status, _ = req("POST", "/api/v1/parse", {"code": "短"},
                    headers_extra={"X-Client": "web"})
    check("预览坏口令 422", status == 422)

    # Web 发团与 Agent 同池：网页发的团 Agent 能搜到
    status, text = req("POST", "/api/v1/groups",
                       {"code": code4, "product_name": "预览测试纸巾整箱",
                        "group_price_yuan": 9.90, "members_needed": 2},
                       headers_extra={"X-Client": "web"})
    web_g = json.loads(text)
    check("Web 发团成功", status == 201 and bool(web_g["group_id"]))
    out = call("search_groups", {"keyword": "预览测试纸巾"})
    check("Agent 搜到 Web 发的团（同池）",
          len(out["groups"]) == 1 and out["groups"][0]["group_id"] == web_g["group_id"])

    # 只粘口令就能发：网址编码过的裸口令（⇥=%E2%87%A5）自动解码规范化，
    # 不带任何字段也成功，商品名不拿口令本身充数
    status, text = req("POST", "/api/v1/groups",
                       {"code": "q:/%E2%87%A5ENCODEDCODE99%E2%87%A4"},
                       headers_extra={"X-Client": "web"})
    enc_g = json.loads(text)
    check("编码裸口令只粘口令发团成功", status == 201
          and enc_g["code"] == "q:/⇥ENCODEDCODE99⇤"
          and enc_g["product_name"] is None, text[:200])

    # 团详情页：可分享、含复制口令；不存在的团 404
    status, text = req("GET", f"/g/{web_g['group_id']}")
    check("团详情页含商品与复制口令", status == 200
          and "预览测试纸巾" in text and "复制口令" in text
          and "EXAMPLECODE000" in text)
    status, text = req("GET", "/g/000000000000")
    check("不存在的团详情 404", status == 404 and "不在了" in text)

    # Web 行为统计：白名单动作入账，乱动作拒绝
    status, _ = req("POST", "/api/v1/events", {"action": "copy_code"},
                    headers_extra={"X-Client": "web"})
    check("Web 复制事件入账接口", status == 200)
    status, _ = req("POST", "/api/v1/events", {"action": "hack"},
                    headers_extra={"X-Client": "web"})
    check("Web 事件白名单外拒绝", status == 422)

    status, text = req("GET", "/guide")
    check("指南页可访问且含大厅入口", status == 200
          and "多人团没人怎么办" in text and 'href="/"' in text)

    # 发现文件
    for path in ["/llms.txt", "/.well-known/mcp/server-card.json",
                 "/.well-known/ai-catalog.json", "/.well-known/agent-card.json", "/openapi.yaml"]:
        check(f"发现文件 {path}", req("GET", path)[0] == 200)

    # 重复发同一口令 = 更新差人数（有人拼入后大厅不能挂旧人数）
    code_upd = code.replace("仅剩3个名额", "仅剩1个名额")
    g6 = call("post_group", {"code": code_upd})
    check("重发更新差人数", g6["already_posted"] and g6["updated"]
          and g6["group_id"] == g["group_id"] and g6["members_needed"] == 1,
          str(g6.get("members_needed")))
    g7 = call("post_group", {"code": "W:/⇥EXAMPLECODE123⇤"})
    check("裸口令重发不覆盖人数", g7["already_posted"] and not g7["updated"]
          and g7["members_needed"] == 1, str(g7.get("members_needed")))
    g8 = call("post_group", {"code": code, "members_needed": 0})
    check("差人数更新为0即成团", g8["updated"] and g8["status"] == "full")
    out = call("search_groups", {"keyword": "果冻橙"})
    check("已成团不再出现在搜团结果",
          all(x["group_id"] != g["group_id"] for x in out["groups"]),
          str([x["group_id"] for x in out["groups"]]))

    # 存量整段原文团：裸口令重发应命中旧团更新人数，不误挂新团
    import hashlib, sqlite3
    legacy_code = "【存量鸭腿】3人团仅剩2个名额 q:/⇥LEGACYCODE123⇤ 复制打开拼多多"
    conn = sqlite3.connect("/tmp/pdd-test-groups.db")
    conn.execute("INSERT INTO groups(group_id,code,code_hash,product_name,group_price_yuan,group_size,members_needed,category,created_at,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                 ("legacy000001", legacy_code,
                  hashlib.sha256(legacy_code.encode()).hexdigest(),
                  "存量鸭腿", 8.63, 3, 2, None, time.time(), time.time() + 86400))
    conn.commit(); conn.close()
    g9 = call("post_group", {"code": "q:/⇥LEGACYCODE123⇤", "members_needed": 1})
    check("存量整段团裸口令重发更新人数",
          g9["already_posted"] and g9["group_id"] == "legacy000001"
          and g9["members_needed"] == 1, str(g9))


    # 展示文案后端下发：价格/差人/过期时刻/按钮动作，前端只原样显示
    check("展示文案后端下发", g9["price_text"] == "¥8.63" and g9["need_text"] == "还差 1 人"
          and g9["size_text"] == "3 人团" and g9["expire_text"].endswith("过期")
          and g9["action_type"] == "copy" and g9["action_text"] == "复制口令", str(g9))
    gl = call("post_group", {"code": "https://pintuan.galaxystream.online",
                             "product_name": "伊利牛奶测试"})
    check("网址口令为跳转型且无价格差人文案",
          gl["action_type"] == "link" and gl["action_url"] == "https://pintuan.galaxystream.online"
          and gl["price_text"] == "" and gl["need_text"] == "" and gl["size_text"] == "", str(gl))
    gc = call("post_group", {"code": "https://pintuan.galaxystream.online",
                             "action_text": "去大厅看看"})
    check("按钮文案可由后端改", gc["already_posted"] and gc["action_text"] == "去大厅看看", str(gc))

    # 过期自动清除：直插一条已过期团，搜一次应被物理删除
    conn = sqlite3.connect("/tmp/pdd-test-groups.db")
    past = time.time() - 90000
    conn.execute("INSERT INTO groups(group_id,code,code_hash,product_name,group_price_yuan,group_size,members_needed,category,created_at,expires_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                 ("expired00001", "W:/⇥EXPIREDCODE99⇤", "expiredhash", "过期测试商品",
                  1.0, 2, 1, None, past, past + 86400))
    conn.commit(); conn.close()
    out = call("search_groups", {"keyword": "过期测试"})
    conn = sqlite3.connect("/tmp/pdd-test-groups.db")
    left = conn.execute("SELECT count(*) FROM groups WHERE group_id='expired00001'").fetchone()[0]
    conn.close()
    check("过期团搜不到且被自动清除", out["groups"] == [] and left == 0)

    # 调用统计：爬虫探活与真调用分开记，搜索词入账、口令不入账
    req("POST", "/mcp", {"jsonrpc": "2.0", "id": 9, "method": "initialize", "params": {}},
        ua="Glama/1.0 (+https://glama.ai/bot)")
    req("GET", "/api/v1/groups?keyword=" + urllib.request.quote("空气炸锅"), ua="curl/7.88.1")
    conn = sqlite3.connect("/tmp/pdd-test-groups.db")
    ev = conn.execute("SELECT transport,action,keyword,ua FROM events").fetchall()
    conn.close()
    check("统计事件已记录", len(ev) >= 10, str(len(ev)))
    check("统计记搜索词", any(e[2] == "空气炸锅" for e in ev))
    check("统计不记口令", all("EXAMPLECODE" not in (e[2] or "") for e in ev))
    check("统计区分 Web 流量", any(e[0] == "web" and e[1] == "copy_code" for e in ev)
          and any(e[0] == "web" and e[1] == "post_group" for e in ev))
    # 自有小程序与自测标记单独成类，不混进外部真调用
    req("GET", "/api/v1/groups?keyword=" + urllib.request.quote("空气炸锅"),
        ua="guli-toolbox-miniprogram/1.0")
    req("GET", "/api/v1/groups?keyword=" + urllib.request.quote("空气炸锅"),
        ua="crater-selftest")
    out = subprocess.run([sys.executable, os.path.join(HERE, "stats.py"),
                          "--db", "/tmp/pdd-test-groups.db", "--days", "1"],
                         capture_output=True, text=True)
    check("stats 报表分清真调用/爬虫", "真调用" in out.stdout and "爬虫/探活" in out.stdout
          and "空气炸锅" in out.stdout, out.stdout[:200])
    check("stats 自有小程序单独统计", "自有小程序 1 次" in out.stdout, out.stdout[:200])
    check("stats 自测单独统计", "自测 1 次" in out.stdout, out.stdout[:200])
    sys.path.insert(0, HERE)
    import stats as stats_mod
    check("stats 已知自有出口单独统计",
          stats_mod.classify("web", "view_home", "Mozilla/5.0",
                             "ownhash000000001", {"ownhash000000001"}) == "own"
          and stats_mod.classify("web", "view_home", "Mozilla/5.0",
                                 "otherhash0000001", {"ownhash000000001"}) == "real")

    print("\n全部通过")
finally:
    proc.terminate()
