# Yaora Codex 分工助手（yaora-codex-router v1.1.0）

**Yaora Codex 分工助手（`yaora-codex-router`）** —— 一套轻量、路由脚本仅使用 Python 标准库的跨 CLI Agent 分工调度与免费模型池编排 Skill。无需记忆各家 CLI 繁杂的无头参数，用自然语言即可完成 **Codex/GPT 主力编码 + 独立异构复核 + 免费模型白嫖池省额度分流 + 原会话续接**。

---

## 核心卖点

1. **Codex / GPT 主力分工 + 独立复核防盲区**
   - 内置 4 类工程角色（`implement` 实现、`review` 代码审查、`critique` 方案挑刺、`diagnose` 双模型疑难会诊）。
   - 推荐用 `codex`（Codex / GPT）承担主力编码，把 `review` / `critique` 交给另一家 CLI 或宿主全新只读子 Agent；若实现与审查误配为同一执行器，工具会主动发出独立性警告。
2. **免费模型池编排，给主力额度减负**
   - 内置多通道额度台账（`pool`）：按 **临期体验卡 (`expiring`) → 日刷免费 (`daily`) → 月刷 (`monthly`) → 一次性赠金 (`credit`) → 兜底账号 (`fallback`)** 自动排序，临近 3 天内自动提醒先用不浪费。
   - 只读轻任务（巡检、摘要、代码体检等）可按授权分流至 `--pool`，遇到明确限流或额度不足时可按策略回退。槽位标签不验证真实价格或剩余额度，首选与回退均可能使用 Codex 或付费通道。
   - 配套宿主「代筛免费额度」SOP：直接给出 2–4 个带避坑说明的编号方案，排除已过期和默认自动扣费陷阱。
3. **跨 9 大主流 CLI 统一接口与会话续接**
   - 一套命令无缝驱动 Codex、Claude Code、WorkBuddy、Antigravity、OpenCode、DeepSeek Harness、Grok Build、Kimi Code、Cursor。
   - 从 CLI 响应提取 `session_id`。普通模式若返回 `resume_command`，请按 `resume_shell` 选择终端。纯免费模式不生成续接命令。Windows 的 `powershell` 使用 `&` 调用程序，macOS/Linux 的 `posix-sh` 适用于 POSIX shell。命令保留可执行文件路径，需要原账号和对应环境，不会自动恢复槽位环境变量。命令为空时请勿直接执行。
4. **生产级安全与稳定性边界**
   - **凭据映射**：优先使用 CLI 原生登录。槽位以 `--env TARGET=@SOURCE` 保存变量名，运行时按需注入。日志脱敏范围见下方隐私说明。
   - **写任务永不自动重放**：写入模式失败、超时或限流一律立即停机，避免脏写或重复变更。
   - **超时处理**：超时（退出码 `124`）或中断时，路由器尝试终止 Windows Job Object 内的进程，或在 macOS/Linux 上终止本次创建的进程组。自行脱离进程组的子进程可能继续运行，请核对现场。
   - **并发锁与原子落盘**：跨进程文件锁 + 同目录原子替换，多任务并行写入台账不丢计数、不坏配置。

---

## 安装与自检

### 环境要求

- **Python 3.10+**（纯标准库实现，无需 `pip install` 任何第三方包）
- 至少已安装并自行登录 1 个受支持的外部 CLI Agent（例如 `codex`、`claude`、`opencode`、`cursor-agent` 等）
- 支持 Windows、macOS、Linux / WSL

### 第一步：放入宿主 Skill 目录

解压发行包 `yaora-codex-router-v1.1.0.zip` 后，将完整的 `yaora-codex-router` 目录复制到你所用 AI 编码宿主（如 Claude Code、Codex、Cursor、Orca、OpenCode 等）的 Skills 目录中，确保目录结构如下（共 12 个文件）：

```text
yaora-codex-router/
├── .gitignore
├── SKILL.md
├── README.md
├── LICENSE
├── THIRD-PARTY-NOTICES.md
├── references/
│   ├── runners.md
│   └── free-quota-catalog.md
├── scripts/
│   └── router.py
└── tests/
    ├── fixture_cli.py
    ├── test_router.py
    ├── test_pool.py
    └── test_safety.py
```

重新加载宿主 Skill 列表即可生效。请勿把个人状态目录 `~/.yaora-codex-router/` 或含密钥的 `.env` 混入 Skill 目录。

