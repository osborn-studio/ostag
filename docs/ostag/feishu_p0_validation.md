# 飞书 P0 测试租户验证手册

适用范围为 #36–#40 合并后的单机飞书长连接。只在隔离的测试租户使用合成消息，先跑本地回归。没有测试应用凭据时停在预检，所有租户项保留未勾选。不要部署、接生产机器人或把测试结果当作上线许可。

## 1. 测试应用与群

在[飞书开发者后台](https://open.feishu.cn/app)创建**企业自建应用**，开启机器人能力，命名为 `OS Tag P0`，可用范围只选测试人员。准备两个允许机器人发言、全员可见相同历史的小型内部群。A 开启普通消息和话题回复，B 做白名单外对照。老成员 U 在启动前已在群内，留新成员 V、W 在连接建立后加入。测试机校时，客户端支持卡片 JSON 2.0。

以应用身份申请下列权限，逐项核对**已发布版本**。敏感权限 `im:message.group_msg` 覆盖机器人所在群，OStag 白名单只约束主动读历史，不能阻止推送和本地收件。机器人仅加入 A、B，不授予用户身份、通讯录、群管理、Base 或文件读写权限。

| 应用权限 | 用途 |
|---|---|
| `im:message.group_at_msg:readonly` | 接收群内 @ 机器人消息。全量群消息权限也覆盖此场景 |
| `im:message.p2p_msg:readonly` | 接收单聊，对照验证 |
| `im:message:send_as_bot` | 以机器人身份[回复文本和卡片](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/reply) |
| `im:message.reactions:write_only` | 在原消息上[添加和删除表情回复](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1) |
| `cardkit:card:write` | [创建卡片、流式更新文本和关闭流式模式](https://open.feishu.cn/document/cardkit-v1/streaming-updates-openapi-overview) |
| `im:message:readonly` | [查询群和话题历史](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/list)。已有 `im:message` 可覆盖读写基础能力 |
| `im:message.group_msg` | 额外申请全群消息敏感权限，需管理员同意 |
| `im:chat.members:read` | [核对当前群成员](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/chat-members/get)及用户成员事件 |
| `im:chat.members:bot_access` | 订阅本机器人进出群事件 |

在“事件与回调”选择[长连接](https://open.feishu.cn/document/ukTMukTMukTM/uYDNxYjL2QTM24iN0EjN/event-subscription-configure-)，订阅以下六项应用身份事件。若控制台要求先连通，先按第 2 节启动唯一消费者再保存。发布测试版本、确认授权生效并核对投递日志后再执行清单。

- [ ] `im.message.receive_v1` 收到消息
- [ ] `im.chat.member.user.added_v1` 用户入群
- [ ] `im.chat.member.user.deleted_v1` 用户离群或被移除
- [ ] `im.chat.member.user.withdrawn_v1` 入群邀请被撤销
- [ ] `im.chat.member.bot.added_v1` 本机器人入群
- [ ] `im.chat.member.bot.deleted_v1` 本机器人被移除

这里通过 IM 回复卡片并调用 CardKit 更新实体，不开交互按钮、`card.action.trigger`、表情事件或公网回调。`FEISHU_VERIFICATION_TOKEN`、`FEISHU_ENCRYPT_KEY`、`FEISHU_CALLBACK_URL` 保持未设置。机器人身份由 `/open-apis/bot/v3/info` 获取，测试时从客户端实际选中机器人，不手打同名文字。

## 2. 本机准备与预检

从干净的仓库根目录运行。先记下 `git rev-parse HEAD`，安装锁定依赖（含 `lark-oapi`），在无凭据环境跑回归。下面以 Bash 和 Python 3.11 为例。

```bash
uv sync --locked --extra dev --extra feishu --extra openai
env -i HOME="$HOME" PATH="$PWD/.venv/bin:/usr/bin:/bin" PYTHON_DOTENV_DISABLED=1 /bin/bash --noprofile --norc
```

在这个新 shell 中运行以下命令。下文所有 pytest 用例都在这一步完成，使用本地回环服务、假 CLI 和合成数据，核对无跳过项。不要在载入租户配置后运行 pytest。预检在未配置时应打印缺项（包括 `FEISHU_APP_ID`、`FEISHU_APP_SECRET`）并以 3 退出。

```bash
python -m pytest -q -rs tests/test_chat_terminal.py tests/test_feishu_{reactions,stream,inbox,history,p0_check}.py
python scripts/feishu_p0_check.py
```

取得授权后，在仓库外用本机编辑器创建 `~/.config/ostag/feishu-p0.sh`（目录 0700，文件 0600）。仅在该文件填写以下变量，或由本机密钥管理器注入同名环境变量。向测试群管理员核实 A 的 [chat_id](https://open.feishu.cn/document/server-docs/group/chat/intro)，可从建群结果或该应用的群事件中取得。不要复制生产配置、写仓库 `.env`、把值放进命令行或开启 `set -x`。

```bash
FEISHU_APP_ID='<测试应用 ID>'
FEISHU_APP_SECRET='<测试应用密钥>'
FEISHU_CHAT_HISTORY_GROUP_IDS='<仅 A 群的 oc_ ID>'
```

在同一个干净 shell 加载可信私有文件（已注入环境变量时跳过 `. "$HOME/..."` 这一行）。每轮使用新的私有目录，重连或重启时保留目录。第二个取证终端也从仓库根目录进入上述干净 shell，重复下面的配置，保持同一轮目录。

```bash
umask 077
set -a
. "$HOME/.config/ostag/feishu-p0.sh"
STATE="$HOME/.local/state/ostag-p0/round-01"
mkdir -p "$STATE"
OSTAG_ENV=test
OSTAG_LOG_LEVEL=WARNING
OSTAG_PLATFORM=feishu
OSTAG_BOT_NAME='OS Tag P0'
OSTAG_DRY_RUN=false
OSTAG_AUDIT_LOG="$STATE/audit.log"
OSTAG_RUN_LEDGER_PATH="$STATE/run_ledger.jsonl"
OSTAG_MEMORY_ROOT="$STATE/memory"
OSTAG_BACKEND=claude_cli
CLAUDE_BIN="$(pwd -P)/tests/fixtures/feishu_p0_cli.py"
OSTAG_AGENT_TIMEOUT_SECONDS=30
OSTAG_EXECUTOR_MAX_OUTPUT_BYTES=1048576
OSTAG_CLAUDE_UNSAFE_MODE=false
OSTAG_CODEX_UNSAFE_MODE=false
OSTAG_ALLOW_SHELL=false
OSTAG_APPLY_ENABLED=false
OSTAG_AUTO_BASE_ENABLED=false
OSTAG_MONITOR_ENABLED=false
OSTAG_COPILOT_RELAY_ENABLED=false
OSTAG_AMBIENT_ENABLED=false
OSTAG_DAILY_TASK_BOARDS_ENABLED=false
OSTAG_GITHUB_VERCEL_RELEASE_ENABLED=false
MFS_ENABLED=false
FEISHU_API_BASE_URL=https://open.feishu.cn
FEISHU_USE_WEBSOCKET=true
FEISHU_WS_INBOX_ENABLED=true
FEISHU_CHAT_STOP_ENABLED=true
FEISHU_CHAT_REACTIONS_ENABLED=true
FEISHU_CHAT_STREAM_ENABLED=true
FEISHU_CHAT_HISTORY_ENABLED=true
set +a
```

五个 P0 开关依次启用持久收件、停止与严格终态、群表情、流式卡片、历史。历史还需非空精确白名单，产品支持英文逗号分隔，本轮只放 A。不要引入其他开关。测试程序用本地 [CLI 替身](../../tests/fixtures/feishu_p0_cli.py)生成确定性输出，不需要模型账号，不调用真实工具。

**以下最后一条命令会连接测试租户并自动回复**。启动前人工核准应用、租户和群范围，全程只开一个实例。[检查脚本](../../scripts/feishu_p0_check.py)只读环境和指定的本地证据，不联网、不加载 `.env`。退出 3 表示配置缺失或不符合本轮要求，1 表示证据不足或不一致。预检与 doctor 通过只能确认本地条件。

```bash
python scripts/feishu_p0_check.py &&
  ostag --config /dev/null --platform feishu --live --doctor &&
  ostag --config /dev/null --platform feishu --live
```

## 3. 取证约定

每次发送 `@OS Tag P0 验收 编号 模式`，例如 `@OS Tag P0 验收 T1 慢`。每个请求用新编号，单聊省略 @。停止命令单独发送，不加编号。每项留存时间和时区、编号、预期/实测、脱敏录屏和平台事件投递/API 调用次数。仅在本机按 `event_id`、`message_id`、`run_id` 关联。审核报告只写编号、计数、耗时、终态和结论，缺证据标“待验证”。

在第二终端等请求结束后核对，按实际编号替换示例。每个编号应恰有一条 `run_created` 和一条同 run 的 `run_finished`。以终态为准，`audit.log` 的 `ok` 可能早于投递。脚本还检查同应用、同消息的收件行已清空正文，正常处理为 `handled`，本清单的丢回执项要求 `unknown` 和 `delivery_unconfirmed`。

```bash
python scripts/feishu_p0_check.py --expect cancelled T1
python scripts/feishu_p0_check.py --expect succeeded B1 B2 B3 B4 B5
ostag feishu-inbox unknown --config /dev/null --json
```

## 4. 逐项验收

### 停止与一请求一终态

- [ ] T1 在 A 的话题回复中发 `验收 T1 慢`，预览出现后同一人同话题直接回复 `@OS Tag P0 停止`，不显式引用原请求。核对原卡收口为“已停止。”、终态 `cancelled`，等 20 秒无迟到成功、无第二条停止确认。记录话题与父消息关系。群内裸发“停止”会被未提及过滤，单独记录这个对照。
- [ ] T2、T3 同一人在同群同话题连续发两条慢请求。另一人或另一话题发停止不能取消它们。同人同话题无引用停止应提示引用，再引用 T2 的用户原消息发 `@OS Tag P0 /stop`。录屏和台账应分别为 T2 `cancelled`、T3 `succeeded`，停止指令本身不开新 run。
- [ ] T4 用 `失败`，T5 用 `超时`，T6 用 `快`。对照错误提示、约 30 秒超时和“测试完成”，分别检查 `failed`、`failed`、`succeeded`，每条只收口一次。可写操作中断另用 `test_unverified_write_is_never_success_or_safe_stop` 验证 `unknown`，不实际执行写入。

### 秒回表情

- [ ] R1 群内真实 @ 发 `慢`。录屏计从发送到首个表情耗时，核对原消息上 `Get` → 移除 → `OnIt` → 移除，确认成功回复后才有 `DONE`。用表情 POST/DELETE 次数补证，快请求可能跳过中间状态。
- [ ] 复查 T1、T4、T5 和丢回执项，临时表情应清理且无 `DONE`。单聊及只 @ 其他人的消息无机器人表情。对照 `test_feishu_reactions.py` 的拒绝、晚到回执及删除重试用例。表情失败不应阻塞正文，记录 `Feishu chat reaction unavailable` 及任何残留，不能据表情推断成功。

### 流式卡片

- [ ] C1 在 B 发 `长`。录屏首卡从“测试中”更新到最终答案，核对 CardKit 创建、IM 回复、文本 PUT、关闭流式 PATCH 的顺序。最终三张卡依次为 3500 个甲、3500 个乙、终，只有首卡流式。总计一个 `succeeded`，无重复文本、预览残片或 1.2 MB 模拟工具结果 `TOOL_ONLY`。
- [ ] C2 在隔离测试进程模拟首卡 IM 回执丢失。先停止原实例，在同一环境用 `python -m pdb -m ostag.main --config /dev/null --live`。找到 `ostag/adapters/feishu_stream.py` 的 `if not reply.get("message_id")` 行，在 pdb 输入 `tbreak ostag/adapters/feishu_stream.py:120`（按当前行号修正），再输入 `continue`。仅发送 `验收 C2 长` 并 @，断点命中后立即输入 `!reply.clear()` 和 `continue`，不打印局部变量。应仅一次 IM 回复，按原卡 ID 尝试收口，无续页、文本补发或 `DONE`。核对 `--expect unknown C2` 及收件查询，退出调试进程后恢复普通启动。无法注入时只记录离线 `test_fallback_only_before_visible_delivery` 的结果，租户项保留待验。
- [ ] 对照上述离线用例的 `denied` 分支。卡片创建被拒且尚未尝试 IM 投递时允许一次文本回退。记录本地请求序列，和 C2 分开判定。

### 长连接入库与 ACK

- [ ] 核对第 2 节的 `test_feishu_inbox.py::test_real_sdk_ack_after_commit_reconnect_and_restart`，保留测试报告。真实 SDK 接本地服务时，有效消息在 SQLite 写锁下应返回 500 且无记录，释放后重投返回 200 且另一个连接可读到记录。畸形或错误应用事件直接忽略。该测试验证提交顺序，不能证明飞书实际重推。
- [ ] 在测试机短暂断网，另一台设备在断开前、断开中、恢复后各发一条带不同编号的 `快`。记录断开和重连时间，对照平台各次投递、ACK、收件行及终态。已落库 `pending` 在重连或重启后恢复，同一消息至多执行一次。离线期间消息是否送达单列，不假定平台补发。
- [ ] B1–B5 在 B 短时连续发五条 `快`。逐条比对平台同一事件或消息 ID 的投递次数、时间、响应及本地五条结果。明确写“重推 N 次”“未观察到重推”或“平台无证据”。用第 3 节批量命令核对五个 `succeeded`，漏单、重复和限流分开记录。仅看到一行入库不能证明飞书没重推。
- [ ] 在慢请求执行中、结束后及 C2 重启后分别运行 `ostag feishu-inbox unknown --config /dev/null --json`。领取时 `pending → unknown` 并清空正文，正常处理后为 `handled`，在途项应消失。C2 的未确认项仍可查且不会自动重放。只读核对，不重发、不改库。查询为空需同时核实同应用和路径，缺库也会返回空。

### 白名单群与话题历史

每轮先确认机器人在群内，等成员事件到达后再发样本，各步间隔至少 2 秒。用 API 调用记录验证是否查询 `GET .../chats/{chat_id}/members`、`GET .../messages`（thread/chat），并核对替身的三位标记和回复末尾的历史说明。无调用记录时不能仅凭文案证明没有读取。

- [ ] H1 连接建立前已在 A 的 U 发 `历史`。应为 `标记 000` 和“本次仅使用当前消息，未读聊天历史。”，无成员或历史查询。
- [ ] H2 在 A 发普通文本“样本甲”，再邀请 V，确认用户入群事件。随后 U 发群文本“样本乙”，在话题内发“样本丙”，V 在该话题 @ 发 `历史`。应为 `标记 011`，有成员校验、话题与群历史查询。截图核对条数及最早北京时间，不含入群前、当前请求、其他话题内容。只取入群后且请求前近 30 分钟，最多 20 条、4000 字符，优先话题。成员须在首 100 人内。
- [ ] H3 保持 V 在群，断网确认长连接已重建后让 V 再问。应为 `000`、未读提示、零历史查询。记录重连与请求时间。每次重新完成 H2 正例后，分别测进程重启、同连接内退群再加入、机器人移出再加入，旧入群记录都应失效。另核对撤销邀请事件与离线 `withdrawn` 用例。怀疑漏掉退群和再入群事件时立即关历史，成员列表无法给出入群时间。
- [ ] H4 在 B 加入新成员并发同样样本后 @，另做单聊对照。都应为 `000`，不附任何历史说明，零成员和历史查询。
- [ ] H5 只用替身模拟可写后端。先停原实例，运行 `python scripts/feishu_p0_check.py && OSTAG_CLAUDE_UNSAFE_MODE=true CLAUDE_BIN="$(pwd -P)/tests/fixtures/feishu_p0_cli.py" ostag --config /dev/null --live`，禁止指向真实 CLI。新连接内邀请 W 入 A 并重复 H2 的入群后步骤。应为 `000`、未读提示、零成员和历史查询。记录 API 次数及 `test_history_excluded_before_calling_writable_cli` 离线结果，覆盖 Claude/Codex 各自 unsafe 和始终跳过的 Kimi。随后退出该进程。

## 5. 收尾

停止测试进程并确认长连接断开，退出私有 shell。移除测试机器人，按测试计划撤销敏感权限。复用实例前关闭五个 P0 开关、清空白名单并重启。台账可能包含输入，收件库可能包含待处理正文，原始记录、截图、票据、标识符和密钥都只留本机私有目录，按测试租户保留策略清理。分别报告离线通过数、租户通过项、失败和未验证项，未核实的 `unknown` 单独跟进。
