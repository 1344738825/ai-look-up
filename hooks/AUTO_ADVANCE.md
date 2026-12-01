# 自我推进引擎：阶段任务表 + 后台执行器 + 事件 Monitor（v0.11）

本文档是**协议契约**。实现分三部分：独立执行器/监听器（`hooks/lookup_runner.py`）、钩子端事件消费与自动续推（`hooks/lookup_hook.py` 与 `index.js`）、用户斜杠命令（`commands/lookup-auto.md`）。
改协议先改这里。

## 设计原则

AI 抬头此前只有**刹车**（空跑检测、失败循环、坑位拦截、轮次里程碑），v0.11 补上**油门（自我推进）**，且**刹车天然高于油门**：

- **零侵入默认**：`auto_advance` 默认开启，但**仅当当前会话存在活跃任务表或待消费事件时生效**；普通对话零开销、零干扰。
- **事件驱动替代轮询**：后台长命令与日志 Monitor 通过原子事件文件唤醒主会话，避免 AI 反复 `sleep` / 读文件烧上下文。
- **确定性 DAG 状态机**：阶段进度落盘，不依赖脆弱的对话记忆，上下文压缩也不丢进度。
- **安全护栏与刹车联动**：
  - 单用户回合内连续自动续推受 `auto_max_continues`（默认 8）硬上限约束，绝不无限循环；
  - 单阶段重试受 `auto_max_stage_retries`（默认 2）约束，超限立即停机问用户；
  - 若 AI 抬头自身检测到空跑末档（`reminders >= escalate_after_reminders`）或当前处于失败循环（`fail_streak >= fail_streak_threshold`），**刹车立即覆盖油门**，暂停自动推进并要求向用户汇报卡点；
  - 随时可停：`lookup_runner.py stop` 终止该会话全部后台子进程与 Monitor，保留日志与产物。

## 目录布局

全部落在 `state_dir()`（默认 `%TEMP%/zcode-ai-look-up/`，支持 `LOOKUP_STATE_DIR` 覆盖）之下，与第三通道 `review/` 并列：

```text
<state_dir>/
  plans/
    plan_<session_id>.json          阶段任务表（DAG 状态机）
  events/
    evt_<event_id>.json             后台任务完成 / Monitor 命中关键行（原子写，钩子取回后删）
  tasks/
    <session_id>/
      task_<task_id>.json           后台进程 / Monitor 注册表（含 PID、状态、日志路径）
      task_<task_id>.log            stdout + stderr 合并日志
```

## 阶段任务表 schema（`plans/plan_<sid>.json`）

```jsonc
{
  "v": 1,
  "session_id": "sess-1",
  "goal": "重构并验证模块",
  "status": "active",               // active | paused | stopped | completed
  "created_at": 1791221136.9,
  "updated_at": 1791221200.0,
  "stages": [
    {
      "id": "preflight",
      "name": "环境自检",
      "status": "completed",        // pending | in_progress | completed | failed | blocked
      "depends_on": [],
      "command": "",                // 可选：推荐命令
      "done_when": "自检通过",       // 可选：验收标准
      "max_retries": 2,             // 可选：缺省回退 spec.auto_max_stage_retries
      "retries": 0,
      "require_confirm": false,     // 为 true 时推进前停下向用户确认
      "note": ""
    }
  ]
}
```

### 就绪阶段（Ready Stage）判定规则

按 `stages` 定义顺序扫描：
1. 若存在 `status == "blocked"` 的阶段 → 停止推进并汇报阻塞原因；
2. 若存在 `status == "failed"` 且 `retries >= max_retries` 的阶段 → 停止推进并汇报重试耗尽；
3. 寻找第一个可推进阶段：
   - `status == "in_progress"`，或
   - `status == "pending"` 且全部 `depends_on` 均已 `completed`，或
   - `status == "failed"` 且 `retries < max_retries` 且全部 `depends_on` 均已 `completed`；
4. 若找到的阶段 `require_confirm == true` → 停止自动续推，停下请求用户确认；
5. 若所有阶段均已 `completed` → 任务表视为完成，正常结束回复汇总产物。

## 事件信封 schema（`events/evt_<id>.json`）

由 `lookup_runner.py` 以 `.tmp` + `os.replace` 原子写入，钩子消费后删除：

```jsonc
{
  "v": 1,
  "event_id": "task123-exit",
  "session_id": "sess-1",
  "kind": "task_done",              // task_done | task_failed | monitor_match | monitor_idle | monitor_cap
  "task_id": "t_ab12cd",
  "stage": "build",                 // 可选：绑定的阶段 ID
  "exit_code": 0,                   // 仅 task_done / task_failed
  "line": "[STAGE] BUILD_DONE",     // 仅 monitor_match
  "log_path": ".../task_t_ab12cd.log",
  "summary": "后台任务 build 完成 (exit=0)",
  "created_at": 1791221205.2
}
```

## 钩子端行为（Python 与 JS 双端一致）

1. **事件消费（`PostToolUse` / `PostToolUseFailure` / `tools/result` / `Stop` / `turn/end`）**：
   - 扫 `events/evt_*.json`；跳过 `session_id` 不属于本会话的文件（不动别人家的事件）；
   - 校验 TTL：`now - created_at > auto_event_ttl_sec`（默认 900s）直接删文件不注入；
   - 合法事件按 `created_at` 升序拼装为 `⚡ 【AI 抬头 · 自我推进事件】` 注入上下文并删除文件；
   - **不提前 return**，不影响原有 `tool_calls` 计数和空跑检测。
2. **回合开始（`UserPromptSubmit` / `user/message`）**：
   - 重置 `auto_continues = 0`（新用户指令刷新本回合续推配额）；
   - 若存在 `status == "active"` 的任务表，附带注入一行进度锚点（`🚀 【AI 抬头 · 自我推进】当前计划 ...`），防止上下文压缩遗忘计划。
3. **自动续推（`Stop` / `turn/end`）**：
   - 仅当 `cfg.enabled && cfg.auto_advance` 时进入；
   - **刹车优先**：若本回合 `reminders >= escalate_after_reminders` 或 `fail_streak >= fail_streak_threshold`，暂停自动续推（不阻断停止，让 AI 向用户汇报卡点）；
   - 若 `auto_continues >= auto_max_continues` → 不再自动续推，放行停止让 AI 阶段性汇报；
   - 满足推进条件（有未消费事件，或存在可推进的就绪阶段且非 `require_confirm` / 非 `blocked` / 未超重试上限）时：
     - `auto_continues += 1`；
     - Python `Stop` 返回 `{"decision": "block", "reason": ...}`（WorkBuddy 适配层自动补 `additionalContext`）；
     - JS `turn/end` 通过 `deliver(agent, ctx, text)` 注入下一阶段推进指令。

## 跨宿主说明

| 宿主 | 后台执行与 Monitor | 中途事件注入 | 回合结束自动续推 |
|---|---|---|---|
| ZCode (Python hook) | `lookup_runner.py` | `PostToolUse` / `PostToolUseFailure` | `Stop` (`decision: "block"`) |
| WorkBuddy / CodeBuddy CLI | `lookup_runner.py` | 同上（经 `lookup_wb_adapter.py`） | `Stop`（`block` + `additionalContext` 双通道） |
| DeepSeek Harness (JS bundle) | `lookup_runner.py`（共用目录协议） | `tools/result` → `agent.inject()` | `turn/end` → `agent.inject()` |
