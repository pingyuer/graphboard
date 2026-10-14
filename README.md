# graphboard

## v0.3：委托执行 harness（可选启用）

v0.3 增加持久化的委托、组件任务、执行实例与验收结果。用户向 gb 委托一段工作；
gb 在授权范围内拆解、派发、审阅、返工和整合。运行时检查依赖、并发容量、资源、
文件范围、执行身份与规格版本。提交并不等于验收，流畅推进并不等于结果正确。
下文原有 `gb_pull` / `gba_approve` 工作流继续作为 legacy 模式兼容。

### 启用与本地演示

```bash
pip install -e '.[test]'
gb init /path/to/new-project --mode harness --host omp
# 或 --host opencode；生成 gb 导演角色及 conductor MCP 配置
python examples/harness_demo.py --directory /tmp/graphboard-v03-demo
```

演示实际启动两个独立进程，验证其产出后启动汇合组件，再验收交付。
演示 host 是确定性程序，用于验证执行闭环，不代表模型能自动作出正确判断。
不传 `--directory` 时使用临时目录并在结束后删除。请为演示指定新目录。

旧数据库会自动增加 harness 表，原图和节点保持兼容；不会自动重写既有角色或
AGENTS.md。`init --mode harness` 默认拒绝覆盖 legacy 工作区；不要用 `--force`
迁移数据，因为原有 force 语义会重新初始化数据库。已有项目可以通过 CLI 使用
harness，并为专用 gb 会话设置 `GB_HARNESS_ROLE=conductor`，自行合并新的角色规则。

### 执行架构与边界

```text
用户委托 → gb 判断和规划 → MCP → SQLite harness 引擎
                                  ↓ 持久化派发意图与资源预留
                             宿主执行桥 → subagent / 进程
                                  ↓ 版本化产出与完成事件
                             gb 审阅 → 依赖放行 → 整合交付
```

引擎不调用模型，不把判断写死成工作流。gb 决定拆解和审阅策略；引擎落实可机械
检查的约束。小步骤可以留在一个组件内部，不要求每次工具调用都成为任务节点。

| 对象 | 持久化内容 |
|---|---|
| work | 目标、整段工作验收条件、用户授权、预算、规格版本、最终交付 |
| task | 执行要求、组件验收条件、显式依赖、操作类型、文件范围、资源标签 |
| attempt | 一次执行的能力凭证 hash、宿主关联、状态、检查点、git 基线 |
| result | 产出内容快照及 SHA-256、逐项证据、限制、验收结论与理由 |
| event / decision | 可重放事件和显式确认游标；需要用户决定的问题、选项与答复 |

一个任务最多有一个未停止的执行实例。依赖必须已验收；资源标签为排他预留；
相同仓库中重叠的已声明写入范围不能并发。取消请求不会释放资源，实际停止确认
才释放。规格修订保守地使全部旧结果失效，并请求停止旧执行；旧凭证不能继续提交。
修订使用 `expected_revision` 检查并发版本，可通过 `task_updates` 同时替换指定组件的
spec 和 acceptance。每次执行保存当时的完整契约，旧结果的审计不会随新 spec 改写。

文件范围检查用于规划、并发预留和产出注册，**不是操作系统沙箱**。实际文件读取、
写入、shell、网络和工具权限必须由宿主实施。检查和审阅证据仍需要 gb / reviewer
作出真实判断；进程成功退出和自报证据不会自动成为验收。

### 注入与恢复

`gbh_resume` 返回 `graphboard.harness/v1` 执行包：当前目标、完整组件 spec、验收条件、
操作与文件授权、输入结果快照、工作目录、认领时 git 基线、结构化检查点和未确认事件。
必要信息直接提供，其他材料按需读取；不倾倒导演聊天和整个项目历史。
git 基线包含 HEAD 与脏文件数量，尚不是完整的未提交修改快照。

每个 worker MCP 实例使用宿主注入的 `GB_ATTEMPT_CAPABILITY` 和
`GB_HARNESS_ROLE=worker`；它只注册 resume、checkpoint、submit、ack 四个工具，
没有治理工具或任意任务 ID 参数。凭证只在首次 prepare/dispatch 时返回，不进状态
视图和事件记录；它是敏感能力凭证，应传给宿主环境而非公共日志。

