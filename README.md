<p align="center">
  <img src="assets/logo.png" width="160" height="160" alt="AI-智能广告杀手 Logo" />
</p>

<h1 align="center">AI-智能广告杀手 v0.2.3</h1>

<p align="center">
  <strong>开源自托管的 Telegram AI 反广告机器人</strong><br/>
  支持 OpenAI 兼容模型与可选多模态审核 · 群内通过 <code>/config</code> 配置 · Docker 支持 x86-64 和 ARM64
</p>

---

## v0.2.3 更新一览

- 免费抽奖每填写一项就直接回复确认，显示已填进度。开奖时间按分钟填写，例如 `60` 表示 1 小时；填完仍需「预览」→「确认发布」。
- 外链商品上架面板逐项回复确认，明确区分草稿和上架。私聊商城也会确认规格、库存、兑换码等保存结果，并提示商品是否已在成员商城显示。

## v0.2.2 功能回顾

| 入口 | 能做什么 |
| --- | --- |
| `/config` → **模式 / 审核与风控** | 试运行、短时群守护、AI 故障保护、阶梯处罚、图片 OCR / 二维码识别、脱敏样本测试 |
| `/config` → **审核 / 申诉工作台** | 私聊查看审核和申诉、查成员举报、预览重复广告清理、双人批准批量操作 |
| `/config` → **群运营** | 资料库与关键词回复、新人引导、欢迎卡、活动日历与候补、定时公告、贡献徽章、审核规则说明 |
| `/config` → **商城管理** | 规格与库存、兑换码、自提预约、售后、到货提醒、定时上下架和礼包；不代收款 |
| `/config` → **开奖 / 发放任务** | 查看开奖和通知状态，重试只发原通知，不重抽或重复扣库存 |
| `/config` → **模板、自检与试点** | 审核配置模板、Docker / Telegram 自检、私有备份和分群试点 |

管理员先私聊 Bot 发 `/start`，再从本群 `/config` 打开需要私聊的面板。新版扩展模块默认关闭；Bot 所有者在 **模板、自检与试点 → 功能试点** 逐个选择「仅试点」并允许当前群，或选择「开放」。群管理员可暂停本群模块。准入不等于开启该群各项自动行为。原有商城、免费抽奖与申诉不需要重新开启试点。

成员可用 `/community` 打开本群菜单，回复消息用 `/report` 私下举报（不自动封人），私聊 `/mystatus` 查本人处罚和申诉。商城在 `/shop` 打开；兑换码、取货和订单详情通过本人私聊交付。免费抽奖独立，不与商城兑换绑定。

Dockerfile 内含 OCR 和二维码组件；识别不会打开二维码链接。直接运行源码时需另装本地 OCR / 二维码程序，缺少依赖不会停止基本审核。内置备份保存在服务器上，仍可能含群成员或订单数据；不要公开分发。

[30 项验收清单](docs/v0.2.2-validation.md) · [新版商城用法](docs/shop-v0.2.2.md) · [运维与试点](docs/ops-v0.2.2.md)。

## v0.2.1 功能回顾

| 功能 | 在哪里设置 |
| --- | --- |
| **分层审核**：可审核新成员前 3、5 或 10 条，之后按链接、附件等风险信号送审 | `/config` → **豁免 / 绕过规则** |
| **全自动封禁并踢出**：原自动模式名称更新，阈值和灰区规则不变 | `/config` → **模式** |
| **解封申诉**：成员申请后由群管决定解封或维持封禁，不自动加白 | `/config` → **解封申诉** |
| **私聊日志**：可关闭推送或指定本群管理员，支持 `@用户名` 和数字 ID | `/config` → **私聊日志设置** |
| **群商城与免费抽奖**：面板里配置、预览，再确认上架或发布；两者按群默认关闭 | `/config` → **商城管理** / **抽奖设置** |

