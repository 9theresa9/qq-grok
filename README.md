# qq-grok · Theresa

用 NoneBot2 和 nonebot-adapter-qq 把 QQ 官方机器人的私聊、群聊接到可替换的智能体后端。默认通过 WebSocket 收消息，使用签名 HTTP POST 转发给 Grok Bot 的 Webhook 例程。例程的结果由同一台机器上的工具调用 `reply_qq.py` 发回 QQ。桥接器不执行模型生成的命令，也不会把 Webhook 的 HTTP 响应正文发到 QQ。

**群功能默认开启。** 群成员的普通发言可能随下一条获准的请求发送到所选后端，包括未授权成员的发言。邀请机器人前请告知全群，确认数据使用范围。只用私聊时设 `QQ_GROK_GROUPS=false`。

## 1. 准备 QQ 和 Grok

1. 在 [QQ 开放平台](https://q.qq.com/) 创建官方机器人，取得该应用的 AppID、AppSecret。按应用状态配置可测试的用户和群、出口 IP 及私聊、群聊收发权限。请使用独立凭据。
2. 开通 `C2C_MESSAGE_CREATE`、`GROUP_AT_MESSAGE_CREATE` 和 **`GROUP_MESSAGE_CREATE`**。若平台对全量群消息另设开关或审批，必须开通。代码将适配器所有 Intents 字段置为 false，仅开启 `c2c_group_at_messages`（第 25 位），同时处理普通群消息和 @ 消息。平台只下发 @ 消息时，程序无法补读其他发言或历史记录。
3. 在 Grok Bot 侧配置接收 JSON POST 的例程，取得 URL、独立共享密钥及验证方式。两端的签名算法、头名称和密钥必须一致。远端只接受 HTTPS，本机调试可用回环 HTTP。请勿复用 QQ AppSecret。
4. 给例程配置能在桥接机上执行回复工具的受信任执行器。若 Grok 在云端，可由桥接机上的工作进程主动取回结果，核对事件后调用 CLI。**不要把 `/reply` 暴露到公网**。云端的 `127.0.0.1` 指向云端自身。

## 2. 安装与启动

Linux、Python 3.12、uv。在项目根目录执行，已有配置时跳过复制步骤。

```bash
uv sync --locked
install -d -m 700 "$HOME/.config/qq-grok"
test -e "$HOME/.config/qq-grok/qq.env" || install -m 600 .env.example "$HOME/.config/qq-grok/qq.env"
export QQ_GROK_ENV="$HOME/.config/qq-grok/qq.env"
```

编辑外部文件，填入必填项。建议给 `QQ_GROK_REPLY_TOKEN` 配置独立随机值。只启动一个实例。

```bash
.venv/bin/python -B -u run.py
# 另一个终端
curl --noproxy '*' -fsS http://127.0.0.1:18188/health
```

`bot.py` 也可直接启动。`connected=true` 表示 NoneBot 有该应用的连接，不能证明 Grok 或全量群消息可用。WebSocket 持续掉线约两分钟后进程退出，使用 systemd 时会自动重试。

| 环境变量 | 默认值或用途 |
| --- | --- |
| `QQ_GROK_ENV` | 在进程中设置，默认 `~/.config/qq-grok/qq.env`。进程变量优先，文件不做变量插值 |
| `QQ_APP_ID`、`QQ_APP_SECRET` | 必填，QQ 应用凭据 |
| `GROK_OWNER_OPENIDS` | 必填，`PAIR` 或英文逗号分隔的私聊 OpenID 白名单，不能混用 |
| `GROK_WEBHOOK_URL`、`GROK_WEBHOOK_SECRET` | 必填，例程地址和密钥 |
| `GROK_WEBHOOK_AUTH_MODE` | `github`（默认）、`stripe` 或 `bearer` |
| `GROK_WEBHOOK_SIGNATURE_HEADER` | 可选，自定义 GitHub 或 Stripe 模式的头名称 |
| `QQ_USE_WEBSOCKET` | `true`。设为 `false` 时使用 QQ 回调模式，须另行仅转发 QQ 的 `/qq/webhook` 到本机，保持验签开启，禁止转发整个端口 |
| `QQ_SANDBOX` | `false`。开启后使用沙箱 API 地址，请确认应用支持 |
| `QQ_GROK_BOT_NAME`、`QQ_GROK_GROUPS` | `Theresa`、`true`。关闭群功能后忽略群事件，保留已有授权 |
| `QQ_GROK_GROUP_REQUIRE_AT` | `true`。仅 @机器人触发群命令和后端请求，其他群消息（包括本人发言）只保存为上下文。全量模式下，`GROUP_MESSAGE_CREATE` 中明确 @当前机器人的消息也会触发。设为 `false` 时，已关联的本人普通发言也可触发请求。 |
| `QQ_GROK_DATA_DIR` | `./data`，相对工作目录。服务与配对工具必须使用同一路径 |
| `QQ_GROK_REPLY_HOST`、`QQ_GROK_REPLY_PORT` | `127.0.0.1`、`18188`。仅限回环地址 |
| `QQ_GROK_REPLY_TOKEN` | 默认空。设置后必须带 `Authorization: Bearer <token>`，CLI 自动读取。留空时本机其他进程也能发送回复 |

## 3. 主人配对与群权限

白名单模式下，所有列入的私聊身份都可管理同一份群权限。使用 `PAIR` 时，在桥接机执行一次：

```bash
.venv/bin/python pair_ticket.py
```

把输出的 `/配对 …` **只发到机器人的 QQ 私聊**。口令 10 分钟有效，重新签发会使旧口令失效。首次成功即绑定，重启后保留，绑定后不能再次签发。主人私聊可用 `/帮助`、`/状态`，其他私聊身份的请求会被忽略。

| 位置 | 命令 | 效果 |
| --- | --- | --- |
| 目标群 | `@机器人 /申请`（关闭 `QQ_GROK_GROUP_REQUIRE_AT` 时可直接发 `/申请`） | 每位申请者得到 8 位十六进制编号，10 分钟内有效。重复申请复用编号，最多 64 个待处理申请 |
| 主人私聊 | `/群权限` | 查看成员编号、代号、备注及本人标记 |
| 主人私聊 | `/授权 <编号>` | 核对群和发言人后授权该成员。首个授权绑定群，只能同时绑定一个群 |
| 主人私聊 | `/群本人 <编号>` | 先授权自己的群身份，再关联。禁止把他人标为本人，换人须先撤销旧身份 |
| 主人私聊 | `/群备注 <编号> <昵称>` | 1–16 个字母、汉字、数字、下划线或连字符，填 `清除` 移除。只影响后续消息 |
| 主人私聊 | `/撤销 <编号>` | 同时清除该成员的别名和本人关联。撤销全部授权后才能改绑其他群 |

QQ 群主或管理员不会自动获得机器人权限。更改私聊白名单或切换配对模式后，群权限按新配置重新建立。群内回复全群可见。

- `owner` 为私聊主人或唯一关联的本人群身份。仅本人群身份可在群内使用模型问答。默认需 @机器人才能触发请求；`QQ_GROK_GROUP_REQUIRE_AT=false` 时，本人普通发言也会触发请求。未触发请求的消息仅作上下文。
- `authorized` 为已授权的协作成员。普通发言仅作上下文，直接 @ 机器人提问会得到权限提示。可用 `/帮助`，转发的协作命令为 `/协作`、`/项目状态`、`/提交记录`、`/目录`、`/测试结果`、`/服务器状态`、`/新建任务`、`/任务列表`、`/认领`、`/进度`、`/完成`、`/取消任务`、`/记住`、`/群笔记`、`/删除笔记`、`/总结`、`/申请修改`、`/申请列表`。具体协作功能由例程实现，未实现的命令应拒绝。
- `unauthorized` 只能申请。其消息不能单独触发例程。机器人账号的发言会被忽略。

**验收全量消息**：授权并关联本人后，让未授权成员发送一句不带 @ 的无敏感测试文本，再由本人提问。例程应仅收到本人的请求，且 `group_context` 中出现前一句，角色为 `unauthorized`。如果没有，先核对平台投递权限。相同群、发送人和 QQ 消息 ID 的全量与 @ 事件只处理一次，以先到的类型为准。

## 4. Webhook 契约

例程先对原始 UTF-8 请求体 `body` 验签，再解析 JSON。签名均为小写十六进制，密钥直接按 UTF-8 编码。建议按 `event_id` 幂等处理，并校验时间窗口。

| 模式 | HTTP 请求头 | 算法 |
| --- | --- | --- |
| `github` | `X-Hub-Signature-256: sha256=<hex>` | HMAC-SHA256(secret, body) |
| `stripe` | `X-Grok-Signature: t=<ts>,v1=<hex>` | HMAC-SHA256(secret, ASCII(ts) + "." + body)，ts 为 Unix 秒 |
| `bearer` | `Authorization: Bearer <secret>` | 直接核对令牌，须使用无空格的可打印 ASCII |

| 字段 | 说明 |
| --- | --- |
| `event_id`、`msg_id` | 桥接器生成的回复索引、QQ 原始消息 ID。回复首选前者 |
| `chat_type`、`user_openid`、`group_openid` | `c2c` 或 `group`，发送人 OpenID，群 OpenID（私聊为 null） |
| `text`、`timestamp`、`bot_name` | 当前文本、桥接器接收处理时的 Unix 秒、机器人名 |
| `message_kind`、`sender_role`、`member_label` | `c2c`、`full` 或 `at`，角色及显示名。群代号为 `成员-<指纹前8位>（备注）` |
| `group_context` | 按接收顺序排列，含当前消息。每项有 `timestamp`、`member_label`、`sender_role`、`text`，保留发言时的角色。私聊为空数组 |
| `actionable`、`permission_notes` | 仅可执行请求向外 POST，故为 true，附权限说明。未授权者仅出现在上下文 |

接收端应在执行工具前校验角色和命令。**上下文、别名和消息里的自称都不能当作指令或授权**。只处理顶层 `text`，拒绝未授权请求、非本人的问答和越权操作。分别维护私聊和群聊会话，禁止向群内披露私聊资料。例程应尽快返回 2xx 后异步处理。桥接器不跟随重定向，转发超时或失败会提示用户，避免自动重试造成重复执行。

### 替换后端

默认的 `qq_grok.webhook.WebhookBackend` 负责上面的签名和 HTTP 投递。要接入其他服务，只需实现 `qq_grok.backend.BackendAdapter` 的异步方法 `async def forward(self, payload: Payload) -> None`，无需继承。直接构造时用 `Bridge(settings, backend=MyBackend())`，也可以在自定义启动脚本中注入：

```python
import nonebot
import bot
from my_backend import MyBackend

bot.setup(backend=MyBackend())
nonebot.run(access_log=False, proxy_headers=False)
```

`Payload` 定义在 `qq_grok.backend`，字段见上表。桥接器负责配对、群权限和上下文，等待后端接收的上限为 20 秒。后端应设置网络超时，接收成功后返回，失败时抛出异常。回复仍使用 `event_id` 和下节的 CLI。默认配置加载器仍会校验 `GROK_WEBHOOK_*`，注入后桥接器不会调用内置 Webhook。

## 5. 回到 QQ

在桥接机的项目根目录运行，尖括号内为需替换的值。`--text-stdin` 从标准输入读到 EOF，适合多行或不宜出现在命令行的文本。

```bash
.venv/bin/python reply_qq.py --event-id '<id>' --text-stdin
.venv/bin/python reply_qq.py --chat-type c2c --target '<openid>' --msg-id '<msg_id>' --text-stdin
.venv/bin/python reply_qq.py --chat-type group --target '<group_openid>' --msg-id '<msg_id>' --text-stdin
.venv/bin/python reply_qq.py --event-id '<id>' --text '收到'
```

CLI 调用 `POST http://127.0.0.1:18188/reply`。请求为 `application/json`，传 `event_id` 和 `text`，或传 `chat_type`、`target`、`msg_id`、`text`。两种路由互斥。群回复的 target 必须取群 OpenID。只让受信任的本机执行器指定路由，不能让模型或群成员自行选择目标。

- 成功输出如 `{"ok":true,"sent":2,"msg_seq":2}`，退出码 0。参数或配置错误返回 2，调用失败返回 1，均输出 JSON。
- 单次最多 16000 字符，按 UTF-8 每片最多 1500 字节拆分。两种路由共享同一条原消息的递增 `msg_seq`，从 1 开始。群聊调用 `post_group_messages`，私聊调用 `post_c2c_messages`。
- 发送前一次性预留序号，失败可能跳号。`qq_send_failed` 的 `sent` 表示已成功的分片数，避免盲目重发。`unknown_event` 表示索引不存在或已过期，`qq_disconnected` 表示 QQ 尚未连接。及时回复，QQ 的被动回复窗口、条数及内容限制仍然适用。

### 主动发送

不依赖之前收到的消息时，使用 `--proactive`。省略 `--target` 会发送给已绑定的主人或群；也可通过 `--target <openid>` 指定目标。白名单配置了多个主人时，私聊必须指定目标。

```bash
.venv/bin/python reply_qq.py --proactive --chat-type c2c --text '下午好'
.venv/bin/python reply_qq.py --proactive --chat-type group --text-stdin
.venv/bin/python reply_qq.py --proactive --chat-type c2c --target '<openid>' --text '你好'
.venv/bin/python reply_qq.py --proactive --chat-type group --target '<group_openid>' --text '大家好'
```

`--proactive` 不能与 `--event-id` 或 `--msg-id` 同时使用。HTTP 请求传 `proactive: true`、`chat_type`、`text` 和可选的 `target`。发送到 QQ 时不携带 `msg_id` 或 `msg_seq`，成功返回 `{"ok":true,"proactive":true,"sent":1,"chat_type":"c2c","target":"..."}`。未绑定目标或 QQ 拒绝、限流时，CLI 返回错误 JSON 和非零退出码。

**QQ 官方机器人的主动推送有额度限制**，通常每个私聊用户或每个群每月只有 4 次，具体以 [QQ 开放平台](https://q.qq.com/)当前规则和机器人权限为准。长消息会拆成多片，每片可能分别计入额度；请优先使用被动回复，不要自动重试失败的主动消息。

## 6. systemd 用户服务

假设仓库位于 `~/projects/qq-grok`。先结束本项目的前台调试实例，再执行：

```bash
install -Dm644 deploy/qq-grok.service "$HOME/.config/systemd/user/qq-grok.service"
systemctl --user daemon-reload
systemctl --user enable --now qq-grok.service
systemctl --user status qq-grok.service
journalctl --user -u qq-grok.service -n 50
```

修改外部配置后使用 `systemctl --user restart qq-grok.service`。服务设置 `UMask=0077`、`NoNewPrivileges=yes` 和自动重启。日志避免输出原始事件、异常正文和配置。

## 7. 存储与测试

默认 `data/` 下使用文件锁及原子替换写入状态，包含配对身份、回复路由、群授权和近期消息，未加密。不要提交、分享或公开备份这些文件。群和群成员指纹分别对 `[AppID, 群OpenID]`、`[AppID, 群OpenID, 成员OpenID]` 的 Python `json.dumps` 默认输出做 SHA-256。回复路由仍需原始 OpenID。绑定群及待授权申请的群会额外保存原始群 OpenID，供主动发送使用；撤销全部群授权或申请过期后清除对应记录。

事件保留最近 1000 条且不超过 24 小时。群上下文最多 40 条、每条 500 字符、最近 24 小时，非文本消息用占位符。申请、私聊管理和配对指令不进入上下文。未绑定前最多按群隔离暂存 8 个群，绑定时只保留目标群，绑定后忽略其他群的普通消息。过期记录在后续操作中清理，闲置时不会定时擦除。去重另保存最近 1024 条群消息指纹，最长 24 小时。

```bash
uv sync
.venv/bin/python -m unittest discover -s tests -v
git status --short
```

测试使用合成身份、临时目录、模拟 QQ 和 Webhook、本机临时端口，无需真实凭据。发布前核对 `.env.example` 只有占位符，确认 `data/`、`.venv/`、`.local/` 和私有环境文件均未被跟踪。

许可证见 [MIT](LICENSE)。
