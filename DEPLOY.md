# 部署说明（pintuan.galaxystream.online）

官方实例已上线：https://pintuan.galaxystream.online（systemd 托管、
nginx 反代 + Let's Encrypt 证书自动续期，空数据库起步）。
自建实例按下文部署即可，零依赖。

## systemd unit

```ini
[Unit]
Description=pdd-groupbuy agent MCP service
After=network.target

[Service]
WorkingDirectory=/opt/pdd-groupbuy-agent
ExecStart=/usr/bin/python3 server.py --host 127.0.0.1 --port 8765 --db /var/lib/pdd-groupbuy/groups.db
Environment=GROUP_TTL_HOURS=24
Environment=RATE_LIMIT_PER_MIN=30
Restart=always
DynamicUser=yes
StateDirectory=pdd-groupbuy

[Install]
WantedBy=multi-user.target
```

## 上线后验收

```bash
curl https://pintuan.galaxystream.online/llms.txt
curl -X POST https://pintuan.galaxystream.online/mcp -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
claude mcp add --transport http pdd-groupbuy https://pintuan.galaxystream.online/mcp
```

## 已知待校准

- 口令解析是启发式规则，用合成样本测的。拿一条真实拼多多分享口令跑一遍，
  对不上再调 `parse_code`。
- 团过期时间默认 24 小时（GROUP_TTL_HOURS），按拼多多多人团实际时限调整。
