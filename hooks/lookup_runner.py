#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ai-look-up 自我推进执行器：阶段任务表 DAG + 后台命令执行 + 关键日志 Monitor。

零第三方依赖，跨平台（Windows / POSIX），与 lookup_hook.py / index.js 共用
state_dir() 下的目录协议（契约见同目录 AUTO_ADVANCE.md）。

用法:
    python lookup_runner.py plan init --session <sid> --goal "..." --stages '[...]'
    python lookup_runner.py plan status [--session <sid>]
    python lookup_runner.py plan advance --stage <id> --status completed|failed|blocked|in_progress [--note "..."]
    python lookup_runner.py plan pause|resume|stop [--session <sid>]

    python lookup_runner.py run --cmd "<command>" [--stage <id>] [--timeout 7200] [--session <sid>]
    python lookup_runner.py monitor --log <path> [--include "^\\[STAGE\\]|^\\[ERROR\\]|^\\[WARN\\]"] [--session <sid>]
    python lookup_runner.py tasks [--session <sid>]
    python lookup_runner.py stop [--session <sid>] [--task <task_id>]
"""

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
import uuid

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_HERE)

DEFAULT_SPEC = {
    "auto_max_continues": 8,
    "auto_max_stage_retries": 2,
    "auto_event_ttl_sec": 900,
    "auto_monitor_idle_sec": 300,
    "auto_monitor_max_events": 100,
}

DEFAULT_INCLUDE_RE = r"^\[STAGE\]|^\[ERROR\]|^\[WARN\]"
DEFAULT_EXCLUDE_RE = r"Downloading|%\||^\s*$"

VALID_STAGE_STATUSES = ("pending", "in_progress", "completed", "failed", "blocked")
VALID_PLAN_STATUSES = ("active", "paused", "stopped", "completed")


def _configure_stdio():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if data is not None else default
    except Exception:
        return default


def _write_json_atomic(path, obj):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d.%s" % (path, os.getpid(), uuid.uuid4().hex[:8])
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
        return True
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False


def load_spec():
    spec = _read_json(os.path.join(_REPO_ROOT, "spec.json"), {}) or {}
    shared = spec.get("shared", {}) if isinstance(spec, dict) else {}
    out = dict(DEFAULT_SPEC)
    for k in DEFAULT_SPEC:
        if k in shared:
            out[k] = shared[k]
    return out


def state_dir():
    base = os.environ.get("LOOKUP_STATE_DIR") or os.path.join(
        tempfile.gettempdir(), "zcode-ai-look-up"
    )
    os.makedirs(base, exist_ok=True)
    return base


def _id_safe(s):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(s or "").strip() or "default")[:120]


def plans_dir():
    d = os.path.join(state_dir(), "plans")
    os.makedirs(d, exist_ok=True)
    return d


def events_dir():
    d = os.path.join(state_dir(), "events")
    os.makedirs(d, exist_ok=True)
    return d


def tasks_dir(sid):
    d = os.path.join(state_dir(), "tasks", _id_safe(sid))
    os.makedirs(d, exist_ok=True)
    return d


def plan_path(sid):
    return os.path.join(plans_dir(), "plan_%s.json" % _id_safe(sid))


def task_meta_path(sid, task_id):
    return os.path.join(tasks_dir(sid), "task_%s.json" % _id_safe(task_id))


def resolve_session_id(explicit=""):
    if explicit:
        return _id_safe(explicit)
    env_sid = os.environ.get("CLAUDE_SESSION_ID") or os.environ.get("ZCODE_SESSION_ID") or ""
    if env_sid:
        return _id_safe(env_sid)
    # 回退到最近活跃的会话状态文件
    sd = state_dir()
    best_name, best_mt = None, -1.0
    try:
        for name in os.listdir(sd):
            if not name.endswith(".json") or name in ("adaptive.json", "lessons.json"):
                continue
            p = os.path.join(sd, name)
            try:
                mt = os.path.getmtime(p)
            except OSError:
                continue
            if mt > best_mt:
                best_mt = mt
                best_name = name[:-5]
    except OSError:
        pass
    return _id_safe(best_name or "default")


# ── 进程存活探测与进程树终止 ────────────────────────────────────────────────

def pid_alive(pid):
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            SYNCHRONIZE = 0x00100000
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE, False, pid)
            if not h:
                return False
            # STILL_ACTIVE = 259
            exit_code = ctypes.c_ulong(0)
            ok = k32.GetExitCodeProcess(h, ctypes.byref(exit_code))
            k32.CloseHandle(h)
            return bool(ok and exit_code.value == 259)
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def kill_process_tree(pid):
    """终止进程及其子进程树（Windows 用 taskkill /T，POSIX 用 killpg）。"""
    try:
        pid = int(pid)
    except Exception:
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
            )
            return True
        except Exception:
            try:
                import ctypes
                h = ctypes.windll.kernel32.OpenProcess(0x0001, False, pid)
                if h:
                    ctypes.windll.kernel32.TerminateProcess(h, 1)
                    ctypes.windll.kernel32.CloseHandle(h)
                    return True
            except Exception:
                return False
    else:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
            time.sleep(0.2)
            if pid_alive(pid):
                os.killpg(os.getpgid(pid), signal.SIGKILL)
            return True
        except Exception:
            try:
                os.kill(pid, signal.SIGTERM)
                return True
            except Exception:
                return False
    return False


# ── 事件投递区 ──────────────────────────────────────────────────────────────

def emit_event(sid, kind, task_id="", stage="", exit_code=None, line="", log_path="", summary=""):
    """原子投递一条自我推进事件到 events/evt_<id>.json。"""
    now = time.time()
    eid = "%s-%s-%d-%s" % (_id_safe(sid)[:32], _id_safe(kind), int(now * 1000), uuid.uuid4().hex[:6])
    evt = {
        "v": 1,
        "event_id": eid,
        "session_id": _id_safe(sid),
        "kind": kind,
        "task_id": task_id,
        "stage": stage,
        "log_path": log_path,
        "summary": summary or kind,
        "created_at": now,
    }
    if exit_code is not None:
        evt["exit_code"] = int(exit_code)
    if line:
        evt["line"] = str(line)[:500]
    path = os.path.join(events_dir(), "evt_%s.json" % _id_safe(eid))
    _write_json_atomic(path, evt)
    return path, evt


def cleanup_expired_events(ttl_sec=None):
    if ttl_sec is None:
        ttl_sec = float(load_spec().get("auto_event_ttl_sec", 900))
    now = time.time()
    d = events_dir()
    removed = 0
    for name in os.listdir(d):
        if not (name.startswith("evt_") and name.endswith(".json")):
            continue
        p = os.path.join(d, name)
        evt = _read_json(p)
        if not isinstance(evt, dict) or now - float(evt.get("created_at", 0)) > ttl_sec:
            try:
                os.remove(p)
                removed += 1
            except OSError:
                pass
    return removed


# ── 阶段任务表 DAG ──────────────────────────────────────────────────────────

def _normalize_stages(raw_stages, default_max_retries):
    out = []
    seen_ids = set()
    for idx, item in enumerate(raw_stages, 1):
        if isinstance(item, str):
            sid = "s%d" % idx
            st = {
                "id": sid,
                "name": item.strip() or sid,
                "status": "pending",
                "depends_on": [out[-1]["id"]] if out else [],
                "command": "",
                "done_when": "",
                "max_retries": int(default_max_retries),
                "retries": 0,
                "require_confirm": False,
                "note": "",
            }
        elif isinstance(item, dict):
            raw_id = str(item.get("id") or item.get("name") or ("s%d" % idx)).strip()
            sid = _id_safe(raw_id) or ("s%d" % idx)
            if sid in seen_ids:
                sid = "%s_%d" % (sid, idx)
            deps = item.get("depends_on")
            if deps is None:
                deps = [out[-1]["id"]] if out else []
            elif isinstance(deps, str):
                deps = [deps] if deps else []
            elif not isinstance(deps, list):
                deps = []
            status = str(item.get("status") or "pending")
            if status not in VALID_STAGE_STATUSES:
                status = "pending"
            st = {
                "id": sid,
                "name": str(item.get("name") or sid),
                "status": status,
                "depends_on": [str(d) for d in deps if d],
                "command": str(item.get("command") or ""),
                "done_when": str(item.get("done_when") or item.get("success") or ""),
                "max_retries": int(item.get("max_retries", default_max_retries)),
                "retries": int(item.get("retries", 0)),
                "require_confirm": bool(item.get("require_confirm", False)),
                "note": str(item.get("note") or ""),
            }
        else:
            continue
        seen_ids.add(st["id"])
        out.append(st)
    return out


def init_plan(sid, goal, raw_stages, spec=None):
    spec = spec or load_spec()
    default_retries = int(spec.get("auto_max_stage_retries", 2))
    stages = _normalize_stages(raw_stages, default_retries)
    now = time.time()
    plan = {
        "v": 1,
        "session_id": _id_safe(sid),
        "goal": str(goal or "").strip()[:400],
        "status": "active",
        "created_at": now,
        "updated_at": now,
        "stages": stages,
    }
    _write_json_atomic(plan_path(sid), plan)
    return plan


def load_plan(sid):
    p = _read_json(plan_path(sid))
    if isinstance(p, dict) and p.get("v") == 1 and isinstance(p.get("stages"), list):
        return p
    return None


def save_plan(sid, plan):
    plan["updated_at"] = time.time()
    return _write_json_atomic(plan_path(sid), plan)


def evaluate_plan(plan, default_max_retries=2):
    """评估 DAG 任务表状态，返回 (action, stage_or_none, reason)。

    action:
      - "done"       : 全部阶段已完成
      - "advance"    : 存在可推进的就绪/进行中阶段
      - "confirm"    : 下一就绪阶段要求人工确认 (require_confirm=True)
      - "blocked"    : 存在 blocked 阶段或重试耗尽的失败阶段，需人工介入
      - "inactive"   : 计划非 active（paused / stopped / completed）
      - "wait_deps"  : 无就绪阶段（存在未满足依赖，可能仍在等待或存在环）
    """
    if not isinstance(plan, dict) or plan.get("status") != "active":
        return "inactive", None, "plan status=%s" % (plan.get("status") if isinstance(plan, dict) else "none")
    stages = plan.get("stages") or []
    if not stages:
        return "done", None, "no stages"

    completed_ids = {s.get("id") for s in stages if s.get("status") == "completed"}
    if len(completed_ids) == len(stages):
        return "done", None, "all stages completed"

    for s in stages:
        if s.get("status") == "blocked":
            return "blocked", s, s.get("note") or ("阶段 %s 已阻塞" % s.get("name", s.get("id")))
        if s.get("status") == "failed":
            limit = int(s.get("max_retries", default_max_retries))
            if int(s.get("retries", 0)) >= limit:
                return "blocked", s, "阶段 %s 失败重试已达上限 (%d/%d)" % (
                    s.get("name", s.get("id")), int(s.get("retries", 0)), limit)

    for s in stages:
        st = s.get("status", "pending")
        if st == "in_progress":
            if s.get("require_confirm"):
                return "confirm", s, "阶段 %s 需要用户确认" % s.get("name", s.get("id"))
            return "advance", s, "继续当前阶段 %s" % s.get("name", s.get("id"))
        if st in ("pending", "failed"):
            deps = s.get("depends_on") or []
            if all(d in completed_ids for d in deps):
                if s.get("require_confirm"):
                    return "confirm", s, "阶段 %s 执行前需要用户确认" % s.get("name", s.get("id"))
                return "advance", s, "进入就绪阶段 %s" % s.get("name", s.get("id"))

    return "wait_deps", None, "无就绪阶段（依赖未满足）"


def advance_stage(sid, stage_key, new_status, note=""):
    if new_status not in VALID_STAGE_STATUSES:
        raise ValueError("invalid stage status: %s" % new_status)
    plan = load_plan(sid)
    if not plan:
        raise FileNotFoundError("no plan for session %s" % sid)
    target = None
    for s in plan["stages"]:
        if s.get("id") == stage_key or s.get("name") == stage_key:
            target = s
            break
    if target is None:
        raise KeyError("stage not found: %s" % stage_key)
    target["status"] = new_status
    if new_status == "failed":
        target["retries"] = int(target.get("retries", 0)) + 1
    if note:
        target["note"] = str(note)[:300]
    if all(s.get("status") == "completed" for s in plan["stages"]):
        plan["status"] = "completed"
    save_plan(sid, plan)
    return plan, target


def set_plan_status(sid, status):
    if status not in VALID_PLAN_STATUSES:
        raise ValueError("invalid plan status: %s" % status)
    plan = load_plan(sid)
    if not plan:
        return None
    plan["status"] = status
    save_plan(sid, plan)
    if status == "stopped":
        stop_session_tasks(sid)
    return plan


# ── 后台命令监督器 & 日志 Monitor ───────────────────────────────────────────

def _compile_rx(pattern, fallback):
    try:
        return re.compile(pattern) if pattern else None
    except re.error:
        return re.compile(fallback) if fallback else None


def supervise_command(sid, task_id, cmd, cwd=None, log_path="", stage="",
                      timeout_sec=7200, include_re=DEFAULT_INCLUDE_RE,
                      exclude_re=DEFAULT_EXCLUDE_RE, max_events=None,
                      auto_complete_stage=False):
    """运行命令、实时落盘日志、按正则推送关键行事件，退出时投递完成/失败事件。"""
    spec = load_spec()
    if max_events is None:
        max_events = int(spec.get("auto_monitor_max_events", 100))
    max_events = max(1, min(10000, int(max_events)))
    inc = _compile_rx(include_re, DEFAULT_INCLUDE_RE)
    exc = _compile_rx(exclude_re, DEFAULT_EXCLUDE_RE)

    if not log_path:
        log_path = os.path.join(tasks_dir(sid), "task_%s.log" % _id_safe(task_id))
    os.makedirs(os.path.dirname(os.path.abspath(log_path)), exist_ok=True)

    meta_p = task_meta_path(sid, task_id)
    started = time.time()
    popen_kw = {
        "shell": True,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "cwd": cwd or os.getcwd(),
    }
    if os.name == "nt":
        popen_kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
    else:
        popen_kw["start_new_session"] = True

    proc = subprocess.Popen(cmd, **popen_kw)
    meta = {
        "v": 1,
        "task_id": task_id,
        "session_id": _id_safe(sid),
        "kind": "shell",
        "stage": stage,
        "cmd": cmd,
        "pid": proc.pid,
        "supervisor_pid": os.getpid(),
        "log_path": log_path,
        "status": "running",
        "started_at": started,
        "timeout_sec": float(timeout_sec),
    }
    _write_json_atomic(meta_p, meta)

    matched_events = 0
    tail_lines = []
    timed_out = False

    def _timeout_watcher():
        nonlocal timed_out
        if proc.poll() is None:
            timed_out = True
            kill_process_tree(proc.pid)

    import threading
    timer = None
    if timeout_sec and float(timeout_sec) > 0:
        timer = threading.Timer(float(timeout_sec), _timeout_watcher)
        timer.daemon = True
        timer.start()

    try:
        with open(log_path, "a", encoding="utf-8", errors="replace") as lf:
            lf.write("%s [TASK] %s START cmd=%s\n" % (
                time.strftime("%Y-%m-%d %H:%M:%S"), task_id, cmd))
            lf.flush()
            if proc.stdout is not None:
                for raw in proc.stdout:
                    line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    lf.write(line + "\n")
                    lf.flush()
                    if line:
                        tail_lines.append(line)
                        tail_lines = tail_lines[-10:]
                    if matched_events < max_events and inc and inc.search(line):
                        if not (exc and exc.search(line)):
                            matched_events += 1
                            emit_event(
                                sid, "monitor_match", task_id=task_id, stage=stage,
                                line=line, log_path=log_path,
                                summary="关键日志命中: %s" % line[:120],
                            )
            rc = proc.wait()
            lf.write("%s [TASK] %s EXIT code=%s timed_out=%s\n" % (
                time.strftime("%Y-%m-%d %H:%M:%S"), task_id, rc, timed_out))
            lf.flush()
    finally:
        if timer is not None:
            timer.cancel()

    finished = time.time()
    # 若已被外部 stop_session_tasks 标记为 stopped，保留 stopped 状态且不再误报 task_failed
    latest_meta = _read_json(meta_p, {})
    if isinstance(latest_meta, dict) and latest_meta.get("status") == "stopped":
        meta["status"] = "stopped"
        meta["exit_code"] = rc
        meta["finished_at"] = finished
        meta["events_emitted"] = matched_events
        _write_json_atomic(meta_p, meta)
        return meta

    if timed_out:
        status = "timeout"
        evt_kind = "task_failed"
        summary = "后台任务 %s 超时终止 (%.0fs)" % (stage or task_id, finished - started)
    elif rc == 0:
        status = "completed"
        evt_kind = "task_done"
        summary = "后台任务 %s 完成 (exit=0, %.1fs)" % (stage or task_id, finished - started)
    else:
        status = "failed"
        evt_kind = "task_failed"
        last_line = tail_lines[-1][:100] if tail_lines else ""
        summary = "后台任务 %s 失败 (exit=%d)%s" % (
            stage or task_id, rc, (": " + last_line) if last_line else "")

    meta["status"] = status
    meta["exit_code"] = rc
    meta["finished_at"] = finished
    meta["events_emitted"] = matched_events
    _write_json_atomic(meta_p, meta)

    emit_event(
        sid, evt_kind, task_id=task_id, stage=stage, exit_code=rc,
        line=tail_lines[-1] if tail_lines else "",
        log_path=log_path, summary=summary,
    )

    if stage:
        try:
            plan = load_plan(sid)
            if plan and plan.get("status") == "active":
                if status == "completed" and auto_complete_stage:
                    advance_stage(sid, stage, "completed", note=summary)
                elif status in ("failed", "timeout"):
                    advance_stage(sid, stage, "failed", note=summary)
        except Exception:
            pass

    return meta


def run_monitor(sid, task_id, log_path, stage="", include_re=DEFAULT_INCLUDE_RE,
                exclude_re=DEFAULT_EXCLUDE_RE, stop_pattern="",
                idle_sec=None, max_events=None, from_start=False, poll_sec=0.2):
    """跟踪日志文件新增行，按正则过滤后原子推送事件；支持空闲超时、事件上限与停止模式。"""
    spec = load_spec()
    if idle_sec is None:
        idle_sec = float(spec.get("auto_monitor_idle_sec", 300))
    if max_events is None:
        max_events = int(spec.get("auto_monitor_max_events", 100))
    idle_sec = max(0.2, float(idle_sec))
    max_events = max(1, min(10000, int(max_events)))

    inc = _compile_rx(include_re, DEFAULT_INCLUDE_RE)
    exc = _compile_rx(exclude_re, DEFAULT_EXCLUDE_RE)
    stop_rx = _compile_rx(stop_pattern, "") if stop_pattern else None

    meta_p = task_meta_path(sid, task_id)
    started = time.time()
    meta = {
        "v": 1,
        "task_id": task_id,
        "session_id": _id_safe(sid),
        "kind": "monitor",
        "stage": stage,
        "pid": os.getpid(),
        "supervisor_pid": os.getpid(),
        "log_path": os.path.abspath(log_path),
        "status": "running",
        "started_at": started,
        "idle_sec": idle_sec,
        "max_events": max_events,
    }
    _write_json_atomic(meta_p, meta)

    pos = 0
    if not from_start and os.path.exists(log_path):
        try:
            pos = os.path.getsize(log_path)
        except OSError:
            pos = 0

    last_activity = time.time()
    emitted = 0
    stop_reason = "completed"

    while True:
        # 检查是否被外部 stop
        cur_meta = _read_json(meta_p, {})
        if isinstance(cur_meta, dict) and cur_meta.get("status") == "stopped":
            stop_reason = "stopped"
            break

        if os.path.exists(log_path):
            try:
                size = os.path.getsize(log_path)
                if size < pos:
                    pos = 0  # 日志轮转或截断
                if size > pos:
                    with open(log_path, "r", encoding="utf-8", errors="replace") as f:
                        f.seek(pos)
                        chunk = f.read()
                        pos = f.tell()
                    for raw_line in chunk.splitlines():
                        line = raw_line.strip()
                        if not line:
                            continue
                        if exc and exc.search(line):
                            continue
                        matched = bool(inc.search(line)) if inc else True
                        if matched:
                            last_activity = time.time()
                            emitted += 1
                            emit_event(
                                sid, "monitor_match", task_id=task_id, stage=stage,
                                line=line, log_path=log_path,
                                summary="Monitor 命中: %s" % line[:120],
                            )
                            if stop_rx and stop_rx.search(line):
                                stop_reason = "stop_pattern"
                                break
                            if emitted >= max_events:
                                emit_event(
                                    sid, "monitor_cap", task_id=task_id, stage=stage,
                                    log_path=log_path,
                                    summary="Monitor 达到最大事件上限 (%d)，自动停止防刷屏" % max_events,
                                )
                                stop_reason = "max_events"
                                break
                    if stop_reason in ("stop_pattern", "max_events"):
                        break
            except OSError:
                pass

        if time.time() - last_activity >= idle_sec:
            emit_event(
                sid, "monitor_idle", task_id=task_id, stage=stage,
                log_path=log_path,
                summary="Monitor 空闲超过 %.1fs 无新匹配行，自动停止" % idle_sec,
            )
            stop_reason = "idle_timeout"
            break

        time.sleep(min(poll_sec, max(0.05, idle_sec / 4.0)))

    meta["status"] = "stopped" if stop_reason == "stopped" else "completed"
    meta["stop_reason"] = stop_reason
    meta["events_emitted"] = emitted
    meta["finished_at"] = time.time()
    _write_json_atomic(meta_p, meta)
    return meta


def spawn_detached(sub_argv):
    """以独立后台进程拉起本脚本的监督子命令，调用方立刻返回。"""
    cmd = [sys.executable, os.path.abspath(__file__)] + list(sub_argv)
    kw = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        DETACHED_PROCESS = 0x00000008
        CREATE_NEW_PROCESS_GROUP = 0x00000200
        kw["creationflags"] = DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    else:
        kw["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kw)
    return proc.pid


# ── 任务注册表查询与停止 ────────────────────────────────────────────────────

def list_tasks(sid):
    d = tasks_dir(sid)
    items = []
    for name in sorted(os.listdir(d)):
        if not (name.startswith("task_") and name.endswith(".json")):
            continue
        p = os.path.join(d, name)
        m = _read_json(p)
        if not isinstance(m, dict):
            continue
        if m.get("status") == "running":
            alive = pid_alive(m.get("pid", 0)) or pid_alive(m.get("supervisor_pid", 0))
            if not alive:
                m["status"] = "exited"
                _write_json_atomic(p, m)
        items.append(m)
    return items


def stop_session_tasks(sid, task_id=None):
    stopped = []
    for m in list_tasks(sid):
        tid = m.get("task_id", "")
        if task_id and tid != task_id:
            continue
        if m.get("status") == "running":
            m["status"] = "stopped"
            m["finished_at"] = time.time()
            _write_json_atomic(task_meta_path(sid, tid), m)
            # 先停 supervisor 再停子进程树，避免 supervisor 在退出瞬间回写 failed
            if m.get("supervisor_pid") and m["supervisor_pid"] != m.get("pid"):
                kill_process_tree(m["supervisor_pid"])
            if m.get("pid"):
                kill_process_tree(m["pid"])
            stopped.append(tid)
    return stopped


# ── CLI 入口 ────────────────────────────────────────────────────────────────

def _cmd_plan(args):
    sid = resolve_session_id(args.session)
    spec = load_spec()
    if args.plan_action == "init":
        raw_stages = []
        if args.file:
            data = _read_json(args.file)
            if isinstance(data, dict):
                raw_stages = data.get("stages") or []
                if not args.goal:
                    args.goal = data.get("goal") or ""
            elif isinstance(data, list):
                raw_stages = data
        elif args.stages:
            raw_stages = json.loads(args.stages)
        if not raw_stages:
            sys.stderr.write("错误: 请通过 --stages JSON 或 --file 提供至少一个阶段。\n")
            return 2
        plan = init_plan(sid, args.goal, raw_stages, spec=spec)
        print(json.dumps({
            "ok": True,
            "session_id": sid,
            "plan_path": plan_path(sid),
            "stages": len(plan["stages"]),
            "status": plan["status"],
        }, ensure_ascii=False))
        return 0

    if args.plan_action == "status":
        plan = load_plan(sid)
        if not plan:
            print("会话 %s 当前没有活跃的自我推进任务表。" % sid)
            return 0
        action, stage, reason = evaluate_plan(plan, spec["auto_max_stage_retries"])
        done = sum(1 for s in plan["stages"] if s.get("status") == "completed")
        print("AI 抬头 · 自我推进任务表 (session=%s)" % sid)
        print("  目标   : %s" % (plan.get("goal") or "—"))
        print("  状态   : %s (%d/%d 已完成) -> 判定: %s (%s)" % (
            plan.get("status"), done, len(plan["stages"]), action, reason))
        for s in plan["stages"]:
            deps = ",".join(s.get("depends_on") or []) or "—"
            mark = {"completed": "✅", "in_progress": "🔄", "failed": "❌",
                    "blocked": "⛔", "pending": "⏳"}.get(s.get("status"), "?")
            print("  %s [%s] %s (status=%s, retries=%d/%d, deps=%s)%s" % (
                mark, s.get("id"), s.get("name"), s.get("status"),
                s.get("retries", 0), s.get("max_retries", spec["auto_max_stage_retries"]),
                deps, (" — " + s["note"]) if s.get("note") else ""))
        return 0

    if args.plan_action == "advance":
        plan, target = advance_stage(sid, args.stage, args.status, note=args.note or "")
        action, nxt, reason = evaluate_plan(plan, spec["auto_max_stage_retries"])
        print(json.dumps({
            "ok": True,
            "session_id": sid,
            "updated": target,
            "plan_status": plan["status"],
            "next_action": action,
            "next_stage": nxt.get("id") if nxt else None,
            "reason": reason,
        }, ensure_ascii=False))
        return 0

    if args.plan_action in ("pause", "resume", "stop"):
        status_map = {"pause": "paused", "resume": "active", "stop": "stopped"}
        plan = set_plan_status(sid, status_map[args.plan_action])
        if not plan:
            print("会话 %s 没有任务表。" % sid)
            return 0
        print(json.dumps({
            "ok": True, "session_id": sid, "status": plan["status"],
        }, ensure_ascii=False))
        return 0

    return 1


def _cmd_run(args):
    sid = resolve_session_id(args.session)
    task_id = args.task_id or ("t_%s" % uuid.uuid4().hex[:8])
    log_p = args.log or os.path.join(tasks_dir(sid), "task_%s.log" % _id_safe(task_id))
    if args.foreground:
        meta = supervise_command(
            sid, task_id, args.cmd, cwd=args.cwd, log_path=log_p,
            stage=args.stage or "", timeout_sec=args.timeout,
            include_re=args.include, exclude_re=args.exclude,
            max_events=args.max_events,
            auto_complete_stage=args.auto_complete_stage,
        )
        print(json.dumps(meta, ensure_ascii=False))
        return 0 if meta.get("exit_code", 1) == 0 else 1

    sub = [
        "run", "--foreground",
        "--session", sid,
        "--task-id", task_id,
        "--cmd", args.cmd,
        "--log", log_p,
        "--timeout", str(args.timeout),
        "--include", args.include,
        "--exclude", args.exclude,
    ]
    if args.cwd:
        sub.extend(["--cwd", args.cwd])
    if args.stage:
        sub.extend(["--stage", args.stage])
    if args.max_events is not None:
        sub.extend(["--max-events", str(args.max_events)])
    if args.auto_complete_stage:
        sub.append("--auto-complete-stage")
    sup_pid = spawn_detached(sub)
    print(json.dumps({
        "ok": True,
        "session_id": sid,
        "task_id": task_id,
        "supervisor_pid": sup_pid,
        "log_path": log_p,
        "status": "running",
    }, ensure_ascii=False))
    return 0


def _cmd_monitor(args):
    sid = resolve_session_id(args.session)
    task_id = args.task_id or ("m_%s" % uuid.uuid4().hex[:8])
    if args.foreground:
        meta = run_monitor(
            sid, task_id, args.log, stage=args.stage or "",
            include_re=args.include, exclude_re=args.exclude,
            stop_pattern=args.stop_pattern or "",
            idle_sec=args.idle_sec, max_events=args.max_events,
            from_start=args.from_start,
        )
        print(json.dumps(meta, ensure_ascii=False))
        return 0

    sub = [
        "monitor", "--foreground",
        "--session", sid,
        "--task-id", task_id,
        "--log", os.path.abspath(args.log),
        "--include", args.include,
        "--exclude", args.exclude,
    ]
    if args.stage:
        sub.extend(["--stage", args.stage])
    if args.stop_pattern:
        sub.extend(["--stop-pattern", args.stop_pattern])
    if args.idle_sec is not None:
        sub.extend(["--idle-sec", str(args.idle_sec)])
    if args.max_events is not None:
        sub.extend(["--max-events", str(args.max_events)])
    if args.from_start:
        sub.append("--from-start")
    sup_pid = spawn_detached(sub)
    print(json.dumps({
        "ok": True,
        "session_id": sid,
        "task_id": task_id,
        "supervisor_pid": sup_pid,
        "log_path": os.path.abspath(args.log),
        "status": "running",
    }, ensure_ascii=False))
    return 0


def _cmd_tasks(args):
    sid = resolve_session_id(args.session)
    items = list_tasks(sid)
    if args.json:
        print(json.dumps({"session_id": sid, "tasks": items}, ensure_ascii=False, indent=2))
        return 0
    if not items:
        print("会话 %s 没有后台任务或 Monitor 记录。" % sid)
        return 0
    print("AI 抬头 · 后台任务与 Monitor (session=%s)" % sid)
    for m in items:
        print("  - [%s] %s status=%s pid=%s stage=%s log=%s" % (
            m.get("kind"), m.get("task_id"), m.get("status"),
            m.get("pid"), m.get("stage") or "—", m.get("log_path") or "—"))
    return 0


def _cmd_stop(args):
    sid = resolve_session_id(args.session)
    stopped = stop_session_tasks(sid, task_id=args.task)
    if args.stop_plan:
        set_plan_status(sid, "stopped")
    print(json.dumps({
        "ok": True,
        "session_id": sid,
        "stopped_tasks": stopped,
    }, ensure_ascii=False))
    return 0


def build_parser():
    ap = argparse.ArgumentParser(description="ai-look-up 自我推进执行器 (DAG 任务表 + 后台任务 + Monitor)")
    sub = ap.add_subparsers(dest="cmd_group", required=True)

    # plan
    p_plan = sub.add_parser("plan", help="管理阶段任务表 DAG")
    p_plan.add_argument("plan_action", choices=["init", "status", "advance", "pause", "resume", "stop"])
    p_plan.add_argument("--session", default="", help="会话 ID（缺省自动探测最近活跃会话）")
    p_plan.add_argument("--goal", default="", help="总目标描述")
    p_plan.add_argument("--stages", default="", help="阶段列表 JSON（字符串数组或对象数组）")
    p_plan.add_argument("--file", default="", help="包含 goal/stages 的 JSON 文件路径")
    p_plan.add_argument("--stage", default="", help="目标阶段 id 或 name")
    p_plan.add_argument("--status", default="", help="阶段新状态")
    p_plan.add_argument("--note", default="", help="阶段备注或失败原因")
    p_plan.set_defaults(func=_cmd_plan)

    # run
    p_run = sub.add_parser("run", help="后台运行命令并监听关键输出")
    p_run.add_argument("--cmd", required=True, help="要执行的 shell 命令")
    p_run.add_argument("--session", default="")
    p_run.add_argument("--task-id", default="")
    p_run.add_argument("--stage", default="", help="绑定的任务阶段 id")
    p_run.add_argument("--cwd", default="", help="工作目录")
    p_run.add_argument("--log", default="", help="自定义日志路径")
    p_run.add_argument("--timeout", type=float, default=7200, help="超时秒数（默认 7200）")
    p_run.add_argument("--include", default=DEFAULT_INCLUDE_RE, help="关键行匹配正则")
    p_run.add_argument("--exclude", default=DEFAULT_EXCLUDE_RE, help="忽略行正则")
    p_run.add_argument("--max-events", type=int, default=None, help="最大推送事件数")
    p_run.add_argument("--auto-complete-stage", action="store_true", help="exit=0 时自动标记绑定阶段完成")
    p_run.add_argument("--foreground", action="store_true", help="前台同步运行监督器")
    p_run.set_defaults(func=_cmd_run)

    # monitor
    p_mon = sub.add_parser("monitor", help="监听日志文件关键行并投递事件")
    p_mon.add_argument("--log", required=True, help="要监听的日志文件路径")
    p_mon.add_argument("--session", default="")
    p_mon.add_argument("--task-id", default="")
    p_mon.add_argument("--stage", default="")
    p_mon.add_argument("--include", default=DEFAULT_INCLUDE_RE)
    p_mon.add_argument("--exclude", default=DEFAULT_EXCLUDE_RE)
    p_mon.add_argument("--stop-pattern", default="", help="命中后推送并自动结束 Monitor 的正则")
    p_mon.add_argument("--idle-sec", type=float, default=None, help="空闲超时秒数")
    p_mon.add_argument("--max-events", type=int, default=None, help="最大推送事件数")
    p_mon.add_argument("--from-start", action="store_true", help="从文件头开始读（默认只读新增）")
    p_mon.add_argument("--foreground", action="store_true", help="前台同步运行")
    p_mon.set_defaults(func=_cmd_monitor)

    # tasks
    p_tasks = sub.add_parser("tasks", help="查看会话的后台任务与 Monitor")
    p_tasks.add_argument("--session", default="")
    p_tasks.add_argument("--json", action="store_true")
    p_tasks.set_defaults(func=_cmd_tasks)

    # stop
    p_stop = sub.add_parser("stop", help="停止后台任务与 Monitor")
    p_stop.add_argument("--session", default="")
    p_stop.add_argument("--task", default=None, help="只停止指定 task_id")
    p_stop.add_argument("--stop-plan", action="store_true", help="同时将任务表标记为 stopped")
    p_stop.set_defaults(func=_cmd_stop)

    return ap


def main(argv=None):
    _configure_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
