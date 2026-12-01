#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自我推进引擎（v0.11）端到端测试：
  1) DAG 阶段任务表（init / depends_on / advance / retries / blocked / require_confirm）
  2) 后台命令监督器（supervise_command：日志落盘、关键行匹配、进度条过滤、完成/失败事件）
  3) 独立日志 Monitor（idle_sec 自动停机、max_events 封顶、stop_pattern、过滤 exclude）
  4) 后台进程启动与一键停止（detached run + tasks + stop 进程树终止）
  5) 钩子集成（PostToolUse/Prompt 事件消费 + 会话隔离 + TTL 过期 + Stop 自动续推
     + auto_max_continues 上限 + 刹车优先于油门 + WorkBuddy adapter Stop 双通道透传）

Run: python test/auto_advance_check.py
"""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
STATE_DIR = tempfile.mkdtemp(prefix="lookup-auto-test-")
os.environ["LOOKUP_STATE_DIR"] = STATE_DIR


def _load(name, relpath):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, relpath))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


sys.argv = ["auto-test"]
lk = _load("lk", os.path.join("hooks", "lookup_hook.py"))
rn = _load("rn", os.path.join("hooks", "lookup_runner.py"))

fails = 0


def check(name, ok, detail=""):
    global fails
    if not ok:
        fails += 1
        print("FAIL  %s %s" % (name, detail))
    else:
        print("PASS  %s" % name)


try:
    # ── 1) DAG 任务表：依赖解锁、重试上限、阻塞、确认门禁、完成收敛 ───────────
    sid = "sess-dag"
    plan = rn.init_plan(sid, "重构模块并验证", [
        {"id": "s1", "name": "自检", "done_when": "环境 OK"},
        {"id": "s2", "name": "执行", "depends_on": ["s1"], "max_retries": 2},
        {"id": "s3", "name": "发布", "depends_on": ["s2"], "require_confirm": True},
    ])
    act, stg, _ = rn.evaluate_plan(plan)
    check("DAG 初始就绪阶段为 s1", act == "advance" and stg["id"] == "s1", "got %s %s" % (act, stg))

    rn.advance_stage(sid, "s1", "completed", note="ok")
    plan = rn.load_plan(sid)
    act, stg, _ = rn.evaluate_plan(plan)
    check("s1 完成后解锁 s2", act == "advance" and stg["id"] == "s2", "got %s %s" % (act, stg))

    # s2 失败 1 次（1 < 2）：仍允许重试推进
    rn.advance_stage(sid, "s2", "failed", note="第一次超时")
    plan = rn.load_plan(sid)
    act, stg, _ = rn.evaluate_plan(plan)
    check("s2 失败 1 次未达上限仍可重试推进", act == "advance" and stg["id"] == "s2" and stg["retries"] == 1)

    # s2 再失败 1 次（2 >= 2）：进入 blocked，拒绝继续推进
    rn.advance_stage(sid, "s2", "failed", note="第二次仍失败")
    plan = rn.load_plan(sid)
    act, stg, _ = rn.evaluate_plan(plan)
    check("s2 失败达上限后阻断推进", act == "blocked" and stg["id"] == "s2")

    # 人工修复后标记 s2 完成 → 到达 require_confirm 的 s3 → action == confirm
    rn.advance_stage(sid, "s2", "completed", note="手动修复通过")
    plan = rn.load_plan(sid)
    act, stg, _ = rn.evaluate_plan(plan)
    check("s3 带 require_confirm 时停下请求人工确认", act == "confirm" and stg["id"] == "s3")

    # s3 完成后整张计划自动标记 completed
    rn.advance_stage(sid, "s3", "completed", note="用户已确认")
    plan = rn.load_plan(sid)
    act, _, _ = rn.evaluate_plan(plan)
    check("全部阶段完成后 plan.status 自动变 completed", plan["status"] == "completed" and act == "inactive")

    # ── 2) 后台命令监督器：日志落盘、关键行推送、忽略进度条、退出事件 ─────────
    sid_run = "sess-run"
    rn.init_plan(sid_run, "跑构建", [{"id": "build", "name": "构建"}])
    py_cmd = (
        '"%s" -c "print(\'Downloading 10%%|####\'); print(\'[STAGE] BUILD_START\'); '
        'print(\'normal log\'); print(\'[STAGE] BUILD_DONE\')"'
    ) % sys.executable
    meta = rn.supervise_command(
        sid_run, "t_build", py_cmd, stage="build", timeout_sec=30, auto_complete_stage=True,
    )
    check("supervise_command 正常退出 exit=0", meta["status"] == "completed" and meta["exit_code"] == 0)
    check("supervise_command 过滤进度条并精确匹配 2 条关键行", meta["events_emitted"] == 2,
          "got %r" % meta.get("events_emitted"))
    check("supervise_command 写出日志文件", os.path.exists(meta["log_path"]) and os.path.getsize(meta["log_path"]) > 0)
    check("auto_complete_stage=True 自动完成绑定阶段", rn.load_plan(sid_run)["status"] == "completed")

    # 钩子消费这些事件（2 条 monitor_match + 1 条 task_done = 3 条），且不影响其他会话
    cfg = dict(lk.DEFAULTS)
    cfg.update({"clock_tick": False, "drift_check": False, "llm_review": False,
                "adaptive": False, "deliver_review": False})
    now = time.time()
    other_state = lk.new_state("sess-other", now)
    other_out = lk.handle_post_use(cfg, {"tool_name": "Read", "tool_input": {"file_path": "x"}}, other_state, now)
    check("会话隔离：其他会话不会消费 sess-run 的事件", not other_out or "自我推进事件" not in str(other_out))

    run_state = lk.new_state(sid_run, now)
    run_out = lk.handle_post_use(cfg, {"tool_name": "Read", "tool_input": {"file_path": "x"}}, run_state, now)
    run_text = json.dumps(run_out, ensure_ascii=False)
    check("PostToolUse 成功消费并注入自我推进事件",
          "自我推进事件" in run_text and "BUILD_DONE" in run_text and "task_done" in run_text,
          run_text[:200])
    # 二次消费应为空（文件已被删除）
    run_out2 = lk.handle_post_use(cfg, {"tool_name": "Read", "tool_input": {"file_path": "y"}}, run_state, now + 1)
    check("事件消费后自动删除不重复注入", not run_out2 or "自我推进事件" not in str(run_out2))

    # ── 3) 事件 TTL 过期校验 ─────────────────────────────────────────────────
    sid_ttl = "sess-ttl"
    p_old, evt_old = rn.emit_event(sid_ttl, "task_done", task_id="old", summary="很旧的事件")
    evt_old["created_at"] = now - 3600
    rn._write_json_atomic(p_old, evt_old)
    ttl_state = lk.new_state(sid_ttl, now)
    ttl_evts = lk.take_auto_events(ttl_state, dict(cfg, auto_event_ttl_sec=60), now)
    check("过期事件被 TTL 拦截丢弃且清理文件", len(ttl_evts) == 0 and not os.path.exists(p_old))

    # ── 4) 独立 Monitor：max_events 封顶 & idle_sec 自动停机 ─────────────────
    sid_mon = "sess-mon"
    log_cap = os.path.join(STATE_DIR, "cap.log")
    with open(log_cap, "w", encoding="utf-8") as f:
        f.write("Downloading 50%|###\n")
        for i in range(6):
            f.write("[STAGE] STEP_%d\n" % i)
    meta_cap = rn.run_monitor(
        sid_mon, "m_cap", log_cap, idle_sec=2.0, max_events=2, from_start=True, poll_sec=0.05,
    )
    check("Monitor 达到 max_events=2 自动封顶停止",
          meta_cap["stop_reason"] == "max_events" and meta_cap["events_emitted"] == 2)
    cap_evts = lk.take_auto_events(lk.new_state(sid_mon, time.time()), cfg, time.time())
    kinds_cap = [e["kind"] for e in cap_evts]
    check("Monitor 封顶时投递 2 条 match + 1 条 monitor_cap",
          kinds_cap.count("monitor_match") == 2 and "monitor_cap" in kinds_cap, str(kinds_cap))

    log_idle = os.path.join(STATE_DIR, "idle.log")
    with open(log_idle, "w", encoding="utf-8") as f:
        f.write("nothing matches here\n")
    t0 = time.time()
    meta_idle = rn.run_monitor(
        sid_mon, "m_idle", log_idle, idle_sec=0.35, max_events=10, from_start=True, poll_sec=0.05,
    )
    elapsed_idle = time.time() - t0
    check("Monitor 空闲超时自动停止且投递 monitor_idle",
          meta_idle["stop_reason"] == "idle_timeout" and elapsed_idle < 3.0)
    idle_evts = lk.take_auto_events(lk.new_state(sid_mon, time.time()), cfg, time.time())
    check("monitor_idle 事件可被钩子消费", any(e["kind"] == "monitor_idle" for e in idle_evts))

    # ── 5) Stop 钩子自动续推 + 上限 + 刹车优先于油门 + Prompt 重置 ───────────
    sid_stop = "sess-stop"
    rn.init_plan(sid_stop, "多阶段自动推进测试", [
        {"id": "p1", "name": "阶段一", "done_when": "产出 A"},
        {"id": "p2", "name": "阶段二", "depends_on": ["p1"], "done_when": "产出 B"},
    ])
    st_stop = lk.new_state(sid_stop, now)
    cfg_stop = dict(cfg, auto_max_continues=2, stop_check=False)

    # Prompt 注入任务表进度锚点
    p_out = lk.handle_prompt(cfg_stop, {"prompt": "按计划推进"}, st_stop, now)
    check("UserPromptSubmit 注入活跃任务表进度锚点",
          p_out and "自我推进任务表" in json.dumps(p_out, ensure_ascii=False))

    # 第 1 次 Stop → 自动续推
    s1 = lk.handle_stop(cfg_stop, {}, st_stop, now + 10)
    check("Stop 第 1 次触发自动续推 (decision=block)",
          s1 and s1.get("decision") == "block" and "阶段一" in s1.get("reason", "") and st_stop["auto_continues"] == 1)

    # 第 2 次 Stop → 自动续推
    s2 = lk.handle_stop(cfg_stop, {}, st_stop, now + 20)
    check("Stop 第 2 次触发自动续推 (2/2)",
          s2 and s2.get("decision") == "block" and st_stop["auto_continues"] == 2)

    # 第 3 次 Stop → 已达 auto_max_continues=2 上限，放行停止
    s3 = lk.handle_stop(cfg_stop, {}, st_stop, now + 30)
    check("达到 auto_max_continues 上限后停止自动续推", s3 is None)

    # 新用户指令重置 auto_continues 配额
    lk.handle_prompt(cfg_stop, {"prompt": "继续下一阶段"}, st_stop, now + 40)
    check("新用户回合重置 auto_continues=0", st_stop["auto_continues"] == 0)

    # 刹车优先于油门：处于空跑升级末档（reminders >= escalate_after_reminders）时不续推
    st_stop["reminders"] = cfg_stop["escalate_after_reminders"]
    s_brake1 = lk.handle_stop(cfg_stop, {}, st_stop, now + 50)
    check("刹车优先：空跑升级末档时拒绝自动续推", s_brake1 is None)

    # 刹车优先于油门：处于失败循环（fail_streak >= fail_streak_threshold）时不续推
    st_stop["reminders"] = 0
    st_stop["fail_streak"] = cfg_stop["fail_streak_threshold"]
    s_brake2 = lk.handle_stop(cfg_stop, {}, st_stop, now + 60)
    check("刹车优先：连续失败达阈值时拒绝自动续推", s_brake2 is None)

    # ── 6) WorkBuddy adapter 对 Stop 自动续推的双通道透传 ─────────────────────
    st_stop["fail_streak"] = 0
    lk.save_state(sid_stop, st_stop)
    wb_adapter = os.path.join(ROOT, "adapters", "workbuddy", "lookup_wb_adapter.py")
    wb_payload = json.dumps({"hook_event_name": "Stop", "session_id": sid_stop})
    wb_proc = subprocess.run(
        [sys.executable, wb_adapter],
        input=wb_payload, capture_output=True, text=True, encoding="utf-8",
        env=dict(os.environ, LOOKUP_STATE_DIR=STATE_DIR), timeout=15,
    )
    wb_json = json.loads(wb_proc.stdout) if wb_proc.stdout.strip() else {}
    check("WorkBuddy adapter Stop 自动续推同时输出 decision=block 与 additionalContext",
          wb_json.get("decision") == "block"
          and "阶段一" in wb_json.get("hookSpecificOutput", {}).get("additionalContext", ""),
          str(wb_json)[:200])

    # ── 7) 后台 detached 进程启动 + tasks 查询 + stop 进程树终止 ──────────────
    sid_bg = "sess-bg"
    sleep_cmd = '"%s" -c "import time; print(\'[STAGE] BG_ALIVE\', flush=True); time.sleep(30)"' % sys.executable
    out_bg = subprocess.run(
        [sys.executable, os.path.join(ROOT, "hooks", "lookup_runner.py"),
         "run", "--session", sid_bg, "--cmd", sleep_cmd],
        capture_output=True, text=True, encoding="utf-8",
        env=dict(os.environ, LOOKUP_STATE_DIR=STATE_DIR), timeout=10,
    )
    bg_info = json.loads(out_bg.stdout.strip())
    check("detached run 立即返回 task_id 且状态 running", bg_info.get("ok") and bg_info.get("status") == "running")

    # 等待监督器落盘 task meta 并启动子进程
    deadline = time.time() + 5.0
    tasks = []
    while time.time() < deadline:
        tasks = rn.list_tasks(sid_bg)
        if tasks and tasks[0].get("status") == "running" and tasks[0].get("pid"):
            break
        time.sleep(0.1)
    check("tasks 注册表记录运行中的后台任务 PID",
          bool(tasks) and tasks[0].get("status") == "running" and rn.pid_alive(tasks[0]["pid"]))

    stopped = rn.stop_session_tasks(sid_bg)
    time.sleep(0.3)
    tasks_after = rn.list_tasks(sid_bg)
    check("stop_session_tasks 成功终止后台任务并保留日志",
          bg_info["task_id"] in stopped
          and tasks_after[0].get("status") == "stopped"
          and not rn.pid_alive(tasks_after[0]["pid"])
          and os.path.exists(bg_info["log_path"]))

finally:
    shutil.rmtree(STATE_DIR, ignore_errors=True)

print()
print("auto_advance_check.py: %s" % ("ALL PASSED" if fails == 0 else ("%d FAILURES" % fails)))
sys.exit(0 if fails == 0 else 1)