checkpoint 与系统状态说明分开存储，返工时保留。读取事件不会确认消费，收到后
显式 ack；响应丢失可以重放。导演重启通过 status 和 events 重建工作视图。

`GB_HARNESS_ROLE=conductor` 注册结构化治理工具；默认 `legacy` 保持原工具集。
conductor 连接是可信控制面，必须由宿主限制访问。引擎不会认证聊天中的“用户批准”，
也不会替代宿主本来的权限审批。worker 能力隔离适用于 MCP，不阻止有 shell/数据库
访问权限的进程直接修改数据库。

### MCP 操作

| 工具 | 行为 |
|---|---|
| `gba_harness_start` / `plan` | 保存整段授权与组件契约；同内容请求可安全重放 |
| `gba_harness_dispatch` / `tick` | 派发指定任务 / 当前就绪任务，不自动验收 |
| `gba_harness_status` / `events` / `ack` | 工作恢复、事件读取与消费确认 |
| `gba_harness_review` / `finish` | 验收结果；用当前已验收结果支持整段交付 |
| `gba_harness_stop` / `cancel` | 请求停止一次执行 / 整段工作 |
| `gba_harness_started` / `stopped` | 原生宿主报告真实启动与停止；不代替实际进程操作 |
| `gba_harness_revise` | 修订目标、授权与组件 spec，递增版本并使旧结果失效 |
| `gba_harness_decision` / `resolve` | 提出并记录用户决策；答复本身不扩张授权 |
| `gbh_resume` / `checkpoint` / `submit` / `ack` | worker 的固定执行上下文与产出协议 |

返回结构化 `ok`、业务数据，或 `code`、`message`、`retryable`。执行与资源预留使用
SQLite 写事务；提交和审阅分开。start 的 request_id 与 dispatch 的 request_id 幂等；
相同任务定义的 plan 可重放；重复 submit 必须与首次内容一致。

### CLI 与进程宿主协议

`gb harness <operation> --input request.json` 接收 JSON；省略 input 时从 stdin 读取。
例如 start 请求（CLI 使用 authorization，MCP 参数名为 policy）：

```json
{
  "request_id": "implement-feature-1",
  "goal": "实现并验证功能",
  "acceptance": ["功能通过验收"],
  "authorization": {
    "actions": ["read", "write", "test"],
    "allowed_paths": ["src", "tests"],
    "max_parallel": 2,
    "max_attempts": 3,
    "timeout_seconds": 1800
  }
}
```

plan 请求使用 work_id 与 tasks 数组。每个任务包含 name、spec、acceptance，按需
包含 actions、scope、resources、depends_on（组件名称，可前向引用）。write 任务
必须声明非空 scope，并且处于整段授权的 allowed_paths 内。

宿主桥是可信的 argv 配置；不是模型通过 MCP 提交的任意命令：

```bash
gb harness configure-host --input host.json
# host.json: {"argv": ["/absolute/path/to/python", "/absolute/path/to/your_host_bridge.py"]}
gb harness tick --input work.json
# work.json: {"work_id": "work-..."}
```

也可以通过 `GB_RUNNER_COMMAND='["...", "..."]'` 设置 argv，优先于 board 配置。
桥接进程从 stdin 读取执行包，从 stdout 返回唯一 JSON 对象，诊断写 stderr：

```json
{
  "summary": "完成内容",
  "artifacts": ["/path/from/packet/workdir/report.md"],
  "evidence": {"组件验收条件原文": "对应验证依据"},
  "limitations": ["尚未验证的边界"]
}
```

宿主命令在项目目录运行；结果应写到任务包指定的 workdir 或已授权 scope。
输出限 1 MiB；超时、异常退出、无效 JSON 会产生失败事件并允许预算内重试。
独立 bridge 进程持续写入结果，MCP/导演会话退出不会删除执行状态。取消会终止
host 的进程组；host 不得自行脱离该组后遗留无人管理的进程。远端作业需由具体
host 桥接器负责停止并确认。

原生 subagent 接入使用 native dispatch/CLI prepare，返回 packet 与 worker_mcp
连接描述（command 数组和 environment）。宿主需按自身格式安装该 worker 连接，
不要继承项目的 conductor MCP 配置；同时允许任务 workdir 的产出写入，保护 board
控制文件。随后由宿主 start/stop 回报。
本版提供进程桥和原生接入协议，**尚未内置 omp/opencode/Codex 的原生 subagent
连接器或主动唤醒导演的插件**。tick 只推进就绪执行，审阅和后续 tick 由导演或
外部事件循环调用。没有可用宿主时明确返回 host_unavailable，不假装已经启动。

