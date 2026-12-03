# 2026-12-02

- **会话级配置优先于 agent**：建 runner 时 `session_runtime._with_agent_keys` 原本是 agent 的 config 覆盖会话 config 里的同名键，与"越具体越优先"相反，也和工具审批的行为不一致。现在改为会话设了某个键就用会话的，没设才回落到 agent。涉及 `max_steps`、各压缩阈值、`turn_compression_instruction` 等 20 个运行时键；工具审批、`tool_permissions`、插件设置本来就走会话级，不受影响。本机 2113 个会话配置里没有会话设过这些键，现有会话行为不变。
- **会话 config 校验**：新增 `backend/app/core/session_config_validation.py`，`PUT /sessions/{id}/config` 保存前校验全部运行时键（整数范围、非空字符串、枚举、`model_params` 的保留键等），一次 400 列出所有问题，不用反复试。不认识的键照旧放行，插件自己的数据还在同一个文件里。
- **运行中的会话即时用上新配置**：`CAgentAdapter.reload_config` 此前只更新工具审批，注释里写着"阈值改了要等下次会话"。现在会重新生成 agent 类并重读图片设置，`max_steps`、压缩阈值、指令文本等在下一轮就生效。模型与摘要模型仍只在 `start()` 时定，改模型走 `/sessions/{id}/model` 重建 runner。
- **会话页新增 Config 页签**：结构化表单编辑上述运行时键（按 Turn compression / History compression / Limits / Images / Model 分组）；每个字段下方显示 agent 上的同名值，留空即跟随 agent，可一键"复制来改"；`tool_permissions` 和插件仍各自在 Permissions / Plugins 页签里改，保存时原样带回。原 Tools 页签改名为 Permissions，因为它编辑的是工具权限而非工具集合；Sessions 页签删除，它列的是本标签页连着的会话，与右上角 Active sessions 菜单重复，`SessionListPanel.tsx` 一并删除。测试：`backend/scripts/test_session_config_runtime.py`（优先级、校验、HTTP 400 的逐条错误、reload 后新阈值真的进了 agent 类）。
- **会话页标题旁显示连接状态**：Live Console 标题左边加了一个圆点，绿色表示本页与后端事件流（WebSocket）的连接还在，灰色表示已断开，提示需要刷新页面重连。判定沿用会话列表 Active 列的规则（`socket` 为 OPEN 或 CONNECTING）。此前连接断开后 store 里仍留着已关闭的 socket，页面不会重新渲染；现在 `onclose` 时先把 socket 置空（仅当它仍是当前这条，避免误清改工作目录、改模型等操作重连后的新 socket），再向后端刷新会话状态，后端不可达时圆点也会变灰。局限：只有浏览器察觉到连接关闭才会变灰；休眠唤醒或中间设备静默丢弃连接时，在没有心跳的情况下可能很久才察觉。
- **会话页标题与 id 之间的空白**：`index.css` 给所有 `h1` 设了 `margin: 32px 0`，标题下方因此多出 32px，id 看起来离名字很远。标题加上 `m-0` 修正。

# 2026-11-30

- **关闭会话只标记会话本身**：`DELETE /sessions/{id}` 此前除了给会话打 `deleted_at`，还会把它所有未删除的消息打上同一个 `deleted_at`。这一步不需要：所有读消息的入口都先经过会话，会话标记已足以把它藏起来。而消息的 `deleted_at` 本身另有含义（被压缩进摘要、用户手动删除、编辑后被替换），连带标记把"会话已关闭"混了进去，分支借用（`core/borrowed.py::as_of`）和分支结果展开（`core/branch_join.py::joined_turn_rows`）只能靠时间戳把两者区分开。现在只标会话；那两处区分逻辑保留，用来照顾此前按旧方式删除的数据，不需要迁移。`soft_delete_session` 新增可选参数 `at`，可指定写入的删除时间。
- **按时间批量关闭会话**：新增 `POST /api/v1/sessions/close-before`，请求体为 `{"before": "<带时区的时间>", "dry_run": true}`。关闭所有最后活动时间（`last_message_at`，为空时用 `created_at`）严格早于 `before` 的会话，每个都走与 `DELETE` 相同的逻辑（停 runner、未合并的分支先合并、通知插件）。`dry_run` 默认为 `true`，只返回统计、不做任何修改，传 `false` 才真正执行。以下会话会被跳过，并按原因计数：正在运行或等待工具确认的（`busy`）、有人开着连接在看的（`watched`）、开着 dispatch 模式或还有分支结果没合并回来的（`dispatching`）。同一批次共用一个 `deleted_at`，在返回结果和日志里都有记录；需要撤销时可以据此用一条 SQL 恢复：`UPDATE sessions SET deleted_at = NULL WHERE deleted_at = '<该值>'`。插件在删除时做的清理（例如微信插件解除绑定）不会随之恢复。不带时区或晚于当前时间的 `before` 返回 400。测试：`backend/scripts/test_close_sessions.py`。
- **批量关闭可限定为某个会话的 fork 分支**：`close-before` 新增可选参数 `join_into_session_id`，只关闭结果合并回这个会话的分支（即 `join_into_session_id` 等于它的会话），会话本身、其他会话的分支、从它 diverge 出去的分支和无关会话都不受影响。其余规则不变：仍按 `before` 筛选（要关掉全部分支时传当前时间），正在运行或有人在看的分支照样跳过。该会话不存在或已删除时返回 404，免得 id 填错时预演只显示 0 个而看不出问题。

