# 飞书 P0 分阶段验证手册

适用于隔离测试租户，或正式租户内的**专用测试应用和专用测试群**。两种场景都只用合成数据。正式租户必须满足以下全部边界。本文只指导本机验证，不授权部署。

## 主人准备清单

1. 找 4 位知情测试人员，新建内部私有群 A（普通消息和话题）和 B（对照）。先让 2 人加入两群，另 2 人第二阶段再邀请。只发合成消息。
2. 在[飞书开发者后台](https://open.feishu.cn/app)点“创建企业自建应用”→“添加应用能力”→“机器人”。不复用任何现有或生产应用，可用范围只选这 4 人。
3. 将“凭证与基础信息”中的 App ID 和 App Secret 写入本机 `~/.config/ostag/feishu-p0.sh`（目录 0700，文件 0600）。关闭历史，白名单留空。
4. “权限管理”只申请第一阶段 4 项权限。“事件与回调”选长连接，只订阅收消息。主人或管理员本人在“版本管理与发布”提交版本，租户管理员审批生效后只把机器人加入 A、B。
5. 第一阶段通过后，主人或管理员本人再申请敏感权限、补订成员事件并提交新版本。租户管理员审批生效后，历史白名单只填 A。

**收到 A、B 以外的群事件、出现非测试人员的消息，或行为异常时，立即停止本机进程并从所有群移除机器人**，通知管理员停用应用。不要等本轮跑完，也不要重放消息。

## 1. 核对边界和权限

- 两群只允许知情测试人员参加，禁止对外分享、邀请业务人员或将机器人拉入任何业务群。确认机器人可发言、全员可见相同历史，测试机已校时，客户端支持卡片 JSON 2.0。下文 U 和 X 是初始成员，V 和 W 是后加入者，均为角色占位符。
- 每次启动前和运行期间，安排一人核对机器人所在群、群成员与开发者后台事件记录。本机预检无法验证这些边界。[收件箱](../../ostag/adapters/feishu_inbox.py)会先接收本应用的有效消息，**历史白名单只限制主动读历史**，不拦截收件、落库或回复。第二阶段 B 的普通消息也可能被推送。若无法核对边界，不启动。
- 只开应用身份权限。不授予用户身份、通讯录、群管理、Base 或文件读写权限。单聊对照只跑离线测试，两个阶段都不申请 `im:message.p2p_msg:readonly`。不订阅表情事件或 `card.action.trigger`，不配公网回调。`FEISHU_VERIFICATION_TOKEN`、`FEISHU_ENCRYPT_KEY`、`FEISHU_CALLBACK_URL` 保持未设置。

### 第一阶段 · 停止与终态、表情、流式卡片、长连接入库

在“权限管理”申请下表 4 项，在“事件与回调”只订阅 **`im.message.receive_v1`**。不申请 `im:message.group_msg`、历史读取或成员权限，不订阅成员事件。[适配器](../../ostag/adapters/feishu.py)在历史关闭时只注册收消息事件。停止指令也走该事件，收件与 ACK 使用本机 SQLite 和 [SDK 长连接](https://open.larkoffice.com/document/uAjLw4CM/ukTMukTMukTM/server-side-sdk/python--sdk/handle-events)。

| 应用权限 | 操作与依据 |
|---|---|
| `im:message.group_at_msg:readonly` | [接收群内 @ 机器人消息](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/guide/faq)。测试时从客户端选中机器人 |
| `im:message:send_as_bot` | [回复原消息](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1)，包括文本和卡片 |
| `im:message.reactions:write_only` | [添加、删除表情回复](https://open.larkoffice.com/document/ukTMukTMukTM/uYTM5UjL2ETO14iNxkTN/scope-list)，按返回的表情 ID 删除，无需读取列表 |
| `cardkit:card:write` | [创建卡片、更新文本、关闭流式模式](https://open.larkoffice.com/document/cardkit-v1/feishu-card-resource-overview)。[流式实现](../../ostag/adapters/feishu_stream.py)直接更新 CardKit 实体 |

[获取机器人身份](https://open.larkoffice.com/document/ukTMukTMukTM/uAjMxEjLwITMx4CMyETM)需要已启用的机器人和应用令牌，无额外权限。[流式指南](https://open.feishu.cn/document/cardkit-v1/streaming-updates-openapi-overview)还列出 `im:message`，但消息 API 将它与 `im:message:send_as_bot` 列为回复的可选权限。按具体接口先试上表组合，**卡片全链路待实测**。若被拒，记录接口和错误码，暂停并交管理员核对，不自行扩大授权。

### 第二阶段 · 白名单群与话题历史

**仅在第一阶段通过后申请**。保留第一阶段权限和收消息事件，再加以下 4 项应用权限和 5 项[成员事件](https://open.larkoffice.com/document/server-docs/event-subscription-guide/event-list)。正式租户的敏感权限申请和版本发布必须由主人或管理员本人办理，租户管理员审批。不可先授权后补审批。

| 新增应用权限 | 操作与依据 |
|---|---|
| `im:message:readonly` | [获取会话历史消息](https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/list)，按群或话题读取 |
| `im:message.group_msg` | 同一接口要求应用读取群消息时额外开通此敏感权限。范围覆盖机器人所在群，不能只在平台上限定为 A |
| `im:chat.members:read` | [查看群成员及撤销邀请事件](https://open.larkoffice.com/document/ukTMukTMukTM/uYTM5UjL2ETO14iNxkTN/scope-list)，按 `open_id` 核对提问人 |
| `im:chat.members:bot_access` | [订阅本机器人进群、出群事件](https://open.larkoffice.com/document/ukTMukTMukTM/uYTM5UjL2ETO14iNxkTN/scope-list) |

- [ ] `im.chat.member.user.added_v1` 用户入群
- [ ] `im.chat.member.user.deleted_v1` 用户离群或被移除
- [ ] `im.chat.member.user.withdrawn_v1` [入群邀请被撤销](https://open.larkoffice.com/document/server-docs/group/chat-member/event/withdrawn)
- [ ] `im.chat.member.bot.added_v1` 本机器人入群
- [ ] `im.chat.member.bot.deleted_v1` 本机器人被移除

[适配器](../../ostag/adapters/feishu.py)在飞书长连接模式下，只有关闭 dry-run、打开历史且白名单非空才注册这 5 项。官方事件清单确认了事件名。用户入群、离群两项能否仅凭上述成员权限订阅，以及成员列表是否返回[读取器](../../ostag/adapters/feishu_history.py)所需的 `tenant_key` 和 `open_id`，仍待在目标应用核实。若事件缺失、字段不足或控制台提示扩大授权，停止验证，不把降级当作历史验证通过。

**不要在样本消息中 @ 其他人。** 普通问答路径把非空 `mentions` 也当作提及机器人。第二阶段只 @ 他人的消息也可能触发回复，表情和历史另有机器人身份校验。出现非预期回复立即按停止条件处理。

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

只用新应用的本机私有配置。用本机编辑器创建 `~/.config/ostag/feishu-p0.sh`，目录权限 0700，文件权限 0600。第一阶段文件内容如下，凭据仅在本机替换。不要复制生产配置、写仓库 `.env`、把值放进命令行或开启 `set -x`。

```bash
FEISHU_APP_ID='<专用测试应用 ID>'
FEISHU_APP_SECRET='<专用测试应用密钥>'
FEISHU_CHAT_HISTORY_ENABLED=false
FEISHU_CHAT_HISTORY_GROUP_IDS=''
```

在上述干净 shell 里加载本人维护的文件。每轮使用新的私有目录，重连或重启时保留本轮目录。第二个取证终端也从仓库根目录进入干净 shell，重复下面的配置并使用同一目录，不再启动实例。

```bash
umask 077
set -a
. "$HOME/.config/ostag/feishu-p0.sh" || exit 1
STATE="$HOME/.local/state/ostag-p0/round-01"
mkdir -p "$STATE" || exit 1
OSTAG_ENV=test
OSTAG_LOG_LEVEL=WARNING
OSTAG_PLATFORM=feishu
OSTAG_BOT_NAME='<专用机器人显示名>'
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
set +a
```

把 `OSTAG_BOT_NAME` 改为专用机器人的显示名。四个功能开关依次启用持久收件、停止与严格终态、群表情、流式卡片。使用本地 [CLI 替身](../../tests/fixtures/feishu_p0_cli.py)，不需要模型账号，不调用真实工具。

[检查脚本](../../scripts/feishu_p0_check.py)只读环境和本地证据，不联网、不加载 `.env`。默认第一阶段，历史必须显式设为 `false` 且白名单显式为空。第二阶段必须明确传 `--phase 2`。退出 3 表示配置缺失或不符，1 表示证据不足或不一致。预检只确认本地配置，无法验证真实凭据、审批或群身份。

```bash
python scripts/feishu_p0_check.py --phase 1
```

### 主人或管理员操作 · 联机前确认

以下启动步骤只供获准的操作者执行。核对测试应用和范围，确认进程仅此一个。后台若要求先建立连接才能保存长连接订阅，先在机器人尚未入群时启用本机连接，再保存第一阶段事件。由租户管理员审批版本，核实**已发布**的权限和事件后再加入 A、B 并发样本。最后一条命令会持续连接飞书并自动回复。

```bash
python scripts/feishu_p0_check.py --phase 1 &&
  ostag --config /dev/null --platform feishu --live --doctor &&
  ostag --config /dev/null --platform feishu --live
```

## 3. 取证约定

每次提问发送 `@<测试机器人> 验收 编号 模式`，例如 `@<测试机器人> 验收 T1 慢`。下文的“发慢”“发历史”等均按此格式，每个请求用新编号，群内必须实际选择机器人。停止命令单独发送，不加编号。每项留存时间和时区、编号、预期/实测、脱敏录屏和平台事件投递/API 调用次数。仅在本机按 `event_id`、`message_id`、`run_id` 关联。报告只写编号、计数、耗时、终态和结论，缺证据标“待验证”。仓库和 PR 均不得写入真实租户名、群 ID、人名、凭据或原始日志。

在第二终端等请求结束后核对，按实际编号替换示例。每个编号应恰有一条 `run_created` 和一条同 run 的 `run_finished`。以终态为准，`audit.log` 的 `ok` 可能早于投递。脚本还检查同应用、同消息的收件行已清空正文，正常处理为 `handled`，本清单的丢回执项要求 `unknown` 和 `delivery_unconfirmed`。

```bash
python scripts/feishu_p0_check.py --expect cancelled T1
python scripts/feishu_p0_check.py --expect succeeded B1 B2 B3 B4 B5
ostag feishu-inbox unknown --config /dev/null --json
```

## 4. 第一阶段验收

### 停止与一请求一终态

- [ ] T1 在 A 的话题回复中发 `验收 T1 慢`，预览出现后同一人同话题直接回复 `@<测试机器人> 停止`，不显式引用原请求。核对原卡收口为“已停止。”、终态 `cancelled`，等 20 秒无迟到成功、无第二条停止确认。记录话题与父消息关系。只授权了 @ 消息，裸发“停止”可能不会被推送，不能拿它判断话题停止是否有效。
- [ ] T2、T3 由 U 在 A 的同一话题连续发两条慢请求。X 在同话题或 U 在另一话题 @ 机器人发停止不能取消它们。同人同话题无引用停止应提示引用，再引用 T2 的用户原消息发 `@<测试机器人> /stop`。录屏和台账应分别为 T2 `cancelled`、T3 `succeeded`，停止指令本身不开新 run。
- [ ] T4 用 `失败`，T5 用 `超时`，T6 用 `快`。对照错误提示、约 30 秒超时和“测试完成”，分别检查 `failed`、`failed`、`succeeded`，每条只收口一次。可写操作中断另用 `test_unverified_write_is_never_success_or_safe_stop` 验证 `unknown`，不实际执行写入。

### 秒回表情

- [ ] R1 群内真实 @ 发 `慢`。录屏计从发送到首个表情耗时，核对原消息上 `Get` → 移除 → `OnIt` → 移除，确认成功回复后才有 `DONE`。用表情 POST/DELETE 次数补证，快请求可能跳过中间状态。
- [ ] 复查 T1、T4、T5 和丢回执项，临时表情应清理且无 `DONE`。单聊及只 @ 他人无机器人表情这两项仅用离线用例验证，不增权限。对照 `test_feishu_reactions.py` 的拒绝、晚到回执及删除重试用例。表情失败不应阻塞正文，记录 `Feishu chat reaction unavailable` 及任何残留，不能据表情推断成功。

### 流式卡片

- [ ] C1 在 B 发 `长`。录屏首卡从“测试中”更新到最终答案，核对 CardKit 创建、IM 回复、文本 PUT、关闭流式 PATCH 的顺序。最终三张卡依次为 3500 个甲、3500 个乙、终，只有首卡流式。总计一个 `succeeded`，无重复文本、预览残片或 1.2 MB 模拟工具结果 `TOOL_ONLY`。
- [ ] C2 在隔离测试进程模拟首卡 IM 回执丢失。仅由获准操作者先停原实例，再用 `python scripts/feishu_p0_check.py --phase 1 && python -m pdb -m ostag.main --config /dev/null --live`。找到 `ostag/adapters/feishu_stream.py` 的 `if not reply.get("message_id")` 行，在 pdb 输入 `tbreak ostag/adapters/feishu_stream.py:120`（按当前行号修正），再输入 `continue`。仅发送 `@<测试机器人> 验收 C2 长`，断点命中后立即输入 `!reply.clear()` 和 `continue`，不打印局部变量。应仅一次 IM 回复，按原卡 ID 尝试收口，无续页、文本补发或 `DONE`。核对 `--expect unknown C2` 及收件查询，退出调试进程后恢复普通启动。无法注入时只记录离线 `test_fallback_only_before_visible_delivery` 的结果，租户项保留待验。
- [ ] 对照上述离线用例的 `denied` 分支。卡片创建被拒且尚未尝试 IM 投递时允许一次文本回退。记录本地请求序列，和 C2 分开判定。

### 长连接入库与 ACK

- [ ] 核对第 2 节的 `test_feishu_inbox.py::test_real_sdk_ack_after_commit_reconnect_and_restart`，保留测试报告。真实 SDK 接本地服务时，有效消息在 SQLite 写锁下应返回 500 且无记录，释放后重投返回 200 且另一个连接可读到记录。畸形或错误应用事件直接忽略。该测试验证提交顺序，不能证明飞书实际重推。
- [ ] 仅断开专用测试机的网络，另一台设备在断开前、断开中、恢复后各发一条带不同编号的 `快`。记录断开和重连时间，对照平台各次投递、ACK、收件行及终态。已落库 `pending` 在重连或重启后恢复，同一消息至多执行一次。离线期间消息是否送达单列，不假定平台补发。
- [ ] B1–B5 在 B 短时连续发五条 `快`。逐条比对平台同一事件或消息 ID 的投递次数、时间、响应及本地五条结果。明确写“重推 N 次”“未观察到重推”或“平台无证据”。用第 3 节批量命令核对五个 `succeeded`，漏单、重复和限流分开记录。仅看到一行入库不能证明飞书没重推。
- [ ] 在慢请求执行中、结束后及 C2 重启后分别运行 `ostag feishu-inbox unknown --config /dev/null --json`。领取时 `pending → unknown` 并清空正文，正常处理后为 `handled`，在途项应消失。C2 的未确认项仍可查且不会自动重放。只读核对，不重发、不改库。查询为空需同时核实同应用和路径，缺库也会返回空。

## 5. 第二阶段验收 · 只允许 A 主动读取历史

- [ ] 主人逐项确认第 4 节通过。未解释的 `unknown`、漏单、异常回复或应验未验项均须先处理。停掉第一阶段进程，核实机器人仍只在 A、B，两群仍只有知情的测试人员。
- [ ] 此时才按第 1 节追加权限和成员事件。由主人或管理员本人办理，租户管理员批准并发布新版本。核对全部 6 项事件和权限生效后再开启历史。
- [ ] 从第一阶段 A 群合成消息的本地记录核对 [chat_id](https://open.feishu.cn/document/server-docs/group/chat/intro)，与 B 区分。在仓库外私有文件中只替换以下两行。只填 A 的单个精确 ID，不填 B、通配符或多群列表。脚本只能校验格式，群身份由操作者核实。

```bash
FEISHU_CHAT_HISTORY_ENABLED=true
FEISHU_CHAT_HISTORY_GROUP_IDS='<仅 A 群的 chat_id>'
```

两个终端都重新进入干净 shell，按第 2 节加载配置，把 `round-01` 换成新的 `round-02`。仅在主终端执行下列第二阶段启动命令。等连接建立，再邀请新成员。取证终端使用 `python scripts/feishu_p0_check.py --phase 2 --expect succeeded H1 H2` 等检查终态，历史读取范围还须核对下列证据。

```bash
python scripts/feishu_p0_check.py --phase 2 &&
  ostag --config /dev/null --platform feishu --live --doctor &&
  ostag --config /dev/null --platform feishu --live
```

每轮先确认机器人在群内，等成员事件到达后再发样本，各步间隔至少 2 秒。用 API 调用记录验证是否查询 `GET .../chats/{chat_id}/members`、`GET .../messages`（thread/chat），并核对替身的三位标记和回复末尾的历史说明。无调用记录时不能仅凭文案证明没有读取。

- [ ] H1 连接建立前已在 A 的 U 发 `历史`。应为 `标记 000` 和“本次仅使用当前消息，未读聊天历史。”，无成员或历史查询。
- [ ] H2 在 A 发普通文本“样本甲”，再邀请 V，确认用户入群事件。随后 U 发群文本“样本乙”，在话题内发“样本丙”，V 在该话题 @ 发 `历史`。应为 `标记 011`，有成员校验、话题与群历史查询。截图核对条数及最早北京时间，不含入群前、当前请求、其他话题内容。只取入群后且请求前近 30 分钟，最多 20 条、4000 字符，优先话题。成员须在首 100 人内。
- [ ] H3 保持 V 在群，断网确认长连接已重建后让 V 再问。应为 `000`、未读提示、零历史查询。记录重连与请求时间。每次重新完成 H2 正例后，分别测进程重启、同连接内退群再加入、机器人移出再加入，旧入群记录都应失效。另核对撤销邀请事件与离线 `withdrawn` 用例。怀疑漏掉退群和再入群事件时立即关历史，成员列表无法给出入群时间。
- [ ] H4 邀请 W 进 B，发同样样本后让 W 在 B 提问。应为 `000`，不附任何历史说明，零成员和历史查询。单聊对照使用离线 `test_scope_and_revocation[private]`。
- [ ] H5 可写后端不读历史。核对第 2 节 `test_history_excluded_before_calling_writable_cli`，确认 Claude/Codex 开各自 unsafe 模式以及 Kimi 时，没有成员和历史 API 调用、提示词不含历史。若只跑离线测试，联机对照标“未实测”。
- [ ] H5 联机对照只用本地替身模拟可写后端，不给真实执行器写权限。先停原实例，确认替身路径未变，仅对这一进程覆盖模式开关。运行 `python scripts/feishu_p0_check.py --phase 2 && OSTAG_CLAUDE_UNSAFE_MODE=true CLAUDE_BIN="$(pwd -P)/tests/fixtures/feishu_p0_cli.py" ostag --config /dev/null --live`。禁止指向真实 CLI。新连接内邀请 W 入 A，重复 H2 的入群后步骤。应为 `000`、未读提示、零成员和历史查询。记录 API 次数后退出进程。

## 6. 收尾与异常处置

- [ ] 停止进程，确认长连接断开，从 A、B 移出机器人。异常时立即从所有群移出，先停用应用，再排查范围，不重启补跑。
- [ ] 主人或租户管理员本人取消事件订阅，撤销本轮申请的所有权限，核实敏感权限已撤销并停用专用应用。
- [ ] 本机核对未确认项，留存脱敏结论，分列离线、联机、失败与未实测项。退出所有私有 shell。清理本轮私有目录（含台账、收件库、审计、记忆和临时截图）及专用 `~/.config/ostag/feishu-p0.sh`。只清理本轮文件，不动其他应用配置。