若派发后 bridge 意外死亡或首次 capability 响应丢失，不会自动再次启动同一个
attempt，避免重复副作用。确认原执行已停止后使用 stop/stopped，再创建新的
dispatch request_id。`stopped` 是可信恢复操作，不会替你杀进程。

### 开发验证

```bash
pip install -e '.[dev]'
ruff check
ruff format --check
mypy
python -m pytest -q
python examples/harness_demo.py
```

静态检查当前覆盖 v0.3 新增 harness 模块、进程桥和示例；原有 legacy 模块尚未
纳入同一质量门禁。请求与结果边界提供类型契约，SQL 查询、状态转换、文件存储
和宿主配置分开组织。大文件复制、哈希和 git 调用不持有数据库写锁；提交时重新
校验执行代次、版本和取消状态。产出先完整写入并 fsync，再发布内容快照并提交
数据库引用；失败操作可能留下未引用 blob，临时 staging 目录会清理。

宿主配置采用 0600 临时文件和原子替换。schema 使用独立版本标记，未知版本
明确拒绝而不重写任务数据；打开失败会关闭连接。POSIX 进程桥回收子进程，收到
SIGTERM 时先停止执行再记录结果；编程错误保留日志和 traceback，不伪装成
错误的宿主 JSON。SIGKILL 或机器掉电仍需按前述恢复协议确认执行是否停止。

测试包括并行汇合、拒绝错误结果、缺失产出、证据缺失、快照篡改、旧执行写入、
资源竞争、取消确认、消息重放、规格更新、预算、CLI 与隔离的 worker MCP 工具。

---

多 agent 科研工作流的图上自动机：一个 MCP server + CLI，在 SQLite 中维护任务图
（节点 + 边），用转移文法裁决节点的派生与生效。控制状态外化到库里，LLM 会话
保持最小上下文；人是调度器，乐观并发，冲突靠廉价重定位消化。

## 它解决什么场景

你在做一个 AI 研究项目，脑中有了创新点。没有 graphboard 时的日常：开着一堆
agent 会话，手动在会话之间复制粘贴上下文，看板笔记散落在仓库里，改一次方向
要挨个通知，agent 的上下文越聊越脏、越聊越笨。

有 graphboard 之后，同一个项目变成这样：

```
你 × gb（导演）  ：「这个项目要做 X，先要一个提案角色」→ gb 起草角色，你确认，落盘
你 × 提案 agent  ：讨论 idea，把它结晶成提案节点 → 你批准
你 × 实现 agent×2：各说一句「pull 你的节点」，两个脑子并行开工，互不干扰
你 × 审阅 agent  ：pull 审阅节点，gb_query 聚合两个分支的产出，裁决通过或打回
中途想法变了     ：直接说，agent 用 note 吸收；节点太大，agent 用 gb_split
                  拆成细原子，其他 agent 来认领碎片
```

你全程只做三类动作：**批准**（决定什么该发生）、**转向**（公告/文法/改 spec）、
**加人手**（开新会话切角色）。会话之间零复制粘贴——它们共享的是图，不是聊天记录。

对应最初的四个痛点：

| 痛点 | 机制 |
|---|---|
| 上下文污染 | 会话常驻 = 身份 + 当前节点 + anchor；其余按需查询，预载即污染 |
| 人类介入困难 | 文法改一处影响所有未来裁决；公告在下次 pull 强制注入 |
| 仓库污染 | board 收进 `.board/`（gitignore）；代码产出留仓库，协调产出进 workdir |
| 多 agent 协调混乱 | 图是唯一事实源；认领原子化不撞活；角色分离 = 上下文分离 |

**图是开放的**：节点类型、角色、转移规则全是项目数据。AI 项目可以长成
「提案→执行」，产品项目可以长成「设计→实现→测试」——由 gb 导演按项目塑形。
任务怎么切，上下文就怎么切：你脑中完成「设计与实现的分离」的那一刻，
agent 们也获得了同样干净的分离。

## 设计理念

