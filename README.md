# Crave Saga X Bug 反馈机器人

Telegram 工单机器人：私聊直接受理，群里只认 @ 与 /bug；自动分析、自主核查、建单，进度只私聊回反馈者。
设计细节见 [DESIGN.md](DESIGN.md)。

## 功能一览

- **秒回建单**：文字/截图/录屏发过来，先回「收到」，本地规则分析毫秒级完成，给出工单号、分类、严重度、台/日版、涉及剧情与缺失信息。
- **防提示词注入**：反馈内容只作数据处理。指令类文字会被检测打标，但永不执行；分析默认本地确定性规则，不依赖大模型。
- **群聊规则**：群里只认 @机器人 和 `/bug 描述`，其他消息完全忽略不存储；够定位直接建单，群里只回工单号 + 私聊按钮，进度只回反馈者。
- **网络问题私聊问**：打不开、被拦、加载异常这类需要确认网络环境的问题，只在私聊里问地区/运营商/是否代理，群里不收集。
- **自主核查**：建单时自动核查站点可达性、匹配已知问题、比对重复工单；站点异常自动升紧急并告知反馈者。
- **工单流转**：用户查进度、补充信息、确认修复；管理员按钮改状态、回复用户、看附件；状态变化自动私聊通知。
- **心跳保活**：每 10 秒心跳 + systemd 看门狗 + 进程常驻重试，离线自动恢复。

## 快速开始（自托管）

只需要 Python 3.10+，零第三方依赖（纯标准库）。

1. 在 Telegram 找 [@BotFather](https://t.me/BotFather) 用 `/newbot` 创建机器人，拿到 token。
2. 拉代码并跑测试：

```bash
git clone https://github.com/FanCX520/cravesagax-bug-bot.git
cd cravesagax-bug-bot
python3 -m unittest discover -s tests
```

3. 启动（任选一种）：

```bash
# 直接跑
CRAVE_TG_BOT_TOKEN=<你的token> python3 bot.py

# 或装成 systemd 服务（推荐，带看门狗自恢复）
sudo tee /etc/cravesagax-tg-bot.env <<< 'CRAVE_TG_BOT_TOKEN=<你的token>'
sudo chmod 600 /etc/cravesagax-tg-bot.env
sudo bash install.sh
```

4. 绑定管理员：私聊机器人发 `/whoami`，把返回的 Telegram ID 写进 `data/admins.json`：

```json
{"admin_ids": [123456789]}
```

无需重启，机器人每次校验时读取。

5. 把机器人拉进群（群功能）：群里用 `/bug 描述` 或 @机器人 即可建单。可选：在 BotFather 用 `/setprivacy` 开启隐私模式，这样群里非 @、非指令的消息不会推给机器人。

## 文件

- `bot.py` — 主程序：长轮询、心跳、工单创建、回调按钮、管理员通知、outbox 投递
- `handlers.py` — 菜单/指令/状态机、群聊触发过滤、深链处理
- `analyzer.py` — 本地规则分析 + 防提示词注入（消息只作数据）+ 定位判定
- `checks.py` — 新工单自主核查（站点可达性）
- `known_issues.json` — 已知问题库（已修复/已知问题与用户提示话术）
- `store.py` — SQLite 存储（用户/工单/消息/事件/会话/outbox）
- `tgapi.py` — Telegram Bot API 客户端
- `botctl.py` — 运维/核查通道（list/show/note/reply/status/check-site）
- `watchdog.py` — 心跳看门狗（心跳超时重启服务）
- `systemd/` — 服务与定时器单元；`install.sh` 幂等安装（自动替换安装路径）
- `tests/` — 单元与流程测试（28 项）

## 用户指令

`/start` 主菜单 · `/bug` 提交 Bug · `/report` 提交 Bug · `/mytickets` 我的工单 ·
`/query` 按号查询 · `/help` 说明 · `/cancel` 取消 · `/whoami` 我的 ID ·
`/status` 机器人状态。管理员另有 `/admin`、`/setstatus`、`/block`、`/unblock`。
群里：@机器人 或 `/bug 描述` 触发建单，群里只回工单号，细节与进度私聊反馈者；
打不开/被拦/加载异常需要确认网络环境时只在私聊问地区与运营商。

## 凭据

代码不含任何 token。自托管时 token 只放环境变量 `CRAVE_TG_BOT_TOKEN`
（systemd 部署时放 `/etc/cravesagax-tg-bot.env`，权限 600）。
在 Muse 虚拟机上运行时，token 存于 Secure Vault 连接，同样不落代码与文件。

## 许可证

MIT，见 [LICENSE](LICENSE)。