### 第二步：离线回归测试与可选的真实 CLI 探测

在解压后的 `yaora-codex-router/` 根目录执行。只需离线验证时，仅运行第一条。测试使用临时文件及模拟 CLI，可能耗时数分钟，无法验证真实账号、网络或计费。

```bash
# 1. 离线回归测试
python -B -m unittest discover -s tests -p "test_*.py" -v

# 2. 可选。确认本机 CLI 来源可信后再执行
python scripts/router.py onboard --scan
```

> 示例中的 `python` 指 Python 3.10+，Windows 可用 `py -3`，macOS/Linux 可用 `python3`。从其他目录运行时，请使用脚本的实际路径。

`onboard --scan` 不写路由配置，但会运行所发现的 CLI 的 `--version` 及 DSH 的 `--help`。首次引导和部分配置操作也会探测，DSH 在 `--dry-run` 下仍会探测能力。第三方程序可能读取登录状态、写缓存或联网。扫描耗时取决于安装情况与响应速度。

### 第三步：完成首次启用配置

你可以直接在聊天中让宿主 Agent 引导你完成配置，或在终端一步启用本机已安装的 CLI：

```bash
# 示例：启用 codex 与 claude，默认主力设为 codex
python scripts/router.py onboard --enable codex,claude --default-runner codex

# 可选：按角色记住分工（Codex 负责实现，Claude 负责只读代码审查）
python scripts/router.py config --set-role implement=codex --set-role review=claude
```

---

### 在 Codex 对话里首次使用

> $yaora-codex-router 先扫描本机 CLI，告诉我发现了哪些执行器、哪些仍需我确认登录。等我确认后，启用 Codex 和 Claude Code，默认用 Codex。

`onboard --scan` 用于预览本机安装情况，扫描结果不能确认登录或额度。确认后执行 `onboard --enable` 保存配置，再用 `config` 核对默认执行器和角色设置。Windows 示例中的 `python3` 可替换为 `py -3`。

### 先确认费用，再运行

`--pool` 延续原来的混合调度，首选与回退都可能收费。**只想用已确认的免费槽时，每次都加 `--free-only`**。这项开关只筛选本地声明，无法查询真实价格、剩余额度或阻止服务商改价、模型重定向和超额扣费。请先在供应商侧关闭后付费和付费自动切换，设置用尽即停，无法确认就不要调用。

#### 第一次配置一个槽

以下示例适用于已安装 OpenCode 的用户。先把 `example/free-model` 换成供应商确认的实际模型 ID。示例依赖 CLI 原生登录。已经完成引导时，还需确保该执行器在启用列表内。

```bash
python scripts/router.py --version
python scripts/router.py pool add oc-demo --runner opencode --model example/free-model --quota-type daily --privacy public_only
python scripts/router.py pool check oc-demo
# 核实账号、模型、用尽即停和期限后，才执行下一行
python scripts/router.py pool update oc-demo --billing free
python scripts/router.py pool next --free-only --mode read --privacy public
python scripts/router.py run --free-only --slot oc-demo --mode read --privacy public --dry-run --prompt "只回复 OK" --json
```

- 这组命令会写入槽位配置，不提交模型任务。演示时可在每条命令的 `router.py` 后、子命令前加相同的 `--home <全新空目录>`。请勿公开原始输出，里面可能有本地路径和槽位备注。
- `pool check <槽位>` 默认只查本机只读调用条件（含 CLI 文件、启用情况、变量引用与台账），允许公开专用槽。它不启动 CLI，不验证网络、权限是否生效或账号登录。看 `local` 的 `ready/blocked` 以及 `free_eligible` 和 `free_reason`。实际业务仍按隐私参数筛选。
- 只有确认需要**真实外发**且可接受消耗额度后，才单独执行 `python scripts/router.py pool check oc-demo --probe`。仅对符合纯免费条件的一个槽发送随机口令，使用临时空目录和只读模式，不带项目、文件、会话或自定义任务。路由器不回退、不写运行日志或更新台账。DSH 还会在临时目录执行能力检查。第三方 CLI 仍可能读取全局配置、环境和插件、联网或写缓存，需自行确认其可信及内部重试、计费策略。
- `call=unverified` 表示未探测或被拦截，`verified` 表示本次 CLI 成功返回预期口令，`failed` 表示探测失败或回复不符合预期。检查结果仅限本次，不能证明后端模型身份、长期可用或免费。检查失败返回 1。