1. **人是调度器，不是自动化**。系统不替你决策；它放大你的决策——批准、转向、
   加人手，每个动作一次生效、全局可见。
2. **控制状态外化**。agent 是健忘的一次性脑子，图是项目的长期记忆。会话死了
   重开，pull + anchor 无缝接上。
3. **控制面与信息的解耦**。边只记谱系（谁派生了谁），不决定你该读什么；
   装载靠查询（gb_query 三层旋钮：清单 → 读文件 → 不读）。
4. **创建自由，生效受控**。任何 agent 可以提案（proposed），生效要过文法裁决
   或人批。默认 approve——安全方向上的最大自由。
5. **蒸馏，不倾倒**。跨会话过界的只有蒸馏物（角色文件、契约、产出指针），
   对话永远不过界。
6. **乐观并发**。共享工作副本，不隔离不锁；冲突靠 git 基线 diff 廉价重定位。
7. **server 无域，项目皆数据**。换领域不改一行代码；角色和文法随项目生长。

## 前置条件

- **Python ≥ 3.10**
- **宿主环境**：适配 **omp (oh-my-pi)** 与 **opencode**。
  - **omp 模式**：`gb init --host omp` 生成根目录 `.mcp.json` 并安装中控角色至 `.omp/agents/gb.md`（检测到 `.omp/` 时自动生效）。
  - **opencode 模式**：生成 `opencode.json` 权限门控配置与 `.opencode/agents/` 目录。
- **git**（推荐）：项目版本化 + 多 agent 的提交纪律（显式 pathspec、
  `gb <node-id>:` 消息约定、危险 git 操作被权限闸门禁止）。
- 联网（首次安装拉 `mcp`、`PyYAML` 两个依赖）。

## 安装

```bash
# 从 GitHub 安装（推荐，钉版本）
pip install git+ssh://git@github.com/pingyuer/graphboard.git@v0.1.3

# 跟 main 分支
pip install git+ssh://git@github.com/pingyuer/graphboard.git

# 升级
pip install --upgrade git+ssh://git@github.com/pingyuer/graphboard.git@vX.Y.0

# 开发者（本机源码实时生效）
git clone git@github.com:pingyuer/graphboard.git && pip install -e graphboard
```

装后验证：

```bash
gb --help                                # CLI 就位
python -c "import graphboard.server"     # MCP 模块可导入
gb init /tmp/smoke && gb --board /tmp/smoke/.board doctor   # 冒烟
```

私有仓库说明：SSH 方式需目标机配好 GitHub SSH key；也可改用 HTTPS 形式
`git+https://github.com/pingyuer/graphboard.git`（按提示认证）。

## 快速开始（一条命令 + 一场对话）

```bash
cd /path/to/project         # 任何目录，无需已有仓库

# 使用 omp 宿主（推荐）:
gb init --host omp          # 单步脚手架：.board/ + .omp/agents/gb.md + AGENTS.md + .mcp.json
omp                         # 启动 omp，切换至中控角色 (/agent gb)

# 或使用 opencode 宿主:
gb init                     # 生成 .board/ + .opencode/agents/gb.md + opencode.json
opencode                    # 启动 opencode，Tab 切到 gb 角色
```

然后和 gb 对话，它是项目导演：

```
你：这是个 AI 项目，先要一个提案角色，负责细化我的 idea
gb：〈起草角色：Claims/Duties/Loading/Outputs/完成判据〉确认吗？
你：可以 → gb 调 gba_role 落盘
你：提案完成后转执行，执行要人批准
gb：规则草稿 proposal--done-->implementation [approve]，写入吗？
你：写 → gba_grammar 校验后写入
gb：根节点已播下。新开一个会话切到提案角色，说「pull 你的节点」即可开工。
```

**中途要新角色**：回 gb 会话重复上面的三句话。开放图随项目生长。

## 核心概念

- **节点**：一件工作。八态状态机：
  `proposed → pending → active → running → done`，加 `blocked / rejected / canceled`。
  - `active` = agent 正拿在手里（占**注意力**，一个脑子同时只有一份）
  - `running` = 工作自主执行中、agent 已脱身（占**外部资源**，可以有多个）