[Docker 部署（推荐）](#container-install) · [一行 Bash 安装](#source-install) · [双架构构建记录](https://github.com/judy-gotv/AdKiller-AI/actions/workflows/container.yml)

## 🚀 快速部署

两种方式选一种：**推荐使用 Docker 镜像**，无需在服务器本地构建；想用交互式向导和终端管理命令，可选择一行 Bash。

### 部署前准备两项配置
1. **Bot Token**：在 Telegram 找 `@BotFather` 发 `/newbot` 获取 `TELEGRAM_BOT_TOKEN`，并顺手发 `/setprivacy` → 选中你的 Bot → `Disable`（关闭隐私模式，否则机器人读不到群消息）。
2. **你的纯数字 User ID（`OWNER_IDS`，注意不是 `@用户名`）**：私聊 `@userinfobot` 或 `@MissRose_bot` 发 `/id` 即可复制。
   * *(可选 · 防陌生人拉群)* 拉进自己群后，可在 `@BotFather` 发 `/setjoingroups` → `Disable`。

<a id="container-install"></a>
### 方式一：Docker 镜像部署（推荐）

固定版本使用 `ghcr.io/judy-gotv/adkiller-ai:0.2.3`。正式镜像由 [GitHub Actions](https://github.com/judy-gotv/AdKiller-AI/actions/workflows/container.yml) 构建并校验，支持 `linux/amd64` 和 `linux/arm64`。Docker 会按宿主机架构选择镜像；可在 [GHCR 包页面](https://github.com/judy-gotv/AdKiller-AI/pkgs/container/adkiller-ai) 查看已发布标签和镜像摘要。

总想拉取当前稳定版，可以用 `docker pull ghcr.io/judy-gotv/adkiller-ai:latest`（小写），并在新建容器时指定同名标签。恢复备份建议使用固定版本号，避免无意间升级数据库。拉取镜像不会自动更新正在运行的容器。

以下示例用于**全新安装**。在独立目录准备 `.env`，可复制 [v0.2.3 的配置模板](https://github.com/judy-gotv/AdKiller-AI/blob/v0.2.3/.env.example)，填好 `TELEGRAM_BOT_TOKEN` 和 `OWNER_IDS`，再执行：

```bash
docker pull ghcr.io/judy-gotv/adkiller-ai:latest
docker run -d --name adkiller-restore --restart unless-stopped \
  --env-file /opt/jiqiren/.env \
  -v /opt/jiqiren/data:/app/data \
  ghcr.io/judy-gotv/adkiller-ai:latest
docker logs --tail 50 adkiller-restore
```

Bot 启动后，私聊它发送 `/start`，群内使用 `/config`。数据保存在挂载的 `data/`；升级后可用 `docker inspect --format '{{.State.Health.Status}}' adkiller-restore` 查看示例容器的自检状态，再用一条新的 Telegram 命令验证 Bot 能响应。

**从旧版本升级：** 先拉取新镜像。停掉旧实例后，再私下完整备份 `.env` 和 `data/`。原先用 `docker run` 的用户，可先给已停止的旧容器改名，再用上面的命令复用原配置与数据目录。原先用安装脚本的用户也可以继续用 `adkiller update`。同一 Token 不要同时跑两个容器；旧镜像不会自动恢复旧数据库，须留好升级前备份。

<a id="source-install"></a>
### 方式二：一行 Bash 全自动安装并启动（备选）

```bash
bash <(curl -fsSL https://raw.githubusercontent.com/judy-gotv/AdKiller-AI/main/setup.sh)
```

> **手动克隆安装**：`git clone https://github.com/judy-gotv/AdKiller-AI.git && cd AdKiller-AI && bash setup.sh`

### 使用向导完成配置
1. **配置并启动容器**：向导自动拉取代码，隐藏回显输入 **Bot Token**（自动反查并打印 `https://t.me/<username>` 直达链接）与 **超管 ID**，可选一键把机器人换上**AI-智能广告杀手官方头像、名称与简介**，以 `600` 权限生成 `.env`、注册全局终端命令 **`adkiller`** 并构建启动 Docker 容器。
2. **配置 AI 接口与 API Key（随时热更新，不填也能跑）**：
   * **方式 A（推荐 · 私聊点按钮）**：私聊你的机器人发 `/start` → 点 **`🤖 配置 AI 接口 / API Key`** → 选服务商预设或自定义地址 → 填入 API Key，**立即热生效并自动探测多模态识图**，无需重启容器。
   * **方式 B（终端填写）**：在 `setup.sh` 第 3 步直接填写，或随时运行 `adkiller config`；若手动修改了 `.env`，执行 `adkiller restart`（内部使用 `docker compose up -d --force-recreate adkiller`）即可重新加载最新环境变量。
   * **零 Key 硬防模式**：暂不填 API Key 时默认运行保守低误杀的本地硬防（CAS 黑库 / 分层防刷屏 / 木马拦截 / 入群验证 / 应急反炸群 / 群友 `/spam` 举报）。
3. **拉进群设为管理员**：勾选 **删除消息**、**封禁用户**（如需开启入群验证或灰区禁言，请保留限制成员权限）。机器人进群后会自动发一张**AI-智能广告杀手入场报到图**，并自动注册分层 `/` 指令提示菜单；群内发 `/config`（完整支持**匿名群管**与**本群关联频道**；多匿名管修改文案时自动转至个人私聊输入以防串改）即可点按钮开关全部防护。

<details>
<summary>常见 OpenAI 兼容模型预设参考（任意中转皆可用 · 无需超长上下文）</summary>

| 服务商 | `AI_BASE_URL` | 推荐 `AI_MODEL` | 多模态识图 |
| --- | --- | --- | --- |
| **DeepSeek（高性价比推荐）** | `https://api.deepseek.com/v1` | `deepseek-flash` | ✅ 原生支持 |
| **OpenAI** | `https://api.openai.com/v1` | `gpt-5-mini` / `gpt-4.1-mini` | ✅ 原生支持 |
| **Gemini（OpenAI 兼容）** | `https://generativelanguage.googleapis.com/v1beta/openai/` | `gemini-2.5-flash` | ✅ 原生支持 |
| **OpenRouter / New API / Ollama 等** | 填中转或本机 `/v1` 地址 | 填任意模型名 | 自动探测 |

> **💡 关于上下文长度与 Token 消耗**：AI-智能广告杀手采用**无状态单次判别**（不会把整群历史聊天越滚越长），实测单次审核输入仅约 **1.2K～2K tokens**（且静态 System Prompt 吃满 Prefix KV Cache，命中率约 65%～70%）。因此**不需要追求 200K / 1M 超长上下文模型**——任意 **8K～128K 上下文**的轻量快模型即完全足够；云端模型也绝不会触发长上下文阶梯加价；本地 Ollama / vLLM 自部署可把上下文开在 `8K～16K` 节省显存。

</details>

<details>
<summary>🔄 从旧版安装迁移（保留 <code>.env</code> 与 <code>data/</code>）</summary>

旧版安装在 `/opt/shieorange`、数据库为 `data/shieorange.db`。按下面步骤无损迁移（**完整保留原 `.env` 密钥与历史数据**）：

```bash
# 1. 停止旧容器并备份 .env 与 data/
cd /opt/shieorange && docker compose down
mkdir -p /tmp/adkiller_bak
cp -a /opt/shieorange/.env /opt/shieorange/data /tmp/adkiller_bak/

# 2. 从本仓库全新克隆，并还原 .env 与 data/（数据库文件改名为新名字）
cd /opt && mv shieorange shieorange.old
git clone https://github.com/judy-gotv/AdKiller-AI.git AdKiller-AI
cp -a /tmp/adkiller_bak/.env /opt/AdKiller-AI/
mkdir -p /opt/AdKiller-AI/data
cp -a /tmp/adkiller_bak/data/shieorange.db /opt/AdKiller-AI/data/adkiller.db
chmod 600 /opt/AdKiller-AI/.env

# 3. 刷新终端快捷命令并重建启动（此后即可直接使用 adkiller update）
cd /opt/AdKiller-AI
bash setup.sh --install-cli
docker compose up -d --build --force-recreate
```
确认运行正常后，再手动清理 `/tmp/adkiller_bak` 与 `/opt/shieorange.old`。

</details>

### 终端快捷管理命令 `adkiller`
安装完成后，在服务器任意目录直接输入 **`adkiller`** 即可打开交互式管理菜单：
* `adkiller` — 打开主菜单（预览运行状态、守护群数、直达链接、模型来源与快捷操作）
* `adkiller status` — 查看运行状态总览 + 子菜单（**广告击杀明细 / 疑似排查 / 模型与 Token 汇报**）
* `adkiller config` — 重新进入交互式配置向导
* `adkiller brand` — 一键把机器人换上AI-智能广告杀手官方头像、名称与简介
* `adkiller update` — 拉取最新版本并自动重建重启
* `adkiller restart` — 重建并重启容器（自动重新加载修改后的 `.env` 环境变量）
* `adkiller logs` / `stop` — 实时日志 / 停止服务

### Telegram 私聊一键更新

Linux systemd 部署可启用宿主机更新服务。服务每分钟检查 GitHub `main`，发现新版本时向 `OWNER_IDS` 配置的主人私发「一键更新」。机器人重启后，宿主机服务会回报版本和结果。

先用终端更新到支持此功能的版本，并在 `.env` 填写 `OWNER_IDS`。从部署目录安装服务：

```bash
sudo install -m 0644 deploy/adkiller-updater@.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now "adkiller-updater@$(systemd-escape --path "$PWD").service"
```

点按钮后，更新器校验通知对应的提交、构建并跑测试，再替换机器人容器。新版启动失败时会恢复上一版容器。宿主机更新服务支持本仓库的 `main` 分支。

---

## 🔒 数据存储与隐私边界

* **数据存在哪里（本机 SQLite）**：所有群配置、白名单、封禁/禁言记录、统计计数与私聊录入的模型配置均保存在你服务器的本地 `data/adkiller.db` 中；AI-智能广告杀手本身不设任何官方云端、中转服务器或遥测上报。
* **外部请求发给谁（按实际开启的功能）**：
  * **AI 语义 / 识图审核**（填入 `AI_API_KEY` 后启用）：待审消息摘要、近期群聊上下文及必要时的图片/贴纸缩略图会发往**你自己配置的模型 API 地址（`AI_BASE_URL`）**，受对应模型服务商的隐私政策约束。若希望聊天内容完全不出内网，可将 `AI_BASE_URL` 指向本机/内网自部署 OpenAI 兼容服务（如 Ollama / vLLM），或留空 `AI_API_KEY` 仅启用本地硬防。
  * **CAS 全球黑库查询**（默认开启，可在 `/config` 随时关闭）：新成员入群或首次发言时，会向 `api.cas.chat` 查询该账号的纯数字 User ID（不发送任何聊天消息内容）。

---

## ✨ 核心特点

### 1. 开箱即用，无 AI 也能防，有 AI 更强
* **本地硬防 + AI 语义分层协同**：不填 `AI_API_KEY` 或上游故障时自动维持本地硬防护；**本地关键词规则默认关闭**（避免中文多义词误伤，接入 AI 后全交语义判别，也支持在 `/config` 单群一键按需开启）。
* **单模型全兼容 + 自动探测多模态**：启动或更换 Key 时自动发测试图探测——支持识图则自动开启图片/贴纸/视频缩略图反广告，不支持则清晰提示并自动降级为纯文本 + 全载体透视模式。
* **一键品牌化 & 入场仪式感**：支持在安装向导、`adkiller brand` 或私聊 `/start` 一键设置AI-智能广告杀手满圆头像、名称与简介（亦支持上传自定义图片/文案）；机器人进群自动发送AI-智能广告杀手入场报到图。
* **多维度运行状态与 AI 战报**：Linux 终端 `adkiller status` 与 Telegram 私聊 `/start` → **📊 运行状态与战报** 双端同步，实时查看守护群数、今日/累计击杀详情（命中方式 + 理由）、疑似灰区与复读排查、以及模型引擎/缓存命中/Token 消耗汇报。
* **安全权限隔离 & 防陌生人白嫖**：
  * **默认开启「🔒 仅超管可拉群」**：非超管（`OWNER_IDS`）将机器人拉入陌生新群时自动 `leave_chat` 退群并私聊告警超管（0 Token 消耗），也可在私聊 `/start` 一键切换，或搭配 `.env` 的 `ALLOWED_GROUP_IDS` / `@BotFather` `/setjoingroups -> Disable` 双重锁定；
  * `.env` 的 `OWNER_IDS` 优先级最高；留空时通过启动日志一次性 15 分钟 `/claim <口令>` 认领（防抢注）；完整支持**群匿名管理员**与**关联频道**唤出面板（当群内存在多位匿名管理员时，文本配置输入会自动引导至个人私聊，避免互相串改）；所有按钮操作均实时核验真实管理员权限，撤职即撤销私聊日志订阅。

### 2. 全维度反绕过防线
* **全载体透视**：自动剥出 **隐形超链接 (`text_link`)、网页预览隐藏链、内联按钮链接、外部内联机器人 (`via @xxxbot`)、分享联系人名片 (`contact` 含 vCard)、地点卡片、语音/视频圈、外部引用、转发来源、频道马甲、投票 (`poll`)、转发动态 (`story`)、付费媒体 (`paid_media`)、发件人 Bio 与主页个人频道简介**。
* **字符反混淆 & 混淆引流昵称识别**：自动剥离正文零宽隐形字符（`\u200b` 等）并做 Unicode NFKC 还原；同时自动剥离昵称/绑定频道里的刻意符号隔断与数字插字混淆（如 `-点-简界*·看·橡·-木`、`🔥*抖音1代2刷🔥`），专杀「混淆引流昵称 + 群内只发单个数字蹭曝光」广告号。
* **空白协议号画像风险加权 & 正常群友保护**：自动识别「无真实头像 + 乱码/两段纯字母昵称 + 主页 Bio 空白」批量广告号画像；同时内置**正常群友主页挂博客/GitHub/技术频道链接防误杀红线**，正常群聊绝不因主页带链接被误封。
* **超管私聊转发样本诊断**：超管在私聊里直接把漏网广告转发给机器人，即可当场试跑全载体透视 + AI 评分并将原始 Bot API 结构存入本地 SQLite 便于排查调优（非超管转发一律忽略）。
* **成员与频道默认仅审首条**：每个群按发言身份只审核第一条，有正常发言记录的成员直接沿用历史记录。后续发言继续经过刷屏、危险文件等硬规则。普通 `/start` 和标准深链接参数免审。群管理员可在 `/config` → **豁免与绕过规则** 中选择仅审首条、分层审核或持续审核。
* **分层审核（按群开启）**：普通成员先审核前 3 条符合条件的原始消息（可选 3 / 5 / 10 条），之后只在包含链接、转发、媒体等风险信号时送审。已有足够正常发言记录的成员直接按风险筛选；编辑不占初审名额，但新增风险信号仍可送审。外部频道在此模式仍仅审首条，现有豁免和硬规则不变。
* **防事后编辑 & 拆分消息聚合**（持续审核模式）：同时监听 `message` 与 `edited_message`。自动串联同一人近 10 分钟内最多 5 条连续发言送审，抓出拆成多条发的连环软广。
* **灰区复读升权 & 团伙复读 AI 核验**：持续审核时，单次 50～79 分疑似软广在 24 小时内反复发送会升权并追删副本。参与审核的消息如在 60 秒内由 ≥ 3 个不同账号发送相同内容，会触发 AI 核验。确认为广告后仅封当前发言人并向管理员推送逐人复核卡片。
* **分级处置**按群内审核阈值执行。首条短句与长句使用同一阈值。普通账号得分达到封禁阈值（默认 ≥ 80）时会删消息并永久封禁。灰区（默认 65～79，可开关）会删消息并禁言 24 小时。在频道审核模式下，明确广告可删消息，频道封禁由管理员决定。
* **实用防护全家桶（全部 `/config` 一键开关）**：
  * **免费 CAS 全球黑库前置秒杀**（入群瞬间 & 首次发言 0 AI 成本拦截）；
  * **简易 1 点选「🍊 橘子」入群验证**（默认关闭，不与其他验证 Bot 冲突，验证完成或超时自动清消息）；
  * **群内封禁播报 & 定时自毁**（默认 30 分钟自动删除、重启不丢倒计时；`/config` → **📢 封禁播报 ▸** 支持自定义模板与自毁时长）；
  * **一键应急 `/antiraid` 反炸群**（自动静默限制新入群账号）；
  * **木马安装包拦截**（`.apk`/`.exe`/`.msi`/`.bat`/`.scr` 等）；
  * **相册去重 & 分层限流防刷屏**（`media_group_id` 合并算 1 条；普通群友首次仅 60 秒冷静限流）；
  * **洁癖自动清理进退群系统通知**；
  * **群友 `/spam` / `/report` 远程举报**（带防刷限流，管理员私聊一键处决）；
  * **高效缓存**：100% 静态 `SYSTEM_PROMPT` 吃满 Prefix KV Cache + 30 分钟按群隔离的重复广告指纹缓存。

---

## 📖 常用指令

> 机器人启动时会自动按「私聊 / 群成员 / 群管理员」分层注册 Telegram `/` 菜单提示。

| 指令 | 位置 | 作用 |
| --- | --- | --- |
| `/start` | 私聊 | 查看直达链接、**📊 运行状态与战报**、一键配置/更换 AI Key、**一键更换机器人头像/名称/简介**、快捷打开各群面板 |
| `/start` | 群内（管理员） | 唤出AI-智能广告杀手守护状态与管理面板快捷按钮（30 秒后自动清理，支持匿名群管） |
| `/config` | 群内 / 私聊 | 打开可视化按钮面板（含 **📢 封禁播报**、**🛡 豁免/绕过规则**、今日战果与 Token 统计） |
| `/settopic <主题>` | 群内 | 选填群主题降低误杀（`/settopic clear` 恢复默认） |
| `/antiraid [分钟]` | 群内 | 开启应急反炸群（默认 60 分钟；`/antiraid off` 关闭） |
| `/spam` 或 `/report` | 群内回复消息 | 群友举报漏网广告至管理员私聊一键处决（管理员使用直接秒封） |
| `/trust` / `/untrust` | 群内回复消息 | 加入/移出本群永久白名单 |
| `/sban` | 群内回复消息 | 管理员一键秒封、清空历史并写入重复广告黑库 |
| `/appeal` | 私聊 | 查看并提交自己的解封申请（群管开启后可用） |
| `/shop` | 群内 | 浏览本群商品目录（群管开启后可用） |
| `/raffle` | 群内 | 查看免费抽奖提示；报名请点活动卡片 |

## 📦 GitHub Actions 镜像发布

`main` 和 PR 会跑测试；版本标签用于发布镜像。如果标签构建未自动触发，打开 GitHub Actions → **Multi-arch container** → **Run workflow**，选 `main` 并输入已存在的标签（如 `v0.2.2`）。工作流检出标签源码、核对版本、运行回归测试，再构建并检查两种架构的镜像。对包含新版测试的标签，发布前后都会在容器内离线验证中文 OCR 和二维码。正式发布保留版本标签；仅把最新且通过校验的稳定版同时标为 `latest`，重跑历史标签不会将 `latest` 倒退。不会部署线上 Bot。


## 📝 自动封禁、解封申诉与私聊日志

- **全自动封禁并踢出**是现有自动模式的新名称，仍使用 Telegram 原有封禁动作（会移出成员并禁止重新加入），不改变阈值、灰区和观察模式。
- **解封申诉（按群默认关闭）**：在 `/config` 开启后，本 Bot 新执行的用户封禁可提交申诉。可收到 Bot 私聊的成员会看到「申请解封」按钮；没收到的可主动私聊 Bot 发送 `/appeal`。开启前的旧封禁不会补建申请。
- 申诉自动发送给本群有封禁权限、且能收到 Bot 私聊的管理员；优先尝试指定的日志管理员。管理员点「确认解封」或「维持封禁」，不会自动解封、添加白名单或把用户拉回群。若私聊不可达，申请人会看到申请已保存，可稍后重试。
- **私聊日志设置**：可开关封禁审计及举报的私聊推送，或指定一位有封禁权限的本群管理员（支持 `@用户名` 或数字 ID）。接收人须先私聊 Bot 发送 `/start`；确认可收后才替换原绑定。关闭推送不删除绑定或本地审计，也不关闭解封申诉。指定的管理员失权后停止给其发送；可在面板绑定其他管理员或恢复默认接收方。

## 🛒 可选群商城与免费抽奖

两个功能都按群默认关闭。群管理员可在群内 `/config` 分别开启。群内命令不会自动推送商品，商城只提供外部店铺链接，不处理支付、订单或收货地址。

群管理员在 `/config` 可进入 **商城管理** 或 **抽奖设置**。填字段时回复机器人发出的对应提示，完成后先预览再确认，未确认不会上架或发布。面板只允许打开它的管理员操作；草稿 20 分钟后过期。

- **商城管理**：按键新增商品，分别填写名称、价格、购买链接和可选照片；商品列表内可逐件确认下架。
- **抽奖设置**：分别填写活动名称、奖品名称、奖品总份数、中奖人数和开奖时间。每名中奖者固定 1 份，中奖人数不能超过总份数。时间支持发布后 1–10080 分钟，或带时区的指定时间（例如 `2026-12-25 20:00 +08:00`，须在未来 7 天内）；群内打开的话题面板会将活动发布到该话题。面板还可确认取消正在进行的抽奖，或查看最近 5 场结果。

### 快捷指令

- `/shop`：打开群商城；`/shop 12`：看编号 12 的商品及图片。分页与商品列表按群隔离。
- `/shopadmin add 名称 | 价格 | https://店铺链接`：添加商品。若要添加图片，可回复一张商品照片再发此指令。每群最多 50 件商品。
- `/shopadmin remove 12`：下架编号 12。已经发出的历史列表不会自动修改。
- `/raffle create 奖品 | 30 | 2`：发布免费抽奖，约 30 分钟后抽选最多 2 位成员。每群同时只开一场，每位已验证为群内成员的账号只能报名一次。不收费、不要求购买。请先向群成员说明奖品及领取方式。
- `/raffle cancel`：在截止前取消；关闭抽奖开关也会取消本群仍未结束的活动。截止时间和结果存于原卡片和本地数据库，重启后可继续处理（超过截止时间 24 小时不再尝试补发卡片更新）。如原卡片已删除，管理员可用 `/raffle result 编号` 查看结果。奖品由管理员线下确认和发放。
- 抽奖只保留必要的报名账号和名称；开奖或取消后删除报名名单，保留报名数和中奖结果用于恢复及核对。请保留 Bot 的管理员身份，以便实时检查成员。

## 📄 开源协议

[MIT License](LICENSE)