# 2026-11-29

- **会话列表不再返回系统提示词**：`GET /api/v1/sessions` 此前给每个会话都带上完整的 `system_prompt_snapshot`（每份数千字），占了返回体的九成以上；约 9300 个会话的部署上列表达 150 MB，其中提示词占 141 MB，而列表的所有使用方（前端、插件表单、微信插件、xhs-augentia 的 `list_subagents`）都不读这个字段。现在列表走新增的 `db.list_session_summaries()`，SQL 层就不再 JOIN `system_prompts`，响应里也不再有这个键；`system_prompt_id` 照常返回，`GET /sessions/{id}` 仍返回完整提示词。内部的 `db.list_sessions()` 保持不变：`ensure_system_prompt_snapshot` 会把空提示词当作"从未启动"并重新生成写回，所以不带提示词的会话对象不能交给建 runner 的代码。本机 462 个会话的实测：6.4 MB → 0.4 MB。测试：`backend/scripts/test_session_list_payload.py`。
- **前端拉取会话列表时不再无谓地触发重渲染**：`hydrateSessions` 此前每次都给每个会话生成新对象，即使什么都没变，所有订阅会话 store 的组件也会重新渲染。现在逐字段比较（不只看 `updated_at`，因为 `pending_joins` 这类计算字段变化时时间戳不变），没变的会话沿用原对象，全部没变时整个 state 原样返回。提醒（等待回复、等待确认的 toast 与未读标记）的判断逻辑不变。检查：`frontend/scripts/check-hydrate.mjs`（用 vite 打包真实的 store 模块、替换 API 客户端后在 Node 里驱动）。

# 2026-11-26

- **模型客户端改为进程内共享**：此前每个会话各自 new 一个 `AsyncOpenAI`，且 `stop()` 只把引用置空、从不关闭，于是每个会话常驻一个 httpx 连接池。会话数涨到约 4900 时进程挂着约 4900 条空闲连接（其中 1400 余条停在 CLOSE_WAIT，httpx 只有复用连接时才会发现对端的 FIN），最终耗尽本机套接字缓冲区，新建连接报 WinError 10055。现改为 `backend/app/adapters/openai_client.py`：按 `(base_url, api_key)` 进程内缓存，每个端点一份连接池，空闲时最多保留 100 条；会话的 `stop()` 只释放引用，应用关闭时统一 `close_shared_clients()`。`web_fetch` 的摘要请求改为复用同一个客户端（该工具此前每次调用都新建、丢弃一个）。并发请求互不影响，因为客户端不持有请求状态，连接由池按请求分发。测试：`backend/scripts/test_shared_openai_client.py`。
- **fork-dispatch 分支合并后释放 runner**：分支的结果 join 回源会话后，其 runner 与 adapter 此前一直留在 registry 里直到进程重启，连带占着工具实例及其持有的 OS 资源（Node REPL 子进程、xhs 工具的常驻线程与独立 HTTP 客户端）。现在 join 成功后由 `reclaim_branch()` 判断：没有订阅者、没有运行中或排队的回合，就在 `registry.remove()` 里停掉 adapter 释放这些资源；数据库记录不动，之后再发消息按 `get_or_rehydrate` 正常重建。测试：`backend/scripts/test_branch_reclaim.py`。