- **优先级调度**：每个节点带 `priority`（1-9，默认 3，小数先被 pull）。这是
  **调度提示，不是依赖**——不建模先后约束，只决定队列里谁先被认领。submit/split
  派生的子节点继承父优先级；conductor 用 `gba_priority` 重排排队中的节点
  （配合 hold 的"移出队列"，priority 是"队列内排序"）。
- **创建自由，生效受控**：`gb_propose` 恒为 proposed；`gb_submit` 声明的后继由文法
  裁决——`auto` 规则直接 pending，其余等人批。`default: approve` 兜底。
  submit 若漏声明了文法里的 auto 后继，返回里会带 notice 提醒。
- **委托执行（发起→脱身→收割）**：长训练/编译/管道/外部等待这类自主运行的活——
  worker 发起后 `gb_delegate`（声明占用的资源标签 + 怎么检查 + 何时回查）立刻
  脱身干下一个活，**不等**；`check_after` 到期回来用 `gb_submit` 收割，出事了
  `gb_reactivate` 接管。接耗资源的活之前先 `gb_query state=running` 看占用，不抢。
  这是「别抢显存」的泛化：别抢任何共享资源。
- **split 细原子**：节点干到一半太大，`gb_split` 拆成子节点（父节点 blocked 释放
  owner，其他脑子可认领碎片）；子节点全部 done 时父节点自动回到 pending 待收拢。
  任务怎么切，上下文就怎么切。
- **治理动作**：`hold`（推迟排队节点）、`release`（复活 blocked）、
  `cancel`（作废被取代/放弃的节点，终态、留审计）、approve/reject。
- **修复动作（图的纠错能力）**：状态是图对外部世界的承诺，承诺可以被修复——
  `reopen`（终态 done/rejected/canceled 拉回 pending，世界变了就改图，锚点保留、
  events 留痕）、`archive`/`restore`（终态节点收进冷库，活图视图不再扫到，可
  恢复）、`supersede`（原子取代：cancel 旧 + 批准新 + 记 superseded_by，一个
  意图一条审计）。修复永远是留痕的原子操作，绝不静默改写历史。

## 注入平面：薄注入 + 节点一等公民

设计基线：**会话常驻 = 身份（含背景）+ 当前节点（摘要）+ anchor + 增量**。
agent 是连续行为体（像跟进项目的员工），MCP 只做"现在在做什么"的薄注入，
绝不重复灌注它已知的东西。注入追求四条性质：分角色、新鲜、蒸馏、最小。

- **背景一次性注入**：项目章程 `gba_charter`（存 `.board/charter.md`）在
  `gba_role`/`gb role new` 生成角色时**烙进角色文件的 Background 槽**，连同该
  角色认领类型的 contract。worker 出生即知道项目是什么，之后不再重复注入。
- **节点摘要是卡面**：每个节点带 `summary`（propose 显式给、后继取 spec 首行、
  `gba_summary` 可修复）。**pull 只注入 summary**，全文 spec 一律 `gb_status <id>`
  按需取——板面视图（list/query/status）也只显示 summary。
- **pull 注入的完整清单**：summary + anchor + inputs 路径 + 未读 message/公告 +
  workdir/baseline。就这些。contract/facts/全文 spec 都不在 pull 里。
- **anchor 与 message 分离**：`nodes.note` 是 worker 的**锚点**（我在哪、怎么续传），
  仅 owner 可写，release 接管时保留；conductor 的指令/通报走 `gba_message`
  （追加式、带作者与受众、任何状态可写包括 done），在受众下次 pull/status 时投递，
  永不覆盖锚点。
- **受众过滤**：`audience` 可以是 `*`（全体）、角色名（如 experimenter）或 owner
  全名。announce 与 message 都只在受众匹配时投递。
- **facts 读开放、写治理**：`gb_fact`（全员只读）查少量易变事实（端口、URI、机器
  清单），`gba_fact`（仅 conductor）管理写。**查询式、按需取**（不在 pull 注入）；
  关键变更用 `gba_announce` 广播。别把环境事实冻进 spec 或角色文件。
- **认领可撤销**：误 pull / 依赖未就绪，worker 用 `gb_release` 把自己的 active
  节点放回 pending（保锚点）——认领很轻，放回去也一样轻。放回后如实上报、停手
  等待，不反复拉同一节点空转。
