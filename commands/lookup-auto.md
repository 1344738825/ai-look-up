---
description: 启动或管理 AI 抬头的自我推进任务表、后台命令与关键日志 Monitor
argument-hint: "[status | init <目标与阶段> | run <命令> | monitor <日志路径> | tasks | pause | resume | stop]"
---

管理「AI 抬头」v0.11 的**自我推进引擎**（阶段任务表 DAG + 后台命令执行器 + 关键日志 Monitor + Stop 自动续推）。$ARGUMENTS

核心脚本位于 `${CLAUDE_PLUGIN_ROOT}/hooks/lookup_runner.py`，与钩子共用 `%TEMP%/zcode-ai-look-up/`（可通过 `LOOKUP_STATE_DIR` 覆盖）。不传 `--session` 时自动探测当前最近活跃的会话 ID。

按用户意图执行以下操作之一：

### 1. 创建自我推进任务表（`init`）
把用户的长任务拆成明确的阶段（支持 `depends_on`、`command`、`done_when`、`max_retries`、`require_confirm`）：

```bash
python "${CLAUDE_PLUGIN_ROOT}/hooks/lookup_runner.py" plan init \
  --goal "<总目标>" \
  --stages '[
    {"id":"preflight","name":"环境与输入自检","done_when":"检查通过"},
    {"id":"execute","name":"执行核心步骤","depends_on":["preflight"],"done_when":"产物生成且非空"},
    {"id":"verify","name":"自动验证与收尾","depends_on":["execute"],"done_when":"测试全绿"}
  ]'
```

创建后，每完成一个阶段用 `plan advance` 更新状态；若提前尝试结束回复，`Stop` 钩子会自动把下一就绪阶段推进给你（单回合上限 `auto_max_continues`，空跑/连败时自动刹车停机）。

### 2. 更新阶段状态（`advance`）
```bash
python "${CLAUDE_PLUGIN_ROOT}/hooks/lookup_runner.py" plan advance --stage <阶段ID> --status completed --note "<简短验收结果>"
# 失败或阻塞时：
python "${CLAUDE_PLUGIN_ROOT}/hooks/lookup_runner.py" plan advance --stage <阶段ID> --status failed --note "<根因>"
python "${CLAUDE_PLUGIN_ROOT}/hooks/lookup_runner.py" plan advance --stage <阶段ID> --status blocked --note "<需要用户决定的卡点>"
```

### 3. 后台运行耗时命令（`run`，不阻塞对话）
```bash
python "${CLAUDE_PLUGIN_ROOT}/hooks/lookup_runner.py" run \
  --stage <阶段ID> \
  --cmd "<耗时命令>" \
  --timeout 7200
```
命令退出或日志命中 `^\[STAGE\]|^\[ERROR\]|^\[WARN\]`（自动忽略进度条）时，会投递事件到 `events/`，在下一次钩子事件或 `Stop` 时自动注入当前会话，无需 `sleep` 轮询。

### 4. 监听已有日志文件（`monitor`）
```bash
python "${CLAUDE_PLUGIN_ROOT}/hooks/lookup_runner.py" monitor \
  --log "<日志路径>" \
  --stage <阶段ID> \
  --include "^\[STAGE\]|^\[ERROR\]|^\[WARN\]" \
  --stop-pattern "^\[STAGE\].*_DONE"
```
自带空闲超时（`auto_monitor_idle_sec`，默认 300s）和最大事件上限（`auto_monitor_max_events`，默认 100），不会常驻泄漏。

### 5. 查看状态 / 暂停 / 恢复 / 一键全停
```bash
python "${CLAUDE_PLUGIN_ROOT}/hooks/lookup_runner.py" plan status
python "${CLAUDE_PLUGIN_ROOT}/hooks/lookup_runner.py" tasks
python "${CLAUDE_PLUGIN_ROOT}/hooks/lookup_runner.py" plan pause
python "${CLAUDE_PLUGIN_ROOT}/hooks/lookup_runner.py" plan resume
python "${CLAUDE_PLUGIN_ROOT}/hooks/lookup_runner.py" stop --stop-plan
```

安全边界：
- 遇到 `require_confirm: true`、`blocked`、单阶段失败达到 `auto_max_stage_retries`、或 AI 抬头触发空跑末档/失败循环时，自我推进会自动停下来交还给用户。
- 随时可执行 `stop --stop-plan` 终止该会话的全部后台进程与 Monitor，并保留日志与已生成产物。