#### 如何限制回退

`--billing` 可选 `unknown`（默认，含旧槽）、`free`、`paid`、`subscription`。限时额度使用 `--quota-type expiring --expires YYYY-MM-DD`。

免费确认只绑定当前槽位及目标配置。路由器对模型、profile、参数、配额规则、变量映射名、执行器来源和解析路径等计算版本化摘要，不把变量值、密钥或账号写入摘要。更改或清除已保存的执行器路径会撤销相应免费声明。无绑定的旧声明、旧版改写目标后的失配声明，以及命中不同可执行路径的声明都按未知处理。请核实后用 `pool update oc-demo --billing free` 重新确认。缺少本机程序时先按未知添加，修复安装路径后再确认。摘要只检测配置变动，无法防篡改，也无法识别同路径文件替换、同名变量换值、原生登录账号、CLI 内部配置和供应商计费变化。此类变更前请先改为 `unknown`，再重新核实。

`run --free-only` 自动使用池，`--runner` 只作过滤，角色只约束权限。预览、首次执行、显式槽和每次自动回退都要求明确标免费且当前有效的槽。必须有具体模型，排除 `fallback`、额外参数、不可用槽和缺少到期日的限时槽。不得覆盖模型、profile 或续接会话。空池返回 14，指定槽不可用返回 1。显式槽和写任务不自动重试。只读自动池要停在第一个槽可加 `--no-fallback`。需要取消免费声明可执行 `pool update oc-demo --billing unknown`。默认 runner 设置为 `pool` 不会永久开启纯免费模式。

#### Windows 找不到 OpenCode

先用 `pool check` 看原因。依次检查环境变量 `YAORA_CODEX_ROUTER_OPENCODE_BIN`、已保存的路径、PATH 绝对目录和常见安装位置（含 `~/.opencode/bin`）。自动搜索跳过当前目录和指定工作目录。若工作目录不同，请在 `pool next`、`pool check` 和 `run` 传入同一个 `--workspace`。探测只用它排除路径，仍在临时空目录执行。Windows 环境映射目标忽略大小写，请避免重复。识别部分 npm 入口并直接启动原生 EXE，不执行批处理包装器。显式路径无效会停止，不会自动安装。请核实来源后用 `python scripts/router.py config --set-bin "opencode=D:\Tools\OpenCode\opencode.exe"` 指向真实文件，或用 `config --clear-bin opencode` 清除旧配置。环境变量优先，需另行检查。文件头检查不保证程序能正常运行。

## 典型使用场景示例

安装完成后，平时直接在对话里说自然语言即可，由宿主 Agent 自动调用 `scripts/router.py`：

### 场景 1：Codex 主力写码 + 异构独立复核

```text
用 yaora-codex-router 把重构方案交给 implement 角色（Codex）落地，完成后用 review 角色做一轮只读代码审查，汇报改动、审查意见与测试命令结果。
```

### 场景 2：混合池分流外围轻任务（可能收费）

先在台账登记 1–2 个免费额度槽位（仅传变量引用名，绝不写明文密钥）：

```bash
# 添加一个限时体验槽位与一个每日刷新槽位
python scripts/router.py pool add codex-trial --runner codex --profile trial --quota-type expiring --expires 2026-12-31 --note "限时体验额度"
python scripts/router.py pool add oc-daily-free --runner opencode --model example/free-model --quota-type daily --reset-time 08:00 --env API_KEY=@FREE_API_KEY --note "每日免费只读巡检"

# 查看台账表格与下一次将自动选中的槽位
python scripts/router.py pool status --table
python scripts/router.py pool next --mode read --privacy private

# 干跑预览（不提交真实任务）
python scripts/router.py run --pool --mode read --prompt "检查本目录 TODO 项" --dry-run --json
```

之后直接对宿主说：

```text
把这份接口文档的字段核对（只读）交给免费池跑，记住汇报实际用到的槽位和模型。
```

### 免费池速查

| 要做什么 | 命令或参数 |
| --- | --- |
| 仅预览免费候选 | `pool next --mode read --free-only` |
| 核对单槽本地条件 | `pool check <槽位>` |
| 添加槽位 | `pool add <槽位> --runner <执行器> --model <模型>` |
| 查看台账和预览选槽 | `pool status --table`、`pool next --mode read` |
| 跑一次纯免费只读任务 | `run --pool --free-only --mode read --no-fallback --prompt "<任务>"` |
| 更新或移除槽位 | `pool update <槽位>`、`pool remove <槽位>` |

