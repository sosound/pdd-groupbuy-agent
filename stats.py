#!/usr/bin/env python3
"""拼团服务调用统计报表：分清外部真调用、自有流量和爬虫探活。

用法: python3 stats.py [--db groups.db] [--days 7]
分类口径（按顺序判定，先命中先算）:
- 自测: UA 含 crater-selftest（我们验证时主动打的标记）
- 自有小程序: UA 含 guli-toolbox-miniprogram（谷粒工具箱后端转发；
  单独成类，不算外部真调用，也不丢弃，小程序用量仍看得见）
- 已知自有出口: ip_hash 在本地名单里（我们自己浏览器/手机没带
  自测标记的验证流量）。名单只放部署机本地 stats_local.json
  （{"own_ip_hashes": ["..."]}，已 gitignore）或环境变量
  PDD_OWN_IP_HASHES（逗号分隔），不进公开仓库——IP 哈希可被
  枚举反推。出口 IP 变了要更新名单，旧记录按旧哈希仍可剔除。
- 外部真调用: tools/call、REST 搜团/发团/查状态、Web 大厅动作
  （看大厅/看团/复制口令/分享/最新列表/口令预览），且 UA 不是
  爬虫；transport=web 为真人网页流量，mcp/rest 为 Agent 调用。
  注意: 没带标记、又不在已知出口名单里的自测（如云端 curl
  验证）仍会落进这一类，所以外部真调用是上限、不是确数。
- 爬虫/探活: initialize/tools/list/ping/发现文件，以及爬虫 UA
  的任何请求
事件由 server.py 写入同库 events 表（不记口令，IP 只存哈希）。
"""
import argparse, collections, datetime, json, os, sqlite3, time

CRAWLER_WORDS = (
    "bot", "crawler", "probe", "indexer", "liveness", "audit", "scraper",
    "registry", "monitor", "sentinel", "mcpbeat", "glama", "histor", "spider",
    "census", "verify", "archive", "rankshark", "contextdog", "alalanet",
    "protogrid", "mcptry", "everymcp", "faceabot", "brickblue", "agenstry",
    "agensus", "sealkeeper", "toolhub", "allagents", "agentprobe", "duami",
    "boternity", "mcp-index", "mcp-scraper", "gptbot", "baiduspider",
)
REAL_ACTIONS = ("search_groups", "post_group", "get_group_status",
                "latest_groups", "parse_code", "view_home", "view_group",
                "copy_code", "share_click")
OWN_MINIPROGRAM_UA = "guli-toolbox-miniprogram"


def load_own_ip_hashes():
    """已知自有出口名单：本地文件 + 环境变量，仓库里不存具体值。"""
    hashes = set()
    local = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         "stats_local.json")
    try:
        with open(local, encoding="utf-8") as f:
            hashes.update(h.strip() for h in
                          json.load(f).get("own_ip_hashes", []) if h.strip())
    except (OSError, ValueError):
        pass
    hashes.update(h.strip() for h in
                  os.environ.get("PDD_OWN_IP_HASHES", "").split(",")
                  if h.strip())
    return hashes


def classify(transport, action, ua, ip_hash=None, own_ip_hashes=()):
    ua_l = (ua or "").lower()
    if "crater-selftest" in ua_l:
        return "selftest"
    if OWN_MINIPROGRAM_UA in ua_l:
        return "own_miniprogram"
    if ip_hash and ip_hash in own_ip_hashes:
        return "own"
    is_real = action in REAL_ACTIONS or action.startswith("tools/call:")
    if is_real and not any(w in ua_l for w in CRAWLER_WORDS):
        return "real"
    return "crawler"


def summarize(label, rows):
    if not rows:
        return
    actions = ", ".join(f"{k}={v}" for k, v in collections.Counter(
        r["action"] for r in rows).most_common(6))
    print(f"\n{label} {len(rows)} 次，"
          f"{len(set(r['ip_hash'] for r in rows))} 个访客；动作分布: {actions}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "groups.db"))
    ap.add_argument("--days", type=float, default=7)
    a = ap.parse_args()
    since = time.time() - a.days * 86400
    conn = sqlite3.connect(a.db)
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute("SELECT * FROM events WHERE ts>=? ORDER BY ts", (since,)).fetchall()
    except sqlite3.OperationalError:
        print("events 表不存在：统计功能上线后才有数据")
        return
    groups = conn.execute("SELECT count(*) FROM groups WHERE expires_at>?", (time.time(),)).fetchone()[0]
    own_ip_hashes = load_own_ip_hashes()
    buckets = collections.defaultdict(list)
    for r in rows:
        buckets[classify(r["transport"], r["action"], r["ua"],
                         r["ip_hash"], own_ip_hashes)].append(r)
    fmt = lambda ts: datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
    print(f"拼团服务统计（最近 {a.days:g} 天，当前等待中的团 {groups} 个）")
    print(f"总请求 {len(rows)}：外部真调用 {len(buckets['real'])}，"
          f"自有小程序 {len(buckets['own_miniprogram'])}，"
          f"已知自有出口 {len(buckets['own'])}，"
          f"自测 {len(buckets['selftest'])}，"
          f"爬虫/探活 {len(buckets['crawler'])}")

    real = buckets["real"]
    if real:
        print(f"\n外部真调用 {len(real)} 次，来自 {len(set(r['ip_hash'] for r in real))} 个访客：")
        for (transport, action), n in collections.Counter(
                (r["transport"], r["action"]) for r in real).most_common():
            print(f"  {transport} {action}: {n}")
        searches = [r for r in real if "search_groups" in r["action"]]
        if searches:
            print("  搜索词（词: 次数/有结果次数）:")
            by_kw = collections.defaultdict(list)
            for r in searches:
                by_kw[r["keyword"] or "(空)"].append(r)
            for kw, rs in sorted(by_kw.items(), key=lambda kv: -len(kv[1]))[:20]:
                hit = sum(1 for r in rs if (r["result_count"] or 0) > 0)
                print(f"    {kw}: {len(rs)}/{hit}")
        posts = [r for r in real if "post_group" in r["action"]]
        if posts:
            ok = sum(1 for r in posts if r["ok"] and (r["result_count"] or 0) > 0)
            print(f"  发团尝试 {len(posts)} 次，成功新挂 {ok} 次")
        print("  最近外部真调用:")
        for r in real[-10:]:
            print(f"    {fmt(r['ts'])} {r['transport']} {r['action']} "
                  f"kw={r['keyword'] or '-'} 结果={r['result_count']} ok={r['ok']} UA={(r['ua'] or '')[:60]}")
    else:
        print("\n外部真调用 0 次（还没有真人或外部 Agent 真正搜团/发团）")

    summarize("自有小程序", buckets["own_miniprogram"])
    summarize("已知自有出口", buckets["own"])
    summarize("自测", buckets["selftest"])

    crawler = buckets["crawler"]
    if crawler:
        print(f"\n爬虫/探活 {len(crawler)} 次，{len(set(r['ip_hash'] for r in crawler))} 个访客，"
              f"{len(set(r['ua'] for r in crawler))} 种 UA；动作分布: "
              + ", ".join(f"{k}={v}" for k, v in collections.Counter(
                  r["action"] for r in crawler).most_common(6)))


if __name__ == "__main__":
    main()