# 2026-11-14

- **插件系统 v2**：插件改为放在 `~/.augentia/plugins/<id>/` 下的 Python 包，在后端进程内加载，可以提供四种能力：Agent 工具（`<插件id>__<工具名>`，出现在 Agent 面板的工具选择里）、会话级配置（会话侧栏新增 Plugins 页签，按 schema 自动生成表单）、Hook（收到消息、调用模型前、生成回复后、工具调用前后、一轮结束）、常驻服务（全局或每个会话一份，崩溃自动重启，运行记录和日志入库）。插件可以向界面推送状态卡片和按钮（action），插件页面 `/plugins` 已重写。设计与接口见 `backend/app/plugins/README.md`。
- **微信桥接迁移到 v2**：`backend/plugins/wechat`（替代 `wechat-bridge`）。在会话的 Plugins 页签打开后点 “Scan to connect” 扫码，微信消息进入会话，Agent 的回复发回给最后发消息的人；Agent 还可以用 `wechat__send` 工具主动发消息。换模型或改提示词不会断开连接。
- **移除插件系统 v1**：删除插件实例（`plugin_instances`）、stdio 子进程运行器、`/plugins/catalog` 和 `/plugins/instances/*` 接口、旧插件页面以及会话列表里的 More 菜单；数据库中的三张 v1 表在启动时删除。`GET /tools` 的返回值从字符串数组改为对象数组。

# 2026-10-28

- **修改已开始 session 的 System Prompt**：新增 `PUT /api/v1/sessions/{session_id}/system-prompt`（body：`{"system_prompt": "..."}`），整体替换该 session 的最终 system prompt（不会再拼接 agent 模板 prompt、additional prompt 或 runtime context）。新值写入 `sessions.system_prompt_snapshot`；若 runner 在线则通过 `adapter.set_system_prompt` 原地替换，下一次模型请求即生效，WS 连接不受影响，历史消息不变。回合进行中或等待工具确认时返回 409，空 prompt 返回 400。返回体中的 `applied` 为 `live_adapter` / `persisted`（无在线 runner）/ `runner_restarted`（adapter 不支持原地替换时重建 runner）。测试：`backend/scripts/test_session_system_prompt.py`。
- **System Prompt 页签可编辑**：Live Console 右侧 System Prompt 页签新增 Edit / Save / Cancel，保存即调用上述 PUT 接口；回合进行中或等待工具确认时 Save 置灰并提示，409 会给出友好提示。

# 2026-10-22

- **Runtime Context 开关**：新增 agent 级配置 `config.append_runtime_context`（默认 `true`，保持既有行为）。设为 `false` 时，开 session 不再往 system prompt 末尾拼接 runtime 信息（操作系统、工作目录、session 开始时间、bash 路径说明）。实现位于 `backend/app/core/session_prompt.py::effective_system_prompt`，所有 prompt 入口（session 启动快照、`GET /sessions/{id}/system-prompt` 重算路径）统一生效。前端 Agent 编辑弹窗新增 "Append runtime context" 复选框（与 vision 开关同级，两种 engine 均可用）。已有会话因启动时已写入 `system_prompt_snapshot`，不受开关变更影响。

# 2026-08-06

- **Active sessions 支持主动断开**：每个 WebSocket session 右侧新增 `×` 按钮，可断开当前前端连接，并清理对应的会话状态。
- **工具调用摘要展示**：Live Console 和工具确认面板在未展开参数时也会显示关键参数；各工具的摘要字段可在 `frontend/src/config/toolDisplay.ts` 中配置。
- **System Prompt 优化**：启动会话时将包含 runtime context 的最终 System Prompt 快照保存到数据库 `sessions.system_prompt_snapshot`，便于会话恢复和排查；右侧 System Prompt 面板同步简化展示。
- **Windows Bash 兼容性修复**：优先解析 `AGENT_BASH_PATH` 或 `PATH` 中的 Bash，修复 Git Bash 下的工作目录接力和路径格式转换，并改善 Windows 非 UTF-8 命令输出的解码。
- **Wechat 插件优化**：修复 Wechat 插件按 session 反向转发 Agent 回复时的遗留问题，并将 Wechat 入站消息前缀简化为 `[send from wechat]`。

