# AI 抬头 (ai-look-up)

[![ci](https://github.com/1344738825/ai-look-up/actions/workflows/ci.yml/badge.svg)](https://github.com/1344738825/ai-look-up/actions/workflows/ci.yml)

会话钩子。观察 AI 在长任务中的行为节奏,在它原地打转时注入一次结构化自审提示;附带失败教训账本、宿主外审查通道,以及可选的任务自推进。

宿主支持:ZCode(原生)、DeepSeek Harness(cordis bundle,纯 JS)、WorkBuddy / CodeBuddy CLI(Python 适配层)。Claude Code、OpenCode、Gemini CLI 为实验性适配,见 [`adapters/README.md`](adapters/README.md)。

## 问题

长任务里最常见的浪费不是答错,是空跑:同一个探针脚本改个序号反复跑(`_peek2.py`、`_peek3.py`、`_peek4.py`),失败的命令原样重试,一两个小时里一次文件都没改。这些行为的共同点是**单位时间内没有产生新信息**,而会话仍在推进——模型不会主动停下来质疑自己的方法。

本项目的判据全部落在行为层,可统计、不依赖模型自省。命中后通过 `additionalContext`(ZCode / Claude Code / WorkBuddy)或 `agent.inject()`(dsh)注入一段清单:对照最初目标 → 检查最近几步是否带来新信息 → 一句话决定继续、换方法,还是汇报。

## 设计边界

明确不做什么,比列出做了什么更有用:

- **不阻断常规工具调用。** 唯一致命动作是 `PreToolUse` 的坑位硬拦截(`decision: "block"`),且可关(`lesson_guard`)。
- **不改用户文件、不重启会话、不改模型路由。** 写入只发生在会话状态目录。
- **不要求模型配合。** 判定全在钩子侧完成,模型只负责收到提示后决策。模型可以无视提示,代价是被计入升级阶梯。
- **默认不产生 LLM 费用。** 审查者与第三通道均需显式配置 key 才启用,详见「审查通道」。
- **事件驱动钩子看不到「零工具调用的纯生成损坏/静默挂起」。** 当模型在单个 turn 内流式输出损坏文本、未产生任何工具调用即被宿主取消(`cancelled`)并陷入无事件静默时,插件没有触发点(详见 Issue #1);此类生成侧故障只能由宿主提供 turn 级 heartbeat / cancel 钩子解决。但若损坏发生在反复 `Write`/`Edit` 覆写同一文件的循环里,已由判据 #7「高频重写」兜底捕获。

## 安装

**方式一:插件市场(ZCode / DeepSeek Harness)**

克隆或解压本仓库,在客户端打开 **插件市场 → 添加 → 添加插件市场**,选择仓库根目录(即 `marketplace.json` 所在),然后在 **个人 → ai-look-up-market** 中安装「AI 抬头」。

**方式二:Git 仓库直装(DeepSeek Harness)**

插件页支持粘贴 Git 地址安装。本仓库同时是一个 **cordis bundle**(`package.json` 声明 `dsh.bundle.patch`),以 Host 插件形式加载,通过 `tools/result` / `session/event` 观察节奏,经 `agent.inject()` 注入,不需 Python。

**方式三:WorkBuddy / CodeBuddy CLI(手动配 hooks)**

两个客户端读不同配置目录,写错位置不会报错,也永远不会触发:

| 客户端 | 配置文件 |
|---|---|
| WorkBuddy 桌面端 | `~/.workbuddy/settings.json` |
| CodeBuddy CLI | `~/.codebuddy/settings.json` |

在 `hooks` 键下注册 5 个事件,命令统一指向 `adapters/workbuddy/lookup_wb_adapter.py`;shim 按 stdin 的 `hook_event_name` 判定动作。

一条命令完成(探测 python 绝对路径、合并写入、跑自检):

```bash
python adapters/workbuddy/install.py            # 自动识别已装客户端;可 --client workbuddy|codebuddy、--all、--dry-run
```

也可按 [`adapters/workbuddy/README.md`](adapters/workbuddy/README.md) 手改。该文件另记了两个 Windows 坑:路径必须用正斜杠,python 必须写绝对路径。

**运行要求:** ZCode 方式需系统有 `python`(3.8+);可执行名不同则改 `hooks/hooks.json` 中 5 处 `python`。WorkBuddy 方式相同——钩子经 `bash -c` 执行,建议直接写绝对路径。dsh 方式无此要求(纯 JS)。

## 工作机制

### 钩子与动作

注册 5 个事件,均不修改工具调用本身(唯一例外是下表的 `PreToolUse`):

| 事件 | 动作 | 职责 |
|---|---|---|
| `UserPromptSubmit` | `prompt` | 开启新回合:重置节奏计数与时钟间隔;轮次里程碑到点注入全局重规划 |
| `PreToolUse` | `pre-use` | 执行前对照教训账本:原样重犯或同模式累计踩坑达阈值即硬拦截,首次仅软预警 |
| `PostToolUse` | `post-use` | 记录调用、评估空跑特征、消费自推进事件 |
| `PostToolUseFailure` | `post-fail` | 累计连败、识别盲目重试、登记坑位 |
| `Stop` | `stop` | 长期零产出时请求一次继续以强制复盘(自限 2 次);回合结束时自动续推下一阶段 |

阈值唯一事实源是仓库根 `spec.json`。下表数值均为其默认值,改行为请改该文件,不要分别改两端代码。

### 空跑判据

任一命中即提醒(带冷却,防刷屏):

| # | 判据 | 定义 | 阈值 |
|---|---|---|---|
| 1 | 原样重复 | 最近 5 条 Bash 命令中 3 条参数级完全相同 | `repeat_window=5`,`repeat_cmd_count=3` |
| 2 | 归一化重复 | 同上窗口内 3 条归一化后相同。归一化抹掉文件名序号,故 `python _peek2.py` 与 `python _peek3.py` 视为同一探针 | 同上 |
| 3 | 超长零产出 | 本段持续 ≥25 分钟,自上次提醒以来 ≥15 次调用,期间无任何文件修改 | `long_run_minutes=25`,`long_run_min_calls=15` |
| 4 | 调用密集零产出 | 自上次提醒以来 30 次调用内无文件修改 | `call_nudge_interval=30` |
| 5 | 失败循环 | 工具连续失败 3 次 | `fail_streak_threshold=3` |
| 6 | 折返编辑 | 文件内容改回此前见过的状态(内容指纹比对,窗口 5) | `foldback_window=5` |
| 7 | 高频重写 | 同一文件在短窗口内被连续覆写/编辑达阈值(抓输出损坏反复重写等指纹不重复的局部打转) | `rewrite_churn_window_sec=300`,`rewrite_churn_count=6` |

冷却:常规 300 秒,失败类 180 秒。单会话提醒上限 12 条(`max_reminders`)。

第 3 条的"本段"指上次提醒至今的区间,不是会话全程——避免一次长跑把后续所有判定都染红。

### 升级阶梯

同一会话累计 3 次提醒(`escalate_after_reminders`)后仍未改善,后续提醒加重语气,直接要求放弃当前方法并向用户汇报卡点。

这条阈值同时是自推进引擎的刹车信号:达到即停止自动推进。刹车与油门共用同一组计数,不设第二套判据。

### 定期保养:轮次与步数里程碑

上述判据都是"看到故障才提醒"。健康地钻牛角尖——每步都有新信息、命令各异、偶尔改文件——永远不会命中,而局部最优正是这样温水煮出来的。

里程碑反其道而行:**不看行为好坏,到点强制抬头**。两计数器共用复位点,任一到达即触发:

- **回合里程碑**:连续 8 个工作回合(`round_replan_rounds`)未做全局重规划,新回合开始时注入;另设 10 次调用下限(`round_replan_min_calls`),纯寒暄轮次不推进计数。
- **步数里程碑**:每 80 次工具调用(`step_replan_calls`)无条件触发,单个 prompt 的马拉松任务同样会被强制抬头。

提醒内容是一份全局重规划清单:跳出当前子问题、回到最初目标盘点进展、列 2~3 条备选路线、说明依据或换路线/汇报。

里程碑有意不走统一发火口——它属于定期保养,不是故障信号:不计入升级阶梯、不占提醒配额、无时间冷却、不参与有效性结算。

### 审查通道

三种审查,成本与可信度递增:

**独立审查者。** 空跑提醒触发时,用独立上下文调一次 LLM,材料为原始任务描述、最近 N 次调用摘要、运行统计,与主代理完全隔离,输出严格 JSON(`on-track` / `drifting` / `stuck` + 依据 + 建议)。dsh 端默认开启(复用会话 `llm` 服务与主代理同款路由,异步不阻塞);ZCode / WorkBuddy 端默认关闭,配 `llm_api_key` 后启用(直调 OpenAI 兼容接口,默认 DeepSeek)。

**目标漂移巡检。** 每 30 次调用(`drift_check_calls`,冷却 900 秒),审查者以漂移专项提示词对照最初任务复查方向;判定 `drifting` / `stuck` 时注入收束建议,`on-track` 保持静默。长上下文任务的隐性失败是子任务喧宾夺主:最初为核验某个决定而查的资料,做着做着变成了独立目标。

**第三通道(出宿主审查)。** 前两者仍在钩子/宿主这一侧完成,主代理理论上能影响它。第三通道把审查整体搬出宿主:钩子在升级阶梯末档只写一张请求单就返回;一个常驻独立进程(自带 key)轮询请求单、读材料、调审查者、写回结论;钩子在下次事件中捎带注入。主代理全程不在链路上——不知道审查发生过,也没有环节能改写提示词、不发起、或丢弃结果。

结论回注前过三道闸:场景指纹(用户换过指令则作废)、时效(默认 15 分钟)、步数(默认 60 步内)。不过闸只删文件不注入,避免用几十步前针对旧目标的判定误导当前决策。默认关闭(`deliverReview` / `deliver_review`),因为它花的是用户自己的 API 额度。

**降级规则:** 审查失败、超时、未配 key,一律回退到静态自查清单。审查不可用不改变插件的可用性,只降低提醒的信息量。

### 教训登记簿与执行前拦截

失败循环触发时,把失败命令的归一化模式与最后一次原样命令登记为"坑位",按被踩次数排序。每个新回合开始时把 Top 3 坑位注入对话——教训不再依赖对话记忆,上下文压缩带不走。

坑位带 TTL(默认 7 天,`lessons_ttl_days`),注入与落盘双向过滤,超期未被再踩即淘汰;设 `0` 关闭淘汰。

执行前(`PreToolUse` / dsh `ctx.tools.guard()`)对照账本:

| 情形 | 动作 |
|---|---|
| 与上次失败循环的原样命令完全相同 | 硬拦截 `decision: "block"` |
| 同一归一化模式累计踩坑 ≥2 次(`lesson_guard_hits`) | 硬拦截 |
| 归一化模式命中但已改参数/脚本序号,且未达阈值 | 仅软预警 |

配套两条收敛规则:

- **编辑解锁**——命中坑位后若期间发生过文件修改(`edits > edits_at`),判为"修复后验证",硬拦截降级为软预警。改完代码去验证,不会被自己之前的坑挡住。
- **成功消坑**——命令跑通即按归一化模式扣减一次 `hits` 并清掉原样命令,扣到 0 移出账本。坑位不再只进不出地占满注入名额。

**夹心式失败**识别 `失败 → 只读 → 失败 → 只读 → 失败`。这类原地盲试每次都被只读成功清零连败计数,纯连败逻辑永远抓不到;现按"同一归一化命令在无文件修改期间的累计失败 + 穿插只读段数"独立计数,穿插 ≥2 段且同命令失败达阈值即触发(只穿插 1 段仍按原语义放行)。

**只读工具原地打转**:`Grep` / `Glob` / `WebFetch` 与带行号范围的 `Read` 进入重复窗口,同 pattern 三连即提醒;裸 `Read`(只给路径)不参与,避免把正常翻文件判成空转。

审查材料另有两项:任务描述改为**双层目标**(最初实质任务不被"继续/好的"冲掉,换任务时并列展示当前指令);失败段行尾附**错误首行摘要**(80 字),审查者不必再猜根因。

### 自我推进引擎

此前只有刹车,v0.11 补上油门,且**刹车永远高于油门**。三部分组成:零依赖执行器 `hooks/lookup_runner.py`、钩子端事件消费与续推(`hooks/lookup_hook.py` / `index.js`)、斜杠命令 `/lookup-auto`。协议契约见 [`hooks/AUTO_ADVANCE.md`](hooks/AUTO_ADVANCE.md),改协议先改那里。

**阶段任务表。** `plans/plan_<sid>.json`,带 `depends_on` / `done_when` / `max_retries` / `require_confirm` 的持久化 DAG 状态机。进度落盘,不依赖对话记忆,上下文压缩不丢。

**后台命令与日志 Monitor。** `lookup_runner.py run` 让耗时命令脱离对话运行;`monitor` 用正则 `^\[STAGE\]|^\[ERROR\]|^\[WARN\]` 盯日志(自动屏蔽进度条),命中或进程退出时原子投递事件到 `events/evt_*.json`。这一步替掉的是 AI 反复 `sleep` 加读文件的轮询,那是上下文消耗的主要来源。

**事件消费与自动续推。** 钩子在工具调用中途与回合结束时消费本会话事件(带会话隔离与 TTL);只要仍有未消费事件或就绪阶段,就自动推进下一步。

**护栏,** 全部可配:

| 参数 | 默认 | 作用 |
|---|---|---|
| `auto_max_continues` | 8 | 单用户回合内自动续推次数硬上限 |
| `auto_max_stage_retries` | 2 | 单阶段自动重试上限,超限停机问用户 |
| `auto_event_ttl_sec` | 900 | 事件文件有效期,过期丢弃 |
| `auto_monitor_idle_sec` | 300 | Monitor 无匹配行自动停止 |
| `auto_monitor_max_events` | 100 | 单次 Monitor 推送事件上限 |

**刹车覆盖油门的四个条件**——满足任一即停止自动续推,交还用户:空跑末档(`reminders >= escalate_after_reminders`)、失败循环(`fail_streak >= fail_streak_threshold`)、单阶段超重试、阶段标记 `blocked` 或 `require_confirm`。

普通对话(无任务表、无事件)零开销、零干扰:钩子读到这两个都不存在就直接返回。

### 反馈闭环

**用户可见呈报。** `additionalContext` 只进 AI 上下文,用户在界面上看不见——"插件到底触发没有"无从感知。每条提醒末尾附一条呈报指令,要求 AI 在下一次可见回复开头用一行简报「AI 抬头提醒了我:<原因>,我接下来:<动作>」。钩子输出信封同时附 `systemMessage`,Claude Code / WorkBuddy 类宿主直接显示;ZCode 当前解析但不渲染(已对照运行器源码确认),其可见性由文案里的呈报指令承担。时钟锚点与坑位登记属常规注入,不附呈报,避免每回合刷屏。开关 `show_to_user`。

**提醒有效性自适应。** 每条提醒发出 10 次调用后结算:期间是否出现文件修改、失败是否停止、命令模式是否变化。按各类提醒的历史有效率调整冷却——有效率 <0.3 冷却翻倍(上限 4 倍),>0.7 缩至 0.75(下限 60 秒),前 5 次为预热期不调整。dsh 端统计随宿主进程存续,ZCode 端持久化到 `adaptive.json`。

**时钟锚点。** 模型估不准自己的耗时,预估值几乎总是偏低。空闲期间钩子注入真实本地时间与本段已耗时长,要求涉及耗时预估与汇报时以真实时钟为准;所有提醒文案也带当前时间与开始时间作锚点。间隔从 5 分钟起步逐次倍增(5→10→20→40,封顶 60),新回合重置:开局最密,稳定后最省。值由插件现算,不来自模型。

### 状态、并发与失效

状态目录 `%TEMP%/zcode-ai-look-up/`,每会话一个 `<session_id>.json`;可用 `LOOKUP_STATE_DIR` 覆盖。第三通道的 `review/`、自推进的 `plans/` 与 `events/` 都在同一目录下。

钩子是短命进程,多个会话事件可能并发落到同一状态文件。早期实现是「读-改-写」无保护,20 个并发事件实测只保住 7~9 条记录,其余被整体覆盖。现在整段「读 → 处理 → 写」外加跨进程文件锁,并处理了两个平台细节:释放锁必须先关闭句柄再删除(Windows 上句柄未关会静默删除失败),接管失效锁用原子 rename 而非直接删除(直接删会误删刚被抢到的新锁)。

失效设计遵循同一原则——**宁可漏计,不卡会话**:

| 失效点 | 行为 |
|---|---|
| 钩子抛异常 | 不阻塞会话,仅写宿主日志 |
| 锁等待超时(默认 2 秒) | 放行,本次不计数 |
| 审查者不可用 | 回退静态自查清单 |
| 事件过期 | 丢弃,不注入 |
| 状态文件损坏 | 按新会话重建 |

## 斜杠命令

| 命令 | 用途 |
|---|---|
| `/lookup-review` | 手动触发一次完整自审(不依赖任何脚本路径) |
| `/lookup-status` | 查看当前会话的监控统计与判定 |
| `/lookup-config` | 查看 / 修改阈值配置 |
| `/lookup-watch` | 管理第三通道的独立 watcher(启动 / 停止 / 状态) |
| `/lookup-auto` | 管理自推进任务表、后台命令与日志 Monitor(创建 / 推进 / 查看 / 停止) |

## 配置

优先级:内置默认 ← `~/.zcode/ai-look-up.json` ← `<项目>/.zcode/ai-look-up.json` ← 环境变量 `LOOKUP_<参数名大写>`。

```jsonc
// <项目>/.zcode/ai-look-up.json —— 更激进地提醒
{
  "call_nudge_interval": 15,
  "cooldown_sec": 120,
  "long_run_minutes": 10,
  "stop_check": true
}
```

全部参数与释义见 `/lookup-config`;数值默认见 `spec.json`。

## 宿主差异

三端共用同一套检测逻辑(阈值来自 `spec.json`,由 `test/golden_check.py` 与 `test/golden.mjs` 双端金标测试钉住),但加载机制与配置面不同,**按宿主要求区分配置**:

| 能力 | ZCode (Python hook) | DeepSeek Harness (JS bundle) | WorkBuddy / CodeBuddy CLI (Python hook) |
|---|---|---|---|
| 接入落点 | 插件自带 `hooks/hooks.json` | `package.json` 的 `dsh.bundle.patch` | `~/.codebuddy/settings.json` 的 `hooks`,经 `adapters/workbuddy/` shim |
| 触发检测 | ✅ | ✅ | ✅ |
| 失败事件来源 | 原生 `PostToolUseFailure` | 原生 | 原生 `PostToolUseFailure` |
| 本地时钟锚点 | ✅ | ✅ | ✅ |
| 独立审查者 | 需 `llm_api_key`(默认关) | 复用会话 `llm` 服务(默认开) | 需 `llm_api_key`(默认关),同 ZCode |
| 第三通道 | ✅ `hooks/lookup_watcher.py`(需显式开 `deliver_review`) | ✅ 同一套目录协议,watcher 复用同一脚本 | ✅ 同 ZCode |
| 配置键命名 | `snake_case` | `camelCase`(由 `KEY_MAP` 翻译) | `snake_case` |
| `llm_api_base` / `llm_model` / `llm_timeout_sec` | ✅ 生效 | ❌ 不读取,模型跟随会话 | ✅ 生效 |
| 状态持久化 | 落盘(带跨进程锁) | 内存,宿主重启即丢;第三通道请求/结论仍落盘 | 落盘(带跨进程锁) |

> ⚠️ `llm_api_key` / `llm_api_base` / `llm_model` / `llm_timeout_sec` 只在 Python 端(ZCode / WorkBuddy)被读取;dsh 用户配置它们不生效,也不报错。
>
> ⚠️ WorkBuddy 对 Stop 钩子的 `{"decision":"block"}` 仍识别但已标 deprecated;shim 会同时补一份 `hookSpecificOutput.additionalContext`,双通道保底。

## 规格与测试

- **`spec.json`** —— 双端共享的行为规格(阈值、窗口、冷却、解释器清单),唯一事实源。两端启动时读取以覆盖内建默认值,缺文件时回退内建值。**改行为改这里。**
- **`test/golden_cases.json`** —— 双端金标用例(归一化签名 + 会话回放触发序列)。`golden_check.py`(Python)与 `golden.mjs`(JS)各跑一遍,任一端漂移即红。
- **`test/channel_check.py`** —— 第三通道端到端。
- **`test/auto_advance_check.py`** —— 自推进引擎端到端。
- **`test/revert_verify.py`** —— 反向验证:把每条修复改回缺陷形态,确认对应测试确实变红。用来证明防线不是装饰性的;当前 28 条全部可证伪。
- **`adapters/`** —— 其他钩子型宿主的 shim。适配层只做事件映射与 payload 归一,不复制逻辑。

CI 双 OS 矩阵(Ubuntu + Windows)跑上述全部用例。

## 状态与调试

```bash
python <插件目录>/hooks/lookup_hook.py status
python <插件目录>/hooks/lookup_hook.py reset
```

第三通道投递区在同目录 `review/`:`req_*.json` 待处理请求单,`res_*.json` 待取回结论,`watcher.log` 运行日志。

```bash
python <插件目录>/hooks/lookup_watcher.py --status
python <插件目录>/hooks/lookup_watcher.py --stop
```

## 排错

| 现象 | 先查 |
|---|---|
| 提醒从未出现 | 设置 → 插件 确认已启用、钩子可运行;用上面的 `status` 手动跑一次 |
| 钩子输出校验失败 | 当前版本信封格式有差异,按日志提示调整 `lookup_hook.py` 的 `post_use_output` / `stop_output` 返回结构 |
| Python 找不到 | `hooks/hooks.json` 里 5 处 `python` 换成绝对路径 |
| WorkBuddy 不触发 | 配置写到了 `~/.workbuddy/` 还是 `~/.codebuddy/`,两者不通用 |

钩子失败不影响会话,只记录在宿主日志。

## 版本演进

| 版本 | 主题 |
|---|---|
| v0.4 | 独立审查者:分离上下文,把自查升级为他审 |
| v0.5 | 目标漂移巡检、折返编辑检测、提醒有效性自适应、教训登记簿 |
| v0.7 | 第三通道(宿主外审查)、跨进程状态锁 |
| v0.9 | 轮次/步数里程碑强制重规划、用户可见呈报、坑位执行前拦截 |
| v0.10 | 账本闭环(编辑解锁 / 成功消坑)、夹心失败、只读空转、双层目标 |
| v0.11 | 自我推进引擎:阶段 DAG、后台执行器与日志 Monitor、事件驱动续推 |
| v0.11.1 | 同文件短窗口高频重写检测(`rewrite-churn`,补齐 Issue #1 损坏重写漏检)、补明单 turn 零工具静默宿主边界、CI Actions 升级至 v7 (Node 24) |

## 致谢

本项目为原创实现,思路受以下社区项目启发:

- [disler/claude-code-hooks-mastery](https://github.com/disler/claude-code-hooks-mastery) —— 钩子生命周期与 Stop 钩子强制复盘模式;
- [Princeu3/agent-loop-detector](https://github.com/Princeu3/agent-loop-detector) —— 工具调用哈希比对检测循环,本项目的"原样重复"触发器借鉴了参数级比对的思路;
- [How I Built a Watchdog That Stops My AI Coding Agent From Looping Forever](https://dev.to/yureki_lab/how-i-built-a-watchdog-that-stops-my-ai-coding-agent-from-looping-forever-61h) —— 检测 + 逐级升级策略。

与这些方案的差异:本项目在运行中途(`PostToolUse`)分析行为节奏,用 `additionalContext` 轻量注入提醒,不打断也不重启;并增加了按文件名序号归一化的变体检测。
