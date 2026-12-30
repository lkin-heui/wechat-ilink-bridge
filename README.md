# wechat-ilink-bridge

把微信私聊接进你自己的 AI agent 的自建桥接程序，基于腾讯 iLink / ClawBot 通道。

A self-hosted bridge that connects WeChat direct messages to your own AI agent via Tencent's iLink / ClawBot channel.

```text
微信私聊
  -> 腾讯 iLink / ClawBot 通道
  -> serve 长轮询收消息
  -> inbox/<message_id>.json
  -> 你的调度器唤醒 agent 执行
  -> outbox/queue/<message_id>.json
  -> serve 调 sendmessage 回复微信
```

桥只负责收发和落文件；“唤醒谁执行”这一层由你自己的 agent 运行环境实现（文件契约见 [`examples/agent-integration.md`](examples/agent-integration.md)）。这样桥接核心可以复用到任何能被调度唤醒的 agent，不绑定某一家平台。

## 功能

- `login`：向 iLink 申请登录二维码，生成 `login-qr.png`
- `wait-login`：轮询扫码状态，成功后保存 session（支持手机验证码）
- `serve`：长轮询收消息、按 `message_id` 去重、保存 inbox、扫描 outbox 并发送回复
- `send`：把一条针对某个入站 `message_id` 的回复放入 outbox 并尝试发送
- `status`：输出脱敏状态，不打印完整凭据
- 单文件实现，HTTP 只用 Python 标准库；唯一第三方依赖是 `segno`（生成二维码 PNG）
- 只处理扫码绑定用户本人发来的私聊文字消息；群消息和其他人的消息会被跳过
- 回复重试复用同一个 `client_id`，让服务端有机会按 `client_id` 幂等去重
- `ret` / `errcode` 为 `-14`（账号会话暂停）时退避等待，不密集重试

## 能力边界

- 目前只做私聊文字（微信若提供语音转写，可当文字处理）
- 入站图片 / 文件 / 视频不会作为内容收到，只会有一条媒体消息记录
- 出站图片 / 视频不能原生发送，常见做法是把媒体放到一个链接里发到微信，用微信内置浏览器打开

## 前置条件

- 一台能常驻联网的 Linux 电脑或云电脑
- Python 3.11 以上（实测 3.12）
- 微信里能看到并启用 ClawBot 插件
- 这台电脑能直达 `ilinkai.weixin.qq.com`；若必须走代理，要让常驻服务也能拿到同样的代理环境
- 你的 agent 能被某种调度机制唤醒执行；只有桥、没有执行层时，它只能收消息

## 安装

```bash
git clone https://github.com/<your-username>/wechat-ilink-bridge.git
cd wechat-ilink-bridge
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
chmod +x run.sh serve-run.sh
./run.sh status
```

首次 `status` 应显示 `logged_in: false`，表示程序和目录结构正常，只是还没扫码。

## 扫码登录

先拿好手机，再生成二维码（二维码有时效，不要提前很久生成）：

```bash
./run.sh login
```

打开同目录生成的 `login-qr.png`，用微信扫一扫并在手机上确认，然后：

```bash
./run.sh wait-login
./run.sh status
```

如果状态轮询返回需要验证码，按手机上显示的内容运行：

```bash
./run.sh wait-login --verify-code '<手机上显示的验证码>'
```

登录成功后会生成 `state/session.json`。**这个文件含 `bot_token`，等同登录凭据**：只能留在你自己的机器上，权限保持 `0600`，绝不能提交到 git、发给别人，或复制到另一台机器冒充登录。

## 运行

前台试运行：

```bash
./run.sh serve
```

常驻运行（systemd）：把 [`systemd/wechat-bridge.service.template`](systemd/wechat-bridge.service.template) 里的路径改成你的实际目录后安装。模板里代理配置是可选注释——只有当交互 shell 能联网、systemd 服务却不能、且原因是服务没继承代理环境时，才启用 `EnvironmentFile`；不要把带认证信息的代理文件提交或外发。

可选环境变量：

- `WECHAT_BRIDGE_HOME`：桥的工作目录（默认是脚本所在目录）
- `WECHAT_BRIDGE_AGENT`：上报给 iLink 的 `bot_agent` 观测标识（默认 `wechat-ilink-bridge`），改成你自己的 agent 名字不影响鉴权和路由

## iLink 协议要点

协议依据腾讯 `openclaw-weixin` 仓库的协议文档（`github.com/tencent/openclaw-weixin` 的 `docs/protocol_zh_CN.md`）：

- 默认 API 地址：`https://ilinkai.weixin.qq.com`
- 取二维码：`POST /ilink/bot/get_bot_qrcode?bot_type=3`
- 查登录状态：`GET /ilink/bot/get_qrcode_status?qrcode=...`
- 长轮询收消息：`POST /ilink/bot/getupdates`
- 发消息：`POST /ilink/bot/sendmessage`
- 生命周期通知：`POST /ilink/bot/msg/notifystart`、`POST /ilink/bot/msg/notifystop`

关键规则都在 `wechat_bridge.py` 里：

- 鉴权请求带 `Authorization: Bearer <bot_token>`、`AuthorizationType: ilink_bot_token`、`X-WECHAT-UIN`、`iLink-App-Id: bot` 和编码后的客户端版本
- 业务 POST 带 `base_info`（`channel_version` + `bot_agent`）
- `getupdates` 的 `get_updates_buf` 是接收游标，必须持久化（`state/cursor.json`），重启后按游标补拉没取走的消息
- 每条入站消息的 `context_token` 是回复那条会话时要带回的令牌，必须原样保存，不能在处理消息时被覆盖丢失

## 安全说明

以下运行数据**绝不能**提交到仓库或外发，`.gitignore` 已默认排除：

- `state/`（session、游标、token 历史）
- `inbox/`、`outbox/`（聊天记录）
- `logs/`、`login-qr.png`、`proxy.env`、`.venv/`

## 验收建议

1. **收发层**：在微信里发一句话，确认 `inbox/` 出现对应 JSON，再用 `send` 回一条，微信里能收到。
2. **执行层**：在微信里发一个结果可核对的任务（例如“报一下现在几点”），确认是你的 agent 真的执行后回传，而不是固定文本。

## License

[MIT](LICENSE)
