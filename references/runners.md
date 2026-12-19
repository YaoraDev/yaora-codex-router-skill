# Runner 适配参考

仅在首次配置、显式只读、排查特定 CLI 失败或维护适配器时查阅相关小节；日常使用无需通读全文。主流程见 [SKILL.md](../SKILL.md)。

## 目录导航

- [共同约束](#共同约束)
- [Codex](#codex)
- [Claude Code](#claude-code)
- [WorkBuddy](#workbuddy)
- [Antigravity](#antigravity)
- [OpenCode](#opencode)
- [DeepSeek Harness](#deepseek-harness)
- [Grok Build](#grok-build)
- [Kimi Code](#kimi-code)
- [Cursor](#cursor)
- [池内调用与记录](#池内调用与记录)
- [失败处理](#失败处理)

## 共同约束

正式 Runner 名为 `codex`、`claude`、`workbuddy`、`antigravity`、`opencode`、`dsh`、`grok`、`kimi`、`cursor`。常用别名包括 `cc`/`claude-code`、`wb`/`codebuddy`/`cbc`、`agy`/`anti`、`deepseek`/`deepseek-harness`、`grok-build`、`kimi-code`、`cursor-agent`/`cursor-cli`。所有名称均不区分大小写，保存配置时统一转为正式 Runner 名。

可执行文件解析优先级：
1. 环境变量 `YAORA_CODEX_ROUTER_<RUNNER>_BIN`（例如 `YAORA_CODEX_ROUTER_CODEX_BIN`）
2. `config.json` 中通过 `config --set-bin` 保存的路径
3. 系统 `PATH`
4. 各平台常见默认安装目录

子进程调用一律使用 `argv` 数组，避免 shell 注入。在 Windows 上若命中 `.cmd`/`.bat` 包装脚本仍可能经由命令解释器，优先指向可信原生可执行文件。未显式传 `--model` 时，由目标 CLI 自身默认配置决定实际模型。

省略 `--mode` 时默认为 `write`，使用各 CLI 的无人值守最高权限，避免自动化任务卡在交互式确认上；仅当用户明确要求只读、plan 或使用只读角色（`review`/`critique`/`diagnose`）时才传入 `read`。所有权限标志仅作用于当次子进程，不改写目标 CLI 的全局配置。

> **安全提示**：最高权限不等于沙箱隔离，也不保证操作必成；静态 deny 规则、hooks、企业管理锁、登录过期、额度耗尽或网络中断仍会导致失败。调用方须限定任务边界并独立复核改动与测试。

## Codex

- **发现**：macOS 优先检测 ChatGPT App 内置 `Contents/Resources/codex-cli/bin/codex`（`/Applications` 与 `~/Applications`），否则回退到 `PATH` 中的 `codex`（可用 `YAORA_CODEX_ROUTER_CODEX_BIN` 或 `config --set-bin codex=...` 覆盖）。
- **新建**：`codex exec --cd <workspace> --json --skip-git-repo-check ... -`，prompt 通过 `stdin` 传入。
- **read**：新会话使用 `--sandbox read-only`；续接使用 `-c sandbox_mode="read-only"`。
- **write**：`--dangerously-bypass-approvals-and-sandbox`。
- **续接**：`codex exec resume --json --skip-git-repo-check ... <thread_id> -`。
- **Profile**：支持 `--profile <name>`，适合在同一本机把官方主力账号与第三方兼容体验通道拆分为多个槽位。
- **解析**：JSONL 流中的 `thread.started`、`item.completed`（`agent_message`）、`turn.failed` 与 `error`。
- **认证**：直接复用 Codex CLI 默认配置与登录态，不复制外部目录配置。

官方参考：[Codex CLI](https://github.com/openai/codex)。

## Claude Code

- **发现**：`claude`。
- **新建**：`claude -p <prompt> --output-format json`；续接追加 `--resume <session_id>`。
- **read**：`--permission-mode plan --permission-prompts none`。
- **write**：`--dangerously-skip-permissions`。
- **解析**：最终 JSON 中的 `session_id`、`result`、`is_error`。
- **认证**：先用官方交互式 CLI 完成登录；切勿在参数中传明文密钥。

官方参考：[Claude Code CLI usage](https://docs.anthropic.com/en/docs/claude-code/cli-usage)。

## WorkBuddy

- **发现**：`PATH` 中的 `codebuddy` 或 `cbc`；macOS 额外检查 `WorkBuddy.app/Contents/Resources/app.asar.unpacked/cli/bin/codebuddy`。
- **新建**：`codebuddy -p <prompt> --output-format json`；续接追加 `--resume <session_id>`。
- **read**：`--permission-mode plan -y`。
- **write**：`--permission-mode bypassPermissions -y`，并设置进程级 `CODEBUDDY_IS_SANDBOX=1` 放行高危操作确认（此为无人值守权限开关，不代表进程处于独立沙箱）。
- **进程环境**：所有模式均注入 `CODEBUDDY_CODE_DISABLE_BACKGROUND_TASKS=1`，避免单次模式触发不支持的后台任务。
- **解析**：兼容 Claude 风格最终 JSON 字段。
- **认证**：复用 WorkBuddy/CodeBuddy 已有登录态。

官方参考：[WorkBuddy Headless Mode](https://www.workbuddy.ai/docs/cli/headless)。

## Antigravity

- **发现**：`agy`，正式名为 `antigravity`，别名 `agy`/`anti`。
- **新建**：`agy -p <prompt> --output-format json`；续接追加 `--conversation <conversation_id>`。
- **read**：`--mode plan`。
- **write**：`--dangerously-skip-permissions`。
- **解析**：`conversation_id`、`response`、`status`；仅 `status == "SUCCESS"` 视为协议成功。
- **认证**：复用官方交互式 `agy` 缓存凭据；未认证时应直接失败报错，不阻塞等待输入。

官方参考：[Antigravity Headless Mode](https://antigravity.google/docs/cli/headless/)。

## OpenCode

- **发现**：`opencode`，可用 `YAORA_CODEX_ROUTER_OPENCODE_BIN` 指定受信任路径。Windows 仅使用原生 EXE，可从常见 npm 布局定位，跳过当前目录的自动发现。配置失效时请指定正确的本地绝对路径。用 `pool check <槽位>` 做本地诊断。
- **新建**：`opencode run --format json --dir <workspace> <prompt>`；续接追加 `--session <session_id>`。
- **read**：增加 `--agent plan`，并设置进程级 `OPENCODE_PERMISSION` 拒绝 `edit`、`bash`、`external_directory` 和 `question`。
- **write**：进程级权限放行 `edit`、`bash` 和 `external_directory`，继续拒绝 `question` 以防无头挂起。
- **解析**：提取事件及其 `part` 中的 `sessionID`/`sessionId`/`session_id`，拼接 `text` 事件的 `part.text` 并捕获 `error` 事件。
- **认证**：沿用 `opencode auth login` 或其原生 provider 配置；非常适合挂载多通道免费模型槽位。

官方参考：[OpenCode CLI](https://opencode.ai/docs/cli/) 与 [Permissions](https://opencode.ai/docs/permissions/)。

## DeepSeek Harness

- **发现**：`dsh`，正式名为 `dsh`，别名 `deepseek`/`deepseek-harness`。
- **新建**：`dsh --profile <profile|headless> --json -`，prompt 通过 `stdin` 传入；续接追加 `--session-id <sessionId>`。
- **read**：支持新参数时使用 `--permission-mode read-only`；旧版回退至进程环境 `DSH_PERMISSION_MODE=read-only`。
- **write**：`--permission-mode danger-full-access`（或同名环境变量），支持时追加 `--approval-policy never`。
- **能力探测**：执行 `dsh --profile <profile> --help` 检查 `--json`、`--session-id`、`--permission-mode`、`--approval-policy`；缺少 `--json` 拒绝任务，缺少 `--session-id` 拒绝续接，探测超时（124）绝不误报可用。
- **解析**：提取 `session.sessionId`、`final.text`、`final.reason`（兼容 `status` 的 `turn_end`）及 `error`；已知 reason 非 `completed` 时即使进程退出 0 也判定失败。
- **续接限制**：须保持原 `cwd`，尊重 DSH 对 `cwd`/ownership/preset 的校验，不绕过报错。

官方参考：[DSH Headless](https://github.com/deepseek-ai/deepseek-harness/blob/master/packages/bundle/headless/README.md)。

## Grok Build

- **发现**：`grok`，正式名为 `grok`，别名 `grok-build`。
- **新建**：`grok --cwd <workspace> -p <prompt> --output-format json`；续接追加 `--resume <sessionId>`。
- **read**：`--permission-mode plan`。
- **write**：`--always-approve`。
- **解析**：最终 JSON 的 `sessionId`、`text`、`stopReason` 及错误对象 `type`/`message`。
- **认证**：沿用 Grok 原生登录或 XAI 凭据链路。

官方参考：[Grok Build Headless Mode](https://github.com/xai-org/grok-build/blob/main/crates/codegen/xai-grok-pager/docs/user-guide/14-headless-mode.md)。

## Kimi Code

- **发现**：`kimi`，正式名为 `kimi`，别名 `kimi-code`。
- **新建**：`kimi -p <prompt> --output-format stream-json`；续接追加 `-S <session_id>`。
- **write**：`-p` 自身已含 auto 权限，不再叠加 `--auto`/`--yolo`。
- **read**：**不支持**。非交互模式自带 auto 权限无法保证只读，脚本会直接拒绝 `read` 请求，也禁止配置到读类角色。
- **解析**：`assistant` 文本与 `session.resume_hint.session_id`，兼容流内 `error`。

官方参考：[Kimi Command](https://www.kimi.com/code/docs/en/kimi-code-cli/reference/kimi-command.html)。

## Cursor

- **发现**：`cursor-agent`，正式名为 `cursor`，别名 `cursor-agent`/`cursor-cli`（故意不匹配 `cursor` 编辑器启动器或通用 `agent` 命令，防止误调用 IDE）。
- **新建**：`cursor-agent -p --output-format json --workspace <workspace> --trust ...`，prompt 通过 `stdin` 传入；续接追加 `--resume <session_id>`。
- **read**：`--mode plan`（配合 `--trust`，不加 `--force`）。
- **write**：`--force`（配合 `--trust`）。
- **解析**：最终 JSON 的 `session_id`、`result`、`is_error` 与 `subtype`；已知 `subtype` 非 `success` 时判定失败。
- **认证**：复用 `cursor-agent login` 登录态或环境已有的 `CURSOR_API_KEY` / `CURSOR_AUTH_TOKEN`。

官方参考：[Cursor CLI Headless Mode](https://cursor.com/docs/cli/headless)。

## 池内调用与记录

- 仅 `codex`、`dsh` 支持 `--profile`；执行 `run --pool --profile` 或 `pool next --profile` 时会自动过滤不支持 `--profile` 的槽位，其他适配器收到 `--profile` 直接拒绝。
- 所有适配器统一通过 `--model` 传递模型覆盖（单次 `--model` 优先于槽位配置），未指定时记录为 `null`（代表 CLI 默认模型，不可擅自推断服务端路由）。禁止在 `--extra-arg` 中夹带 `--model`/`--profile`/`-m`/`-p`。
- 每次池运行都在 `result.json` 的 `attempts` 数组中记录 `slot`、`runner`、`model`、`profile`、`status`、`failure_kind` 与独立 `result_path`，便于追溯与核账。
- 敏感环境变量映射必须用 `--env TARGET=@SOURCE`，普通非敏感开关可用 `--plain-env TARGET=@SOURCE`（拒绝含敏感词的变量名）。如存在旧版明文配置，请先按 [README](../README.md#迁移旧环境变量) 迁移。

## 失败处理

- **找不到命令**：确认目标 CLI 已安装且在 `PATH` 中，或运行 `python scripts/router.py config --set-bin <runner>=<绝对路径>`；脚本不会静默替换其他 Runner。
- **未认证或额度不足**：仅自动池只读任务在策略开启且命中明确限流/额度信号时会自动切槽；其他场景一律停止，先检查现有工作区改动与账号状态。
- **权限拒绝**：核对静态 deny、hooks、企业策略及当前 `--mode`；只读任务绝不会自动升级为写入。
- **协议解析失败**：原始 stdout、stderr、退出码与解析报错均保存在运行目录；先检查 CLI 版本及输出格式，绝不把空响应当作成功。
- **超时（退出码 124）**：超时或中断时自动按 Windows Job Object（关闭即终止）或 POSIX 进程组尝试终止受管进程并关闭管道，脱离进程组的子进程可能继续运行；请核对是否已有部分写入，缩小任务范围或检查是否卡在交互登录/网络。
- **续接失败**：核对原 Runner、`session_id` 与工作目录；跨 Runner 必须开启新会话。