配额类型有 `expiring`（限时）、`daily`（每日）、`monthly`（每月）、`credit`（余额）和 `fallback`（兜底）。按活动规则填写 `--expires YYYY-MM-DD` 或 `--reset-time HH:MM`。槽位标签是本地记录，费用和实际剩余额度以供应商为准。普通任务保留默认隐私设置，只有确认内容可公开时才使用 `--privacy public`。

### 用 AIHOT 参考模型能力

编码和代码审查可先看 [AIHOT 编程榜](https://aihot.news/leaderboard/category/coding)。以下是 2026-12-18 的部分榜单快照，名次沿用原榜。

| 原榜名次 | 模型 | 编程分数 | 覆盖率 |
| ---: | --- | ---: | ---: |
| 1 | GPT-6.3 Astra | 78.7 | 83% |
| 3 | Claude Opus 5.5 | 75.7 | 100% |
| 4 | Gemini 4 Neon | 74.3 | 100% |
| 6 | Claude Sonnet 5.5 | 73.6 | 100% |

实际选择时，先按任务权限、隐私要求、CLI 可用性与额度筛选，再参考对应分榜。分数接近时结合评测覆盖率和本机试跑结果。CLI 模型别名只有确认对应到榜单的具体型号和版本后才引用分数，否则标记为「待核对」。榜单供人工选型参考，免费池按现有槽位优先级调度。

### 场景 3：普通模式原会话增量追问与返工

纯免费任务禁止续接，不要用返回的会话 ID 手动绕过筛选。继续处理时新建任务并再次带 `--free-only`，只读任务另加 `--mode read`。

```text
继续刚才 codex 的那个会话，把边界空值用例补齐并重跑单元测试。
```

### 场景 4：双模型疑难会诊

```bash
# 配置两个不同执行器（或 host + 外部 CLI）做双视角诊断
python scripts/router.py config --set-role diagnose=host,codex
```

---

## 支持的 9 大主流 CLI Agent

支持全名与常用简称（不区分大小写）：

| CLI Agent | 正式 Runner 名 | 简称与别名 | 只读模式 (`--mode read`) | 支持 `--profile` |
| --- | --- | --- | --- | --- |
| Codex | `codex` | `codex` | 支持（`read-only` 沙箱） | 支持 |
| Claude Code | `claude` | `cc`、`claude-code` | 支持（`plan`） | 不支持 |
| WorkBuddy | `workbuddy` | `wb`、`codebuddy`、`cbc` | 支持（`plan`） | 不支持 |
| Antigravity | `antigravity` | `agy`、`anti` | 支持（`plan`） | 不支持 |
| OpenCode | `opencode` | `opencode` | 支持（`plan` + 权限拒绝） | 不支持 |
| DeepSeek Harness | `dsh` | `deepseek`、`deepseek-harness` | 支持（`read-only`） | 支持 |
| Grok Build | `grok` | `grok-build` | 支持（`plan`） | 不支持 |
| Kimi Code | `kimi` | `kimi-code` | 明确拒绝（官方非交互自带 auto） | 不支持 |
| Cursor CLI | `cursor` | `cursor-agent`、`cursor-cli` | 支持（`plan`） | 不支持 |

各 CLI 的详细调用参数、认证方式与排错指引见 [references/runners.md](references/runners.md)。

---

## 配置、隐私安全与卸载

### 状态目录与环境变量

- **默认状态目录**：`~/.yaora-codex-router/`（包含 `config.json`、`config.lock` 和 `runs/<run_id>/` 运行产物）。
- **自定义状态目录**：命令行传 `--home <路径>` 或设置环境变量 `YAORA_CODEX_ROUTER_HOME`。
- **自定义 CLI 路径**：通过 `python scripts/router.py config --set-bin <runner>=<绝对路径>` 或环境变量 `YAORA_CODEX_ROUTER_<RUNNER>_BIN`（如 `YAORA_CODEX_ROUTER_CODEX_BIN`）指定。

### 隐私与回退边界速览

- **默认私有保护**：`run` 默认 `--privacy private`，自动池和显式 `--slot` 均拒绝 `public_only` 槽位；仅在明确传 `--privacy public` 时允许使用 `public_only` 槽位。
- **回退仅限自动池只读**：自动池包括显式 `--pool`、未指定槽的 `--free-only`，以及默认执行器为 `pool` 且未另指定目标的调用。只读模式（`--mode read` 或只读角色）且启用了 `auto_fallback` 和未传 `--no-fallback` 时，收到明确 HTTP 429、HTTP 402 或额度/限流信号才自动切槽；`write` 任务遇错立即停止，绝不重放。
- **敏感 vs 非敏感变量引用**：
  - 所有槽位（含停用槽）在 `--env TARGET=@SOURCE` 中声明的 SOURCE 名称均从子进程继承环境移除。同一任务回退期间，即使删除槽位或清除映射，已识别的 SOURCE 名称仍保持隔离。只有所选槽位的映射会按 TARGET 注入，可显式共用同一 SOURCE。扫描与直接指定 runner 不注入槽位凭据。请使用专用 SOURCE 名，避免占用原生认证或系统变量。不得用 `--plain-env` 转发已声明的敏感来源。
  - 普通非敏感短开关（如 `1`）可用 `--plain-env TARGET=@SOURCE`（脚本会拒绝含 `KEY/TOKEN/SECRET` 等敏感字样的变量名），避免短值全局替换破坏 `session_id`。
- **脱敏范围**：路由器对已声明且当前可读取的非空 SOURCE 值及部分常见 JSON 转义形式做文本替换，覆盖本地提示词副本、事件、标准错误、摘要和结果中的响应、错误及会话 ID。短值可能误遮盖普通文本。未声明的凭据、截断或重新编码的内容、路径与配置元数据、第三方日志等不保证受保护。不要在提示词、参数、路径、备注中写密钥。
- **数据去向**：路由器在本机编排。其他环境变量（包括未声明的别名和原生认证变量）仍可能由 CLI 继承。实际派发会把任务原文交给 CLI，本地日志脱敏不会改写外发内容。CLI 能看到当前目录，可读取项目并按其设置将内容发送给服务商，可能产生费用。请先核对权限与数据政策。
- **入口与产物**：工作区用子进程当前目录表示，`--file` 仅接受解析后位于工作区内的文件，自动添加到提示词的是相对路径。运行记录可包含绝对路径，请勿直接分享。实际执行时，`run --json` 的标准输出含 `contract_version: 1`，磁盘上的 `result.json` 不含该字段。
- **免费额度筛选原则**：离线基线与筛选规则见 [references/free-quota-catalog.md](references/free-quota-catalog.md)。

### 迁移旧环境变量

若曾手工编辑旧版配置并在槽位中遗留明文 `env` 字段，新版会直接拒绝读取和执行以防泄露：

1. 先按服务商流程轮换可能已暴露的旧密钥，优先改用 CLI 原生登录；
2. 执行 `python scripts/router.py pool migrate-env`，丢弃旧明文并转换为同名引用，同时自动停用受影响槽位；
3. 按需使用 `pool update <slot> --clear-env --env CLI_TOKEN=@TEAM_TOKEN --enable` 重新启用。

### 完全卸载

1. 从宿主的 Skills 目录删除 `yaora-codex-router/` 文件夹；
2. 如不再保留配置与运行历史，删除本地状态目录 `~/.yaora-codex-router/`（若设置了 `YAORA_CODEX_ROUTER_HOME`，则删除对应目录）。

卸载不会修改你本机已安装的各 CLI 本体或项目仓库代码。

---

## 开源许可与合规致谢

本项目采用 **MIT License** 开源许可（详见 [LICENSE](LICENSE)），基于上游 MIT 开源组件进行重构、功能整合与商业化封装。完整的上游版权声明与 MIT 许可正文见 [THIRD-PARTY-NOTICES.md](THIRD-PARTY-NOTICES.md)。

## 维护与反馈

使用 Python 3.10+，在根目录运行 `python -B -m unittest discover -s tests`。修改路由或协议时请补充隔离回归用例，保持文档和示例同步，发布前重新解压测试并核对 SHA-256。反馈问题请附版本、系统、脱敏后的复现步骤、预期与实际结果，勿粘贴个人路径、私有代码、凭据、配置或原始日志。保留 LICENSE 和第三方署名。

> **验证声明**：本发行包随附完整离线隔离回归测试套件（覆盖 9 大 CLI 适配、免费池调度、超时进程树终止、并发锁、脱敏与防重放）。各第三方外部 CLI 的真实安装、账号登录、模型计费与服务端策略均由对应服务商决定，请在使用前按自身需求核对官方条款。