- **消息投递/检视分语义**：`gb_status(id)` 是**检视**（全量消息、不消读，conductor/
  诊断用）；`gb_status(id, owner=<你>)` 是**投递**（按受众过滤 + 标记已读，worker
  收信）。`gba_message` 承诺在 gb_pull 或带 owner 的 gb_status 送达。
- **自我视图**：`gb_status` 传 owner 时优先列出本人 active/running 节点（含锚点），
  会话死亡重开 = 一次确定性的重定位。
- **文法**：`transitions.yaml`，结构化编辑（写前 `gb grammar check` 校验，非法拒绝落盘）。
  引用未声明的节点类型会**自动声明**（占位 contract，doctor 会提醒你补全）；
  闭环无根默认拒绝（错误信息附两条出路），`force` 可显式接受。
- **角色**：按范式生成的数据（`gba_role` / `gb role new`），进 git 可审可回滚。
- **装载三层旋钮**：`gb_query`（清单+摘要）→ 原生 read（具体文件）→ 不读。
  边只记谱系，不决定你该读什么——fan-in 靠查询，不靠布线。
- **上下文洁净**：会话常驻 = 身份 + 当前节点 + anchor。gb 会话的讨论不过界，
  过界的只有蒸馏物（角色文件/契约/文法数据）。工作角色看不见 gba_* 工具。
- **干预三层**：改文法→未来生效判定；announce（可带 TTL）→下次 pull 注入；
  粘贴进会话→即刻。

## 工具命名空间与权力结构

| 命名空间 | 工具 | 谁可用 |
|---|---|---|
| `gb_*` 工作 | pull / release / submit / split / delegate / reactivate / propose / note / status / query / fact / doctor | 全体角色 |
| `gba_*` 治理 | approve / reject / release / cancel / hold / announce / priority / message / fact / charter / summary / reopen / archive / restore / supersede / role / grammar / bootstrap / export | 仅 gb |

`gb init` 生成的 opencode.json 里 `gba_*` 全局禁用、gb 覆盖启用——之后生成的
任何新角色自动无权，零维护保住权力边界。控制面文件（`.board/`、角色文件、
opencode.json）对所有 agent 的文件编辑工具**硬 deny**，只能经 MCP 工具合法修改。

**队列顺序只属于 human/conductor**：worker 不得重排、改优先级或跳过节点；被要求
时拒绝并请对方去问 gb conductor（`gba_hold`/`gba_priority` 是唯一合法调度通道）。
用户对顺序的试错尝试是正常使用的一部分，边界清晰即可，不做额外机制。

## 项目结构（gb init 产物，全部自包含）

```
<project>/
├── .board/                  # graph.db(gitignore) + yaml + nodes/*/out(进 git)
├── .opencode/agents/gb.md   # 导演角色（工作角色由 gb 对话生成）
├── AGENTS.md                # 五条铁律
├── opencode.json            # MCP 配置 + 治理门控（GB_BOARD/GB_PROJECT/GB_REPO）
└── .gitignore               # 有 git 时自动补 .board/*.db*
```

board 定位优先级：`--board` → `$GB_BOARD` → 从 cwd 向上找 `.board/graph.db`
——**在项目目录里，gb 命令零参数可用**。

## 人类命令速查（CLI = 脚本/急救通道）

```bash
gb init [dir] [--host omp|opencode|auto] [--name N]
              [--template minimal|rd-classic|experiment|branching]
              [--agents gb,proposal,...] [--git] [--force]
gb list [--state S] [--archived] / show <id> / export
gb query --type T --state S --under <id> --owner O [--archived]
gb approve <id> | reject <id> | hold <id> | release <id> | cancel <id>
gb announce "..." [--ttl-days N] [--audience A] [--clear]
gb split <id> --owner O --child TYPE|SPEC [--child ...]
gb delegate <id> --owner O [--resources R] [--note N] [--check-after T]
gb reactivate <id> --owner O
# 调度
gb priority <id> LEVEL [--reason R]          # 1-9，小数先被 pull（默认 3）
# 注入（薄）
gb charter ["..."]                           # 看/设项目章程（烙进角色 Background）
gb summary <id> --text "..."                 # 修复节点摘要（卡面）
gb message <id> --text "..." [--audience A]  # 定向消息，pull/status 投递
gb fact set KEY VALUE | fact remove KEY | fact list   # 查询式，不在 pull 注入
gb release <id> --owner O [--reason R]       # worker 自助退回误认领的节点
# 修复
gb reopen <id> [--reason R]                  # 终态拉回 pending（世界变了）
gb archive <id> [--under] | restore <id>     # 冷库归档 / 恢复
gb supersede OLD NEW [--reason R]            # 原子取代（cancel+approve）
gb role new NAME --repo R --desc D --claims T1,T2 [--background B]  # 手动通道
gb grammar check
gb grammar add --from X --on E --to Y [--activate auto] [--budget N]
gb grammar remove --from X --on E --to Y
gb doctor [--orphan-hours 4] [--stale-hours 24]
```

