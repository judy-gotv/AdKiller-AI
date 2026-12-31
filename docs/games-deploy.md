# 免费棋牌娱乐大厅（v0.3.7）

本大厅包含六种可实际联机的游戏：斗地主、四川麻将、广东麻将、掼蛋、跑得快、升级（拖拉机）。是自托管、服务器校验的可视化 Telegram Mini App，不是独立收费游戏平台。**没有充值、付费筹码、下注、现金或实物兑换**，游戏荣誉分与商城、签到、抽奖完全隔离。

## 启用和部署

原广告查杀、商城等无需任何新增端口；不使用棋牌时保持 `GAMES_WEB_URL` 为空，默认不启动 HTTP 服务。棋牌需要一个自己的 HTTPS 域名（或 HTTPS 路径），Telegram 私聊 Mini App 按钮必须为 HTTPS。请先准备 DNS、有效 TLS 证书和反向代理；不要把未加密的棋牌 HTTP 端口直接暴露至公网。

1. 在原部署目录的私有 `.env` 里添加，示例域名必须换成自己实际可访问的地址：

   ```dotenv
   GAMES_WEB_URL=https://games.example.com/games/
   GAMES_WEB_HOST=0.0.0.0
   GAMES_WEB_PORT=8787
   ```

   Docker 内监听 `0.0.0.0`，宿主机端口仅映射到本机；直接 Python 安装则可用 `127.0.0.1`。需重新创建容器加载环境变量，不要同时运行两个相同 Bot Token 的实例。升级旧数据时务必停止旧容器，完整备份 `.env` 与 `data/` 后，沿用原挂载路径。

2. **Docker run 示例（全新安装）**，替换为你实际的配置和数据目录：

   ```bash
   docker pull ghcr.io/judy-gotv/adkiller-ai:0.3.7
   docker run -d --name adkiller --restart unless-stopped \
     --env-file /opt/jiqiren/.env \
     --mount type=bind,src=/opt/jiqiren/data,dst=/app/data \
     -p 127.0.0.1:8787:8787 \
     ghcr.io/judy-gotv/adkiller-ai:0.3.7
   ```

   Compose 用户可在自己的覆盖配置中添加 `ports: ["127.0.0.1:8787:8787"]` 后重建；默认 Compose **不会映射此端口**。不要再运行上述 docker run。

3. 例如已在宿主机部署 Caddy 并具有域名和有效证书时，可在自己的 Caddyfile 设置：

   ```caddy
   games.example.com {
       handle /games/* {
           reverse_proxy 127.0.0.1:8787
       }
   }
   ```

   保留路径前缀（例如 Nginx 的 `location ^~ /games/` 下使用不带末尾斜杠的 `proxy_pass http://127.0.0.1:8787;`，不要重写掉 `/games/`），避免将签名或请求内容写进日志；若已有站点，按现有反代服务合并路由。检查 `https://games.example.com/games/` 能打开未登录引导页。普通网页访问不能代替 Telegram 登录，也不能看到游戏数据。Cloudflare 等 CDN 建议对游戏路径关闭缓存。若曾缓存 404，应仅清除该游戏路径的旧缓存。游戏初始化不再依赖外部 Telegram SDK 完成加载：如果 SDK 未到达，会读取 Telegram 启动 URL 片段中的原始签名数据，仍由服务端完整验签和核验群成员身份；没有签名的普通浏览器显示未登录引导。

4. 0.3.5 起全局及各群的 6 款棋牌默认开放，配置 HTTPS 后直接在群内发 `/games`。群内 `/config → 娱乐与群运营 → 免费棋牌娱乐大厅` 可关闭大厅或任一游戏，设置每回合倒计时（25/40/60/90秒）；主人仍可通过试点面板全局停用。若已启用管理员模块权限，需真实群管理员、限制成员权限且有群运营权限。广东麻将可单独设置七对、十三幺、放铳/自摸及1–4荣誉分，开局快照固定，修改仅影响下一局。

5. 群成员发送 `/games`，点击私聊机器人链接，再从私聊的 Mini App 按钮打开。选择游戏、建房/快速匹配，或输入房间号，复制邀请链接由本人分享。人数满后房主点击开始。所有操作都在真实可视化牌桌上完成，其他玩家只显示牌背/数量，牌型及合法动作由服务端验证，不由浏览器裁定。

v0.3.0 另有独立 [大型联机世界大厅](worlds-deploy.md)，复用该 HTTPS，无需新增端口、域名或容器。

v0.3.1 支持 [群内邀请卡与一键直开](game-invites.md)。在各群管理面板独立启用；若未配置，原私聊方式仍有效。

## 游戏、房间和保护

- [斗地主、掼蛋、跑得快](rules-climbing-cards.md) · [四川/广东麻将](rules-mahjong.md) · [升级（拖拉机）](rules-tractor.md)。本版是明确文档化的规则变体，不代表全部地方竞赛规则。四川血战定缺、广东基础平胡；掼蛋友谊赛采用固定升级规则；升级（拖拉机）为双副牌打2单局。
- 房间限本群。一人每群最多一个未结束房间，每群最多 12 桌，全局最多 100 桌。等候房间 30 分钟内需有入座/离座操作；对局最多 4 小时。超时按实际合法动作进行简单托管，不承诺智能水平。关闭游戏会暂停其操作而不是触发处罚，过期会结束；管理员可在房间管理二次确认结束，取消局不计战绩。
- 活跃桌状态写入现有 SQLite；重启后同一群可重新打开并恢复状态，过期或已取消的桌不会复活。已结束的对局只保留结算与座位信息（不保留剩余暗牌）。战绩最多保留 7 天且受每群 100 局、全局 2000 局上限约束，个人显示最近 20 局。排行榜默认不公开个人战绩，自愿开启后只在本群游戏内展示昵称和胜负汇总，可取消公开。
- 服务验证 Telegram 签名、8 小时有效期、群准入、真实成员身份、当前座位、递增版本和每一步牌型。网络或身份查询异常暂停该操作，不接收浏览器提交的分数。局内分数不写入商城或积分账本。后台公开的只有静态界面，游戏 API 必须附 Mini App 真实签名；Bot Token 从不发到浏览器。
- 群升级迁移保留分组游戏配置；原群房间和历史不改写消息或玩家所属群，原桌无法在新群继续。升级服务器镜像则不是群 ID 迁移，原有效房间可恢复。
- 发现 HTTPS 配置错误、端口占用或棋牌模块关闭时，广告查杀不会因此停止。保留原数据库备份，活跃桌暗牌仅保存在服务端数据库，切勿共享数据库或 `.env`。

## 验证

`python -m unittest discover -s tests` 包含独立规则、完整超时对局、真实 SQLite 房间、身份验签、组内隔离、重复版本拦截、规则快照和后台开关。浏览器测试 `tests/browser_game_web_api.cjs` 通过本地真实 HTTP 游戏服务与多个独立浏览器客户端联机，Telegram 签名采用合成测试身份；不使用真实 Bot Token、不连 Telegram 服务器。正式部署后仍需要在自己的 Telegram 群用真实用户验证 HTTPS、私聊 Mini App 启动与权限。

官方 Telegram 文档：[Mini Apps 与签名](https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app) · [私聊 WebApp 按钮](https://core.telegram.org/bots/api#inlinekeyboardbutton)。