# 2026-08-05

- **Bash 使用 Git Bash 并修正 Windows CWD 接力**：`bash` 工具按 `AGENT_BASH_PATH`、系统 `PATH` 中的 `bash`、原默认 shell 顺序选择执行器。使用 Git Bash 时，CWD relay 的临时文件路径会在 Windows 原生格式与 `E:/...` drive-slash 格式之间转换，`pwd -P` 的结果也会规范化为 Windows drive-slash 路径，避免把 `/e/...` 形式直接传给 Python 的 `cwd`。
- **Claude Code BashTool 借鉴项记录**：已在 `TODO.md` 的 bash 工具章节记录可后续考虑的 shell 可执行性验证、跨工具共享 CWD、环境快照、实时输出、后台任务管理、自动后台化、命令级安全解析和 sandbox 等方向。

# 2026-08-04

- **工具权限系统第一版落地**：新增 `tool_permissions` 规则机制，支持 `read` / `write` / `edit` 基于路径的 `allow` / `deny` / `ask` 决策，并支持 `tool` / `tools` 两种工具选择写法。路径会按 session working directory 规范化，避免 `../` 绕过目录规则。
- **权限配置改为 session 级文件**：Tool Permissions 不再写入 agent template，而是保存到 `$AUGENTIA_HOME/sessions/{session_id}/config.json`，默认位置为 `~/.augentia/sessions/{session_id}/config.json`。创建或恢复 session runner 时会确保配置文件存在；前端保存后会立即 reload 当前 live adapter，使权限变更对当前会话即时生效。
- **Live Console 右侧栏重组**：右侧栏改为页签结构，`Overview` 中上下展示 Tasks 和 Sub-agents，另有 `Tool Permissions` 页签用于编辑当前 session 的权限配置。
- **Tool Permissions 规则测试器**：新增 `POST /api/v1/sessions/{session_id}/tool-permissions/test`，前端可以在 Tool Permissions 页签里选择 `read` / `write` / `edit` 并输入路径，查看当前规则的决策结果、命中规则和规范化后的绝对路径。
- **Bash 权限支持**：`tool_permissions` 现在支持 `bash` 简单命令规则，例如 `commands: ["rg *", "git status", "git diff *"]`，复合 shell 命令默认 ask。同时新增显式危险开关 `shell: "any"`，可对任意 bash 命令直接 allow，包括管道、重定向和复合命令。
- **System Prompt 页签**：Live Console 右侧新增 `System Prompt` 页签。后端提供 `GET /api/v1/sessions/{session_id}/system-prompt`，优先从 live adapter 内存里的 system message 读取当前会话真实 system prompt；没有 live adapter 时 fallback 到 agent prompt 与 session additional prompt 的重新拼接结果。

# 2026-08-03

- **插件系统完善**：新增 runtime plugin 的逐会话管理入口。插件可以在 manifest 中声明 `has_session_dialog`，当对应插件实例处于 running 状态时，会出现在每个会话行的 More 下拉列表中。点击后打开统一的 Plugin Session Console。逐会话插件窗口现在采用统一布局：顶部展示插件返回的当前会话状态，中间展示当前 session 对应的插件日志，底部展示插件返回的 `message` 指引文本和 Connect/Disconnect 操作按钮。同时新增 UI -> backend -> plugin process 的 command 通道。前端通过 `POST /api/v1/plugins/instances/{instance_id}/commands` 发送，后端通过 stdin 将 command 转发给插件进程，并等待插件 stdout 返回同 id 的 response。
- **微信插件可用**：`wechat-bridge` 现在按 session 维护独立的 bot/state 映射。每个会话默认是 Not Connected，点击 Connect 后在后台启动登录流程；如果已有 credentials 会直接进入 Connected，如果需要扫码则返回可点击的二维码登录地址。连接成功后，微信消息会转发到对应 Augentia session，Agent 回复也会按 session 路由回最近的微信联系人。
- **对话历史浏览体验优化**：现在可以利用键盘上下键翻阅对话历史，避免那种突然出现一长段消息还得手动拖到消息开头的尴尬体验。
- **浏览器外系统通知**：在获取权限后，允许 Augentia 将回复完成和工具确认的通知以系统消息的形式推送。