## 模板（可选起点，不是模具）

| 模板 | 形状 |
|---|---|
| minimal（默认） | 空文法，全由 gb 对话搭建 |
| rd-classic | proposal → implementation → acceptance；fail 自动返工 budget 3 |
| branching | plan → implementation×N → review（查询聚合）→ harvest |
| experiment | hypothesis → experiment → analysis → writeup |

## 委托执行（长时任务不挂 agent）

小时级自主运行的活（训练/编译/管道/外部等待）——agent 的职责是**发起 + 稍后收割**，
不是持续执行。注意力（active）与外部资源（running）是两种并发维度：

```
worker pull 节点 → 起外部执行（如 tmux）→ gb_delegate(resources, note, check_after)
  → 节点 running，worker 脱身去 pull 下一个活（一个脑子 = 1 active + N running）
  → check_after 到期：worker 回来检查 → gb_submit 收割 done，
    或 gb_reactivate 接管（外部执行崩了要修）
```

- `resources` 是轻量标签（如 `gpu:srv1;machine:srv2`），非分配器
- 接耗资源的活前 `gb_query state=running` 看占用，不抢任何共享资源
- doctor 浮现 check_after 已到期的 running 节点；告警同一 owner 多个 active
  （长任务请 delegate，别攥在手里）

## 会话死亡与接管（release 协议）

worker 会话可能死掉。状态图显式管理这件事：

```
1. 发现：doctor 报「possibly orphaned」（active 节点超过 --orphan-hours 无更新）
2. 释放：gb 或人确认会话已死 → gba_release <id> → 节点回 pending，
         owner 清空，anchor note 保留，events 留痕
3. 接管：新 worker pull 到节点 → 读 note 里的锚点（tmux 会话名/server/进度）
         → 确认远端进程还活着 → 继续，用自己的 owner 名 submit
```

配套纪律：worker 有实质进展就 `gb_note` 一次——锚点即心跳，note 的新鲜度
就是 doctor 判断失联的依据。不做自动超时释放：判定死亡是需要上下文的人类判断。
被取代/放弃的节点用 `gba_cancel` 作废（终态、留审计），别用 note 假装标记。

## 多 agent 的 git 管理

board 不隔离工作副本（乐观并发），git 纪律代替分支：

- **pull 给基线**：认领返回 `baseline: <hash> (+N dirty files)`——重定位时
  `git diff <baseline>` 即「这个节点期间世界变了什么」（人和别的 agent 的改动都算）
- **提交纪律**：只提交自己改的文件（显式 pathspec），消息 `gb <node-id>: 摘要`，
  submit 前收尾提交；严禁 `git add -A` / `commit -a`（会把他人半成品扫进来）
- **硬闸门**：init 在 opencode.json 写入 bash 权限——`git push / rebase / merge /
  reset --hard / 切分支 / add -A / commit -a` 全体 agent 物理禁止（不覆盖已有规则）
- **git 可选**：init 默认不 git init（`--git` 显式开）；已有 .git 自动补
  .gitignore（db/wal/shm/server.log/node_modules）；无 git 系统照跑

## 监控与调试

- **事件审计**：所有操作（含被拒的失败调用）记录到 events 表。
  `gb log [--last N] [--tool X] [--owner O] [--node ID]`
- **体检**：`gb doctor`（CLI）或 `gb_doctor`（MCP，gb 会话里对话式体检）——
  db 完整性、文法（含 swap 检测）、owner 格式、workdir、陈旧 proposed、
  假认领、blocked 孤儿、静止链提醒。异常退出码 1。
- **server.log**：`.board/server.log` 每次 MCP 工具调用一行 JSON
  （工具/参数摘要/成败）；`GB_DEBUG=verbose` 记全量参数与返回；
  `GB_DEBUG=0` 关闭。

