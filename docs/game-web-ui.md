# 可视化棋牌桌（Telegram Mini App）
 
- 在 Telegram 内从已启用游戏的群入口打开；普通浏览器没有 Telegram 登录数据时只展示入口指引。
- 大厅列出服务器允许的游戏、空闲房间和可重返的本人对局。邀请房间需要点击「确认加入」，不会凭链接自动加入。房主等满员后开始。
- 棋牌桌显示己方手牌、公开牌面、对手的剩余手牌数、公开副露与结算信息。点击手牌选择，再点击对应操作按钮。游戏规则和裁决由服务器负责，浏览器不会自行发牌或生成虚拟对手。
- 每次操作包含当前房间版本号，服务器校验当前行动者、牌张和合法动作。网络错误不会自动重复出牌；界面刷新最新房间状态。
- 可重返未结束对局，行动时钟只是显示，超时动作由服务器处理。桌面和手机布局使用本地 CSS，不下载第三方牌面素材。
- 私人战绩默认不向群内公开；群排行需要主动同意公开昵称与对局统计。支持随时关闭。
- 六种游戏均为免费娱乐，战绩不可充值、下注、提现或兑换现金。

## 开发验证

```sh
python -m unittest discover -s tests -p 'test_game_web_assets.py' -v
node tests/game_web_dom.cjs
# 可选本地 Chromium 真实布局 / 浏览器回归（需安装 Node playwright 与 Chromium）
CHROMIUM=/usr/bin/chromium SCREENSHOT=/tmp/game-table.png node tests/browser_game_web.cjs
```

DOM 与浏览器测试使用模拟 API/Telegram initData，验证界面操作与接口契约，不验证 Telegram 登录签名或线上服务。线上测试需配置真实 HTTPS Mini App 地址，并使用测试群内合法用户。游戏服务器负责独立校验身份及权限。
