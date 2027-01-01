#!/usr/bin/env python3
"""拼团服务调用统计报表：分清真调用和爬虫探活。

用法: python3 stats.py [--db groups.db] [--days 7]
分类口径:
- 真调用: tools/call、REST 搜团/发团/查状态、Web 大厅动作（看大厅/看团/
  复制口令/分享/最新列表/口令预览），且 UA 不是爬虫、自测标记；
  transport=web 为真人网页流量，mcp/rest 为 Agent 调用
- 爬虫/探活: initialize/tools/list/ping/发现文件，以及爬虫 UA 的任何请求
- 自测: UA 含 crater-selftest
事件由 server.py 写入同库 events 表（不记口令，IP 只存哈希）。
"""
import argparse, collections, datetime, os, sqlite3, time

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


def classify(transport, action, ua):
    ua_l = (ua or "").lower()
    if "crater-selftest" in ua_l:
        return "selftest"
    is_real = action in REAL_ACTIONS or action.startswith("tools/call:")
    if is_real and not any(w in ua_l for w in CRAWLER_WORDS):
        return "real"
    return "crawler"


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
    buckets = collections.defaultdict(list)
    for r in rows:
        buckets[classify(r["transport"], r["action"], r["ua"])].append(r)
    fmt = lambda ts: datetime.datetime.fromtimestamp(ts).strftime("%m-%d %H:%M")
    print(f"拼团服务统计（最近 {a.days:g} 天，当前等待中的团 {groups} 个）")
    print(f"总请求 {len(rows)}：真调用 {len(buckets['real'])}，爬虫/探活 {len(buckets['crawler'])}，自测 {len(buckets['selftest'])}")

    real = buckets["real"]
    if real:
        print(f"\n真调用 {len(real)} 次，来自 {len(set(r['ip_hash'] for r in real))} 个访客：")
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
        print("  最近真调用:")
        for r in real[-10:]:
            print(f"    {fmt(r['ts'])} {r['transport']} {r['action']} "
                  f"kw={r['keyword'] or '-'} 结果={r['result_count']} ok={r['ok']} UA={(r['ua'] or '')[:60]}")
    else:
        print("\n真调用 0 次（还没有真人或外部 Agent 真正搜团/发团）")

    crawler = buckets["crawler"]
    if crawler:
        print(f"\n爬虫/探活 {len(crawler)} 次，{len(set(r['ip_hash'] for r in crawler))} 个访客，"
              f"{len(set(r['ua'] for r in crawler))} 种 UA；动作分布: "
              + ", ".join(f"{k}={v}" for k, v in collections.Counter(
                  r["action"] for r in crawler).most_common(6)))


if __name__ == "__main__":
    main()