## 模块结构

```
graphboard/
├── core.py            # 领域核心：pull/submit/split/propose/query/事件（纯函数）
├── grammar.py         # 文法：加载/解析/评估/静态检查/结构化编辑（含 swap 防护）
├── doctor.py          # 体检规则（CLI 与 MCP 共用）
├── scaffold.py        # 项目脚手架：init/agents/AGENTS.md/opencode.json/git 闸门
├── roles.py           # 角色范式：渲染/写入/列表/nodetypes 补全
├── gitutil.py         # git baseline 探测
├── render.py          # 纯文本渲染（预算控制）
├── db.py              # SQLite WAL + schema
├── cli.py             # gb 命令（argparse 薄壳）
├── server.py          # MCP 基础设施（env/缓存/guard/日志）
├── tools_work.py      # gb_* 工作工具注册
└── tools_governance.py# gba_* 治理工具注册
```

## 设计公理

1. **上下文解耦**：预载即污染；一切按需检索。
2. **控制面不变，信息面查询化**：边记谱系，装载靠查询。
3. **图在库，载荷在盘**：代码产出留仓库原位，协调产出进 workdir（pull 给出路径）。
4. **server 无域，项目皆数据**：文法、契约、角色随时生成随时改。
5. **蒸馏，不倾倒**：跨会话的只有蒸馏物，对话不过界。
6. **乐观并发**：共享工作副本，多写不锁；原子认领不撞活；重定位靠 pull/query。
7. **会话一次性**：脏了就杀掉重开，pull + anchor 无缝接上。
8. **注入即薄快照**：agent 是连续行为体，会话常驻 = 身份（含背景）+ 当前节点
   （摘要）+ anchor + 增量。背景在生成角色时一次性烙入；pull 只发"现在在做什
   么"，全文与环境事实一律按需检索。预载即污染，重复灌注同样是污染。
9. **状态可纠错**：图的状态是对外部世界的承诺；承诺失效时有留痕的修复路径
   （reopen/archive/supersede/release），图能自愈，但从不静默改写历史。

## Pilot 检查单

- [ ] 空目录 `gb init` → 产物齐（.board/agents/AGENTS.md/opencode.json）
- [ ] gb 对话先落 charter，再长角色——角色文件 Background 槽含项目背景
- [ ] pull 只回卡面（summary+anchor+增量）；全文走 gb_status，无重复灌注
- [ ] 误认领用 gb_release 放回 pending，锚点保留
- [ ] opencode 切 gb 角色，对话长出 2+ 角色、文法、根节点
- [ ] 新角色会话 pull 到的内容里无 gb 对话残留（上下文洁净验证）
- [ ] 工作角色确认看不到 gba_* 工具
- [ ] 真实任务走完一轮（含并行分支 + review 查询聚合）
- [ ] review fail 触发自动返工；budget 耗尽降级 proposed
- [ ] 中途 announce 约束，下个 pull 收到；`gb export` 快照全图

## 测试

```bash
python3 -m pytest tests/ -q   # 170 tests：竞态认领/批内定序/裁决矩阵/文法检查
                              # （swap/闭环/自动声明）/query/split/委托执行
                              # （delegate/收割/reactivate）/cancel/hold/TTL/
                              # schema 迁移/release 接管/角色生成与更新/治理工具/
                              # init 脚手架与 git 矩阵/e2e 双情景/MCP 层/泛用性守卫
                              # 三平面：priority 调度（继承/排序/重排/hold-release
                              # 保持）、注入（受众匹配/message-anchor 分离/note owner
                              # 守卫/自助 release/审计无损/陈旧公告）、修复（reopen/
                              # archive 原子子树/restore/supersede）
                              # 节点一等公民：summary（显式/兜底/修复/卡面渲染）、
                              # charter（烙进角色 Background+contract）、pull 薄注入
                              # （只 summary，无全文 spec/contract/facts）
                              # 交互卫生：successors/outputs/children 走 list（spec 内
                              # `;` 不截断）、gb_fact 只读开放、status 投递/检视语义、
                              # 承诺=工具面（INSTRUCTIONS/模板无漂移）、`;` 回归 e2e
                              # + e2e 换机事故剧本
```
