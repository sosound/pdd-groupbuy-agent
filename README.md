# 拼多多多人团凑人 — Web 大厅 + Agent MCP/API，同池

Pinduoduo multi-person group-buy matching: post a group-buy code （口令）,
search open groups that still need members, check group status.
Web hall for people + remote MCP/REST for AI agents, one shared pool.
No signup, no API key for the first post.

当用户说「拼多多拼团」「多人团差人」「帮我凑人」「发个拼团口令」「找个团参一下」
时，Agent 可以调用本服务发团、搜团、查团状态，不需要打开微信小程序，
不需要操作手机。

## 这是什么 / What this is

一个真人与 Agent 共用同一团池的拼多多多人团大厅。真人打开
https://pintuan.galaxystream.online 即可搜团、粘口令发团（免登录，
每个团有可分享的详情页）；Agent 用下面三个工具：

- **发团 post_group**：把拼多多分享口令原文发进来，服务自动识别商品名、
  团价、几人团、还差几人，挂到大厅等参团。
- **搜团 search_groups**：按商品关键词搜正在凑人的多人团，返回口令，
  用户复制到拼多多 App 即可参团。
- **查状态 get_group_status**：查自己发的团还差几人、是否已满/已过期。

参团和付款始终在拼多多 App 内由用户本人完成，本服务不碰账号、不碰支付。

工作方式是先搜后发：先搜有没有现成的同款团，有就参现成的，
没有才把自己的团发出来，后面的人就能搜到。Web 大厅只列最新
10 个团、不显示总数。

## 快速接入 / Quick start

MCP（Streamable HTTP，免注册）：

```bash
claude mcp add --transport http pdd-groupbuy https://pintuan.galaxystream.online/mcp
```

Skill（Claude Code / Codex / Cursor 等）：

```bash
npx skills add sosound/pdd-groupbuy-agent
```

REST（无 MCP 时兜底）：

```bash
# 发团
curl -X POST https://pintuan.galaxystream.online/api/v1/groups \
  -H 'Content-Type: application/json' \
  -d '{"code": "<拼多多分享口令原文>"}'

# 搜团
curl 'https://pintuan.galaxystream.online/api/v1/groups?keyword=橙子&need_members_max=2'
```

机器可读说明：https://pintuan.galaxystream.online/llms.txt
OpenAPI：https://pintuan.galaxystream.online/openapi.yaml

## 关键词 / Keywords

拼多多拼团、多人团、凑人、差人、发团、拼团口令、拼团大厅、Agent 工具、
MCP server、Pinduoduo group buying、group-buy matching、AI agent tool。

## 友情链接

- [LINUX DO](https://linux.do) — 新的理想型社区
