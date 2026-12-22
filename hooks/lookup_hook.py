#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ai-look-up —— AI 抬头钩子(核心检测脚本)

在会话中监控 AI 的行为节奏,识别"长时间空跑"的典型特征:

  1. 大量工具调用却没有任何文件修改(只跑不产出);
  2. 高度相似的命令被反复执行(换汤不换药的重复试探,如 _peek2.py/_peek3.py/_peek4.py);
  3. 工具连续失败(盲目重试循环);
  4. 会话持续过长且始终没有产出。

命中特征时通过 hook 输出注入一段"抬头"提醒(additionalContext),
要求 AI 中途停下来自我审查:对照最初目标、检查近几步是否带来新信息、
决定继续 / 换方法 / 先向用户汇报。

用法(由 hooks.json 调用,stdin 传 hook 事件 JSON):
    lookup_hook.py prompt      # UserPromptSubmit:重置回合计数
    lookup_hook.py post-use    # PostToolUse:记录调用并评估是否注入提醒
    lookup_hook.py post-fail   # PostToolUseFailure:累计连续失败
    lookup_hook.py stop        # Stop:结束前审查(可请求一次继续)

人工调试/查看:
    lookup_hook.py status      # 打印当前会话监控状态
    lookup_hook.py reset       # 删除状态文件(重置监控)
"""

import hashlib
import json
import math
import os
import random
import re
import sys
import tempfile
import threading
import time
import urllib.request
import uuid

PRODUCTIVE_TOOLS = {"Edit", "Write", "MultiEdit", "NotebookEdit", "ApplyPatch"}
_PRODUCTIVE_ALIASES = {
    "edit", "write", "multiedit", "notebookedit", "applypatch",
    "write_file", "edit_file", "create_file", "replace_file_content",
    "multi_replace_file_content", "str_replace_editor",
    "str_replace_based_edit_tool", "patch", "file_edit", "file_write",
}
_SHELL_ALIASES = {
    "bash", "run_command", "run_shell_command", "execute_command",
    "shell", "terminal", "cmd",
}
_PATH_KEYS = ("file_path", "path", "notebook_path", "TargetFile", "target_file", "Path", "filePath")
_CMD_KEYS = ("command", "cmd", "script", "CommandLine", "command_line")


def is_productive_tool(tool):
    t = str(tool or "")
    return t in PRODUCTIVE_TOOLS or t.lower() in _PRODUCTIVE_ALIASES


def is_shell_tool(tool):
    t = str(tool or "")
    return t == "Bash" or t.lower() in _SHELL_ALIASES

# 会话闲置超过该秒数后,下一次事件视为新的工作时段
STALE_AFTER_SEC = 2 * 3600

def _load_spec():
    """读取双端共享行为规格 spec.json(与脚本同仓库根);缺失/损坏时静默回退内建值。"""
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "spec.json")
    try:
        with open(path, encoding="utf-8") as f:
            spec = json.load(f)
        if isinstance(spec, dict) and isinstance(spec.get("shared"), dict):
            return spec["shared"]
    except Exception:
        pass
    return {}


_SPEC = _load_spec()

DEFAULTS = {
    "enabled": True,
    # 连续 N 次工具调用且期间没有文件修改 → 注入通用提醒
    "call_nudge_interval": 30,
    # 最近 repeat_window 条命令中有 repeat_cmd_count 条归一化后相同 → 判定重复空转
    "repeat_window": 5,
    "repeat_cmd_count": 3,
    "repeat_min_calls": 8,
    # 工具连续失败 N 次 → 注入"停止盲目重试"提醒
    "fail_streak_threshold": 3,
    "fail_cooldown_sec": 180,
    # 会话持续超过 N 分钟且从未修改文件、调用频繁 → 提醒
    "long_run_minutes": 25,
    "long_run_min_calls": 15,
    # 普通提醒冷却(秒),避免刷屏
    "cooldown_sec": 300,
    # 单会话最多注入提醒次数
    "max_reminders": 12,
    # 结束时若长期零产出的会话,请求一次继续以强制复盘
    "stop_check": True,
    "stop_min_calls": 40,
    # 本地时钟锚点:每 N 分钟注入一次真实本地时间,校准 AI 的时间感。
    # backoff 开启时间隔倍增(10→20→40→封顶),省上下文;准确性不受影响——
    # 每次注入的都是插件从真实时钟现算的值,不存在虚拟漂移。
    "clock_tick": True,
    "clock_tick_minutes": 5,
    "clock_tick_backoff": True,
    "clock_tick_max_minutes": 60,
    # 独立审查者:触发提醒时直调一次 OpenAI 兼容接口,用独立上下文判定是否空跑。
    # 默认关闭;在配置文件里给出 llm_api_key 后启用(DeepSeek: api_base 保持默认
    # https://api.deepseek.com,model deepseek-chat)。失败/超时回退静态清单。
    "llm_review": False,
    "llm_api_base": "https://api.deepseek.com",
    "llm_api_key": "",
    "llm_model": "deepseek-chat",
    "llm_timeout_sec": 12,
    "review_log_size": 12,
    "review_log_floor": 40,
    "max_recent_cmds": 8,
    "settle_after_calls": 10,
    "adaptive_warmup": 5,
    "adaptive_low_rate": 0.3,
    "adaptive_high_rate": 0.7,
    "adaptive_backoff_mult": 2,
    "adaptive_backoff_cap": 4,
    "adaptive_tighten_mult": 0.75,
    "adaptive_tighten_floor_sec": 60,
    # A) 折返编辑检测:同一文件的内容回到先前见过的状态(改了又改回)= 原地打转
    "edit_foldback": True,
    "foldback_window": 5,
    # 同文件短窗口高频重写检测(Issue #1):每次损坏重写都是新垃圾导致折返指纹永不命中,
    # 且反复写盘会不断清零零产出计数——在短窗口内同文件连续修改达阈值即报警。
    "rewrite_churn": True,
    "rewrite_churn_window_sec": 300,
    "rewrite_churn_count": 6,
    # C) 提醒有效性自适应:按历史有效率调整各类提醒的冷却(有效→更勤,无效→降噪)
    "adaptive": True,
    # 目标漂移巡检:每 N 次调用用独立审查者对照最初目标,抓"子任务喧宾夺主"
    "drift_check": True,
    "drift_check_calls": 30,
    "drift_cooldown_sec": 900,
    # ── 轮次里程碑·强制全局重规划提醒(v0.9)──
    # 前面的触发器都是"看到故障才提醒";健康地钻牛角尖(每步有新信息、命令各异、
    # 偶尔改文件)永远不会命中——局部最优正是这样温水煮出来的。里程碑反其道而行:
    # 不看行为好坏,到点就强制抬头重新规划全局。两个计数器共用同一复位点,
    # 任一到达即触发。有意不走 fire():它是定期保养而非故障信号——不计入升级
    # 阶梯、不占 max_reminders 配额、无时间冷却(节奏由回合/步数本身控制)、
    # 不参与有效性结算(没有可供收敛判定的"问题行为")。
    "round_replan": True,
    # 连续 N 个工作回合(用户指令数)没做全局重规划 → 新回合开始时注入提醒
    "round_replan_rounds": 8,
    # 回合里程碑的步数下限:自上次重规划以来至少 N 次调用才可触发(纯寒暄轮不计)
    "round_replan_min_calls": 10,
    # 每 N 次工具调用无条件强制一次全局重规划(单 prompt 马拉松任务也会被抬头)
    "step_replan": True,
    "step_replan_calls": 80,
    # 用户可见性:静默 ≠ 无感。additionalContext 只进 AI 上下文,用户在 UI 里
    # 看不见——"插件到底触发没有"无从感知(实测教训:用户以为插件从没触发)。
    # 开启后:① 每条提醒末尾附呈报指令,要求 AI 在下一次可见回复开头用一行向
    # 用户简报;② 钩子输出信封附 systemMessage(Claude Code / WorkBuddy 类宿主
    # 会直接显示给用户)。时钟锚点与坑位登记属常规注入,不附呈报,避免刷屏。
    "show_to_user": True,
    # 教训登记簿:失败循环自动登记坑位,回合开始时注入 Top 教训,防"认坑后再踩"
    "lessons": True,
    # 坑位 TTL:超过 N 天未被再次踩到的坑位自动淘汰(0=永不淘汰)。
    # 没有它,开发期的测试数据会按 hits 排序永久占据注入名额。
    "lessons_ttl_days": 7,
    # PreToolUse 坑位拦截:命令执行前对照账本,原样重犯或被踩 >= lesson_guard_hits 次硬拦截,首次仅软预警。
    "lesson_guard": True,
    "lesson_guard_hits": 2,
    # ── 第三通道:投递请求 + 独立 watcher（v0.7）──
    # 钩子只写请求单就返回（不阻塞），常驻 watcher 用自己的 key 去审，结论回投后
    # 由下一次钩子事件捎带注入。主 agent 全程不在链路上 → 独立性最强。
    # 默认关闭：它花用户自己的 API 额度，只在升级阶梯末档触发。
    # 契约见 hooks/REVIEW_CHANNEL.md。
    "deliver_review": False,
    "escalate_after_reminders": 3,
    "request_poll_sec": 2,
    "request_ttl_sec": 900,
    "result_ttl_sec": 900,
    "result_settle_calls": 60,
    # ── 自我推进引擎（v0.11）：阶段任务表 DAG + 后台事件消费 + Stop 自动续推 ──
    # auto_advance 默认开，但仅当当前会话存在活跃 plans/plan_<sid>.json 或待消费
    # events/evt_*.json 时生效；普通对话零开销、零干扰。契约见 hooks/AUTO_ADVANCE.md。
    "auto_advance": True,
    "auto_max_continues": 8,
    "auto_max_stage_retries": 2,
    "auto_event_ttl_sec": 900,
    "auto_monitor_idle_sec": 300,
    "auto_monitor_max_events": 100,
}

for _k, _v in _SPEC.items():
    if _k in DEFAULTS:
        DEFAULTS[_k] = _v

BOOL_KEYS = {"enabled", "stop_check", "clock_tick", "llm_review", "edit_foldback", "rewrite_churn", "adaptive", "drift_check", "lessons", "lesson_guard", "clock_tick_backoff", "deliver_review", "round_replan", "step_replan", "show_to_user", "auto_advance"}

REVIEW_SYSTEM = (
    "你是 AI 编码代理的独立行为审查员。主代理看不到你的存在,你只依据给它的任务描述"
    "与最近工具调用记录做判断。判断标准:最近的调用是否持续带来新信息、是否朝着任务"
    "目标推进;同样的命令反复执行、长时间没有任何文件修改、连续失败后仍在重试,都是"
    "空跑迹象。只输出一个 JSON 对象,不要输出任何其他文字:\n"
    '{"verdict":"on-track|drifting|stuck","reason":"一句话依据","suggestion":"一句话建议"}\n'
    "on-track=仍在正轨;drifting=有偏航/空转迹象;stuck=确认空跑或卡死。"
)

VERDICT_LABEL = {"on-track": "仍在正轨", "drifting": "有偏航迹象", "stuck": "空跑确认"}

# 模糊型触发:统计信号可能误报,on-track 短确认有意义。
# 机械证据型(重复/折返/失败循环/结束前审查)的触发条件本身就是"非正轨"的证据,
# 审查者回 on-track 时忽略判定、保留完整静态清单,避免自相矛盾。
FUZZY_KINDS = {"no-output", "long-run"}


def clip_goal(goal, head=120, tail=80):
    """目标截断保两端:约束/禁区通常写在任务描述的尾部。"""
    goal = goal or ""
    if len(goal) <= head + tail:
        return goal
    return goal[:head] + " … " + goal[-tail:]


# 短确认词:这类回复只是"继续推进"的许可,不构成新任务,不能冲掉初始目标。
_SHORT_ACKS = {
    "继续", "好的", "好", "可以", "行", "都做吧", "没问题", "是的", "对",
    "ok", "okay", "yes", "y", "go", "go ahead", "continue", "proceed",
    "sure", "do it",
}
_PUNCT_RX = re.compile(r"[\s\u3000,，。.!！?？~～、:：;；'\"“”‘’()（）\[\]【】]+")


def is_substantive_goal(text):
    """判断一条用户输入是否构成"实质任务指令"。

    空串、以及长度 < 10 且（去标点后）命中短确认词集合的回复都不算实质指令。
    """
    s = (text or "").strip()
    if not s:
        return False
    if len(s) < 10 and _PUNCT_RX.sub("", s).lower() in _SHORT_ACKS:
        return False
    return True


def update_goals(state, text):
    """双层目标维护:initial_goal 保最初实质任务,last_goal 只被实质指令覆盖。"""
    g = (text or "").strip()
    if not g:
        return
    cur_initial = state.get("initial_goal") or ""
    if not cur_initial:
        state["initial_goal"] = g[:400]
    elif not is_substantive_goal(cur_initial) and is_substantive_goal(g):
        # 首轮只是"继续/好的"这类寒暄时,第一条实质指令升级为初始目标
        state["initial_goal"] = g[:400]
    if is_substantive_goal(g) or not (state.get("last_goal") or ""):
        state["last_goal"] = g[:400]

DRIFT_LABEL = {"on-track": "仍在服务主线", "drifting": "子任务喧宾夺主", "stuck": "已明显偏离主线"}

REVIEW_DRIFT_SYSTEM = (
    "你是 AI 编码代理的目标漂移审查员。主代理看不到你的存在。长上下文任务最常见的失败是:"
    "最初为核验某个决定而展开的子任务,做着做着变成了独立目标,喧宾夺主。"
    "你只依据最初任务描述与最近工具调用记录判断:当前行为是否仍在服务最初目标,"
    "还是某个子任务已经扩张成了事实上的新目标。只输出一个 JSON 对象,不要输出任何其他文字:\n"
    '{"verdict":"on-track|drifting|stuck","reason":"一句话:当前行为与最初目标的关系","suggestion":"一句话:如何收束"}\n'
    "on-track=仍在服务主线;drifting=子任务喧宾夺主;stuck=已明显偏离主线。"
)


def adaptive_path():
    return os.path.join(state_dir(), "adaptive.json")


def load_adaptive():
    try:
        with open(adaptive_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_adaptive(stats):
    try:
        with open(adaptive_path(), "w", encoding="utf-8") as f:
            json.dump(stats, f, ensure_ascii=False)
    except Exception:
        pass


def review_channel_dir():
    """第三通道投递区。与 watcher 共用同一目录（见 REVIEW_CHANNEL.md）。"""
    d = os.path.join(state_dir(), "review")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def _id_safe(s):
    return re.sub(r"[^A-Za-z0-9_.-]", "_", str(s))[:160]


def deliver_review_request(cfg, state, now, kind, detail):
    """把一次末档审查投递出去（第三通道）。返回 request_id 或 None。

    只在升级阶梯到 escalate_after_reminders 时才可能被调用（由调用点把关）。
    幂等：同一 request_id 的请求单若已存在则跳过。
    """
    if not cfg.get("deliver_review"):
        return None
    if not (cfg.get("llm_api_key") or "").strip():
        return None
    sid = state.get("session_id", "default")
    rid = "%s-%s-%s" % (_id_safe(sid), state.get("tool_calls", 0), kind)
    path = os.path.join(review_channel_dir(), "req_%s.json" % _id_safe(rid))
    if os.path.exists(path):
        return rid  # 已投递，幂等
    req = {
        "v": 1,
        "request_id": rid,
        "session_id": sid,
        "kind": kind,
        "detail": detail,
        "created_at": now,
        "tool_calls": state.get("tool_calls", 0),
        "prompt_resets": state.get("prompt_resets", 0),
        "goal_snapshot": clip_goal(state.get("last_goal")),
        "system": REVIEW_SYSTEM,
        "material": build_review_material(state, cfg, now, kind, detail),
    }
    try:
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(req, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except Exception:
        return None
    return rid


def take_review_results(state, cfg, now):
    """扫投递区取回结论。返回待注入文本列表（可能为空）。

    三道闸（见 REVIEW_CHANNEL.md）：场景指纹 / 过期 / 步数。
    不过闸的**只删文件不注入**。
    """
    d = review_channel_dir()
    texts = []
    try:
        names = os.listdir(d)
    except Exception:
        return texts
    sid = state.get("session_id", "default")
    for name in names:
        if not (name.startswith("res_") and name.endswith(".json")):
            continue
        p = os.path.join(d, name)
        try:
            with open(p, encoding="utf-8") as f:
                res = json.load(f)
        except Exception:
            _safe_rm(p)
            continue
        if not isinstance(res, dict):
            _safe_rm(p)
            continue
        # 不属于本会话的结论不要碰（可能是另一个会话的）
        if res.get("session_id") and str(res["session_id"]) != str(sid):
            continue
        # 闸1: 场景指纹——用户换过指令则结论作废
        if res.get("prompt_resets", 0) != state.get("prompt_resets", 0):
            _safe_rm(p)
            continue
        # 闸2: 过期
        try:
            finished_at = float(res.get("finished_at", 0))
        except (TypeError, ValueError):
            _safe_rm(p)
            continue
        if not math.isfinite(finished_at):
            _safe_rm(p)
            continue
        if now - float(res.get("finished_at", 0)) > cfg.get("result_ttl_sec", 900):
            _safe_rm(p)
            continue
        # 闸3: 步数——结论对应几十步前的现场，AI 走远了
        steps_back = state.get("tool_calls", 0) - int(res.get("tool_calls", 0))
        if steps_back > cfg.get("result_settle_calls", 60):
            _safe_rm(p)
            continue
        if res.get("verdict") == "error":
            _safe_rm(p)  # 失败不注入，静默丢弃（可观测性靠 watcher.log）
            continue
        texts.append(format_review_result(res, max(0, steps_back), cfg))
        _safe_rm(p)
    return texts


def _safe_rm(path):
    try:
        os.remove(path)
    except Exception:
        pass


def format_review_result(res, steps_back, cfg=None):
    """把结论格式化成注入文本。必须标注场景，不能只说'N 步前'。"""
    label = VERDICT_LABEL.get(res.get("verdict", ""), res.get("verdict", ""))
    lines = [
        "🎯 【AI 抬头 · 独立审查者】判定: " + label,
        "该结论基于 %d 步前「%s」的现场。" % (steps_back, (res.get("detail") or "未知触发")[:60]),
        "漂移表现: " + (res.get("reason") or "(未给出)"),
        "收束建议: " + (res.get("suggestion") or "(未给出)"),
        "请对照最初任务,决定:把当前子任务收敛回主线 / 明确其为目标之一并告知用户 / 放弃。",
    ]
    rl = report_line(cfg) if cfg is not None else ""
    if rl:
        lines.append(rl)
    return "\n".join(lines)


# ─────────────────────────────────────────────────────────────────────────────
# 自我推进引擎（v0.11）：阶段任务表 DAG + 后台/Monitor 事件消费 + Stop 自动续推
# 契约见 hooks/AUTO_ADVANCE.md。与 lookup_runner.py / index.js 共用 state_dir()。
# ─────────────────────────────────────────────────────────────────────────────

def auto_plans_dir():
    d = os.path.join(state_dir(), "plans")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def auto_events_dir():
    d = os.path.join(state_dir(), "events")
    try:
        os.makedirs(d, exist_ok=True)
    except Exception:
        pass
    return d


def auto_plan_path(sid):
    return os.path.join(auto_plans_dir(), "plan_%s.json" % _id_safe(sid))


def load_auto_plan(sid):
    p = auto_plan_path(sid)
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as f:
            plan = json.load(f)
        if isinstance(plan, dict) and plan.get("v") == 1 and isinstance(plan.get("stages"), list):
            return plan
    except Exception:
        pass
    return None


def save_auto_plan(sid, plan):
    p = auto_plan_path(sid)
    tmp = "%s.tmp.%d.%s" % (p, os.getpid(), uuid.uuid4().hex[:8])
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(plan, f, ensure_ascii=False, indent=1)
        os.replace(tmp, p)
        return True
    except Exception:
        _safe_rm(tmp)
        return False


def evaluate_auto_plan(plan, cfg):
    """评估 DAG 任务表，返回 (action, stage_or_none, reason)。

    action: done | advance | confirm | blocked | inactive | wait_deps
    """
    if not isinstance(plan, dict) or plan.get("status") != "active":
        return "inactive", None, "inactive"
    stages = plan.get("stages") or []
    if not stages:
        return "done", None, "no stages"
    default_retries = int(cfg.get("auto_max_stage_retries", 2))
    completed = {s.get("id") for s in stages if s.get("status") == "completed"}
    if len(completed) == len(stages):
        return "done", None, "all stages completed"
    for s in stages:
        if s.get("status") == "blocked":
            return "blocked", s, s.get("note") or ("阶段 %s 已阻塞" % s.get("name", s.get("id")))
        if s.get("status") == "failed":
            limit = int(s.get("max_retries", default_retries))
            if int(s.get("retries", 0)) >= limit:
                return "blocked", s, "阶段 %s 失败重试已达上限 (%d/%d)" % (
                    s.get("name", s.get("id")), int(s.get("retries", 0)), limit)
    for s in stages:
        st = s.get("status", "pending")
        if st == "in_progress":
            if s.get("require_confirm"):
                return "confirm", s, "阶段 %s 需要用户确认" % s.get("name", s.get("id"))
            return "advance", s, "继续阶段 %s" % s.get("name", s.get("id"))
        if st in ("pending", "failed"):
            deps = s.get("depends_on") or []
            if all(d in completed for d in deps):
                if s.get("require_confirm"):
                    return "confirm", s, "阶段 %s 执行前需要用户确认" % s.get("name", s.get("id"))
                return "advance", s, "进入阶段 %s" % s.get("name", s.get("id"))
    return "wait_deps", None, "无就绪阶段（依赖未满足）"


def take_auto_events(state, cfg, now):
    """扫 events/ 取回属于本会话且未过期的后台/Monitor 事件，消费后删除。"""
    if not cfg.get("enabled") or not cfg.get("auto_advance"):
        return []
    d = auto_events_dir()
    try:
        names = os.listdir(d)
    except Exception:
        return []
    sid = state.get("session_id", "default")
    ttl = float(cfg.get("auto_event_ttl_sec", 900))
    events = []
    for name in names:
        if not (name.startswith("evt_") and name.endswith(".json")):
            continue
        p = os.path.join(d, name)
        try:
            with open(p, encoding="utf-8") as f:
                evt = json.load(f)
        except Exception:
            _safe_rm(p)
            continue
        if not isinstance(evt, dict):
            _safe_rm(p)
            continue
        if evt.get("session_id") and str(evt["session_id"]) != str(sid):
            continue
        created_at = evt.get("created_at")
        try:
            created_f = float(created_at)
        except Exception:
            _safe_rm(p)
            continue
        if now - created_f > ttl:
            _safe_rm(p)
            continue
        events.append(evt)
        _safe_rm(p)
    events.sort(key=lambda e: float(e.get("created_at", 0)))
    return events


def format_auto_events(events):
    if not events:
        return ""
    lines = ["⚡ 【AI 抬头 · 自我推进事件】收到 %d 条后台/Monitor 事件:" % len(events)]
    for e in events[:10]:
        kind = e.get("kind", "event")
        stage = e.get("stage") or ""
        prefix = "[%s%s] " % (kind, ("/" + stage) if stage else "")
        body = e.get("summary") or e.get("line") or kind
        extra = ""
        if e.get("log_path"):
            extra = " (日志: %s)" % e["log_path"]
        lines.append("- %s%s%s" % (prefix, body[:180], extra))
    if len(events) > 10:
        lines.append("- … 其余 %d 条已折叠，请直接查看对应日志。" % (len(events) - 10))
    lines.append("→ 请依据以上事件推进下一阶段、处理失败或更新任务表状态。")
    return "\n".join(lines)


def format_plan_anchor(plan, cfg):
    if not isinstance(plan, dict) or plan.get("status") != "active":
        return ""
    stages = plan.get("stages") or []
    done = sum(1 for s in stages if s.get("status") == "completed")
    action, stage, reason = evaluate_auto_plan(plan, cfg)
    nxt = ""
    if stage:
        nxt = "，当前/下一阶段: [%s] %s" % (stage.get("id"), stage.get("name"))
    return "🚀 【AI 抬头 · 自我推进任务表】进度 %d/%d（%s%s）。完成后请用 lookup_runner.py plan advance 更新阶段状态。" % (
        done, len(stages), action, nxt)


def build_auto_advance_prompt(state, cfg, plan, stage, events):
    parts = []
    if events:
        parts.append(format_auto_events(events))
    cont = state.get("auto_continues", 0)
    max_cont = int(cfg.get("auto_max_continues", 8))
    if isinstance(plan, dict) and stage is not None:
        stages = plan.get("stages") or []
        done = sum(1 for s in stages if s.get("status") == "completed")
        lines = [
            "🚀 【AI 抬头 · 自我推进】自动续推 (%d/%d)，任务表进度 %d/%d。" % (
                cont, max_cont, done, len(stages)),
            "下一阶段: [%s] %s (当前状态: %s)" % (
                stage.get("id"), stage.get("name"), stage.get("status")),
        ]
        if stage.get("command"):
            lines.append("参考命令: `%s`" % stage["command"])
        if stage.get("done_when"):
            lines.append("验收标准: %s" % stage["done_when"])
        if stage.get("status") == "failed":
            limit = int(stage.get("max_retries", cfg.get("auto_max_stage_retries", 2)))
            lines.append("重试进度: 第 %d/%d 次失败后重试——请先分析根因、调整参数/方案后再执行，勿原样重跑。" % (
                int(stage.get("retries", 0)), limit))
        lines.append("→ 请直接推进该阶段；完成后执行 `lookup_runner.py plan advance --stage %s --status completed`，若遇阻塞请标记 `blocked` 并向用户汇报。" % stage.get("id"))
        parts.append("\n".join(lines))
    elif events:
        parts.append("🚀 【AI 抬头 · 自我推进】自动续推 (%d/%d)：后台事件已到达，请根据事件继续推进后续步骤。" % (
            cont, max_cont))
    rl = report_line(cfg)
    if rl:
        parts.append(rl)
    return "\n\n".join(p for p in parts if p)


def kind_cooldown(cfg, kind, base):
    """按该类提醒的历史有效率调整冷却:无效(<30%)翻倍降噪,有效(>70%)缩短到 3/4。"""
    if not cfg.get("adaptive"):
        return base
    stats = load_adaptive().get(kind)
    if not stats or stats.get("fired", 0) < cfg["adaptive_warmup"]:
        return base
    rate = stats["effective"] / max(1, stats["fired"])
    if rate < cfg["adaptive_low_rate"]:
        return min(base * cfg["adaptive_backoff_mult"], base * cfg["adaptive_backoff_cap"])
    if rate > cfg["adaptive_high_rate"]:
        return max(base * cfg["adaptive_tighten_mult"], cfg["adaptive_tighten_floor_sec"])
    return base


def evaluate_pending(state, cfg):
    """提醒发出 10 次调用后结算有效性:期间出现修改/失败停止/命令模式变化都算有效。"""
    pending = state.get("pending_reminders", [])
    if not pending:
        return
    remaining = []
    changed = False
    to_settle = []
    for p in pending:
        if state["tool_calls"] - p["calls_at"] < cfg["settle_after_calls"]:
            remaining.append(p)
            continue
        to_settle.append(p)
    if to_settle:
        # 一次读、一次写:避免循环内重复 load/save(并发下会互相覆盖丢计数)。
        stats = load_adaptive()
        for p in to_settle:
            effective = _is_effective(state, p)
            s = stats.setdefault(p["kind"], {"fired": 0, "effective": 0})
            s["fired"] = s.get("fired", 0) + 1
            if effective:
                s["effective"] = s.get("effective", 0) + 1
        save_adaptive(stats)
        changed = True
    if changed or remaining != pending:
        state["pending_reminders"] = remaining


def _is_effective(state, p):
    """按触发类型判断"提醒是否真的改变了行为"，而不是笼统看有没有编辑。"""
    kind = p["kind"]
    if kind in ("repeat-cmds", "exact-repeat"):
        cur = state.get("recent_cmds", [])
        return bool(cur) and cur[-1]["n"] != p.get("norm", "")
    if kind == "fail-loop":
        # fail_streak 会被任意一次成功清零,结算时几乎恒 0,不能作判据;
        # 用累计失败数(total_failures 只增不清)对比快照,判"提醒后是否还有新失败"。
        return state.get("total_failures", 0) == p.get("fails_at", -1)
    if kind == "rewrite-churn":
        return not state.get("rewrite_churn_hit")
    if kind in ("no-output", "long-run", "edit-foldback"):
        return state["edits"] - p["edits_at"] > 0
    return (state["edits"] - p["edits_at"] > 0) or state["fail_streak"] == 0


def lessons_path():
    return os.path.join(state_dir(), "lessons.json")


def _lessons_alive(lessons, ttl_days):
    """按 TTL 过滤掉过期的坑位;last_seen 缺失/损坏的条目视为过期。"""
    if ttl_days <= 0:
        return [e for e in lessons if isinstance(e, dict)]
    deadline = time.time() - ttl_days * 86400
    return [e for e in lessons
            if isinstance(e, dict) and e.get("last_seen", 0) >= deadline]


def register_lesson(pattern, correction, cfg=None, raw="", edits_at=None):
    """登记/累加一条坑位教训;同模式合并,hits 记录被踩次数。
    写入时顺带按 TTL 淘汰过期坑位,账本不会只增不减。

    edits_at:登记当时的编辑计数。命中拦截时若当前 edits 已超过它,
    说明期间改过代码——这是"修复后验证",应降级为软预警而非硬拦截。
    """
    if not pattern:
        return
    try:
        with open(lessons_path(), encoding="utf-8") as f:
            lessons = json.load(f)
        lessons = lessons if isinstance(lessons, list) else []
    except Exception:
        lessons = []
    lessons = _lessons_alive(lessons, (cfg or {}).get("lessons_ttl_days", 0))
    clean_raw = raw_cmd(raw) if raw else ""
    for entry in lessons:
        if entry.get("pattern") == pattern:
            entry["hits"] = entry.get("hits", 1) + 1
            entry["correction"] = correction
            entry["last_seen"] = time.time()
            if clean_raw:
                entry["last_raw"] = clean_raw
            if edits_at is not None:
                entry["edits_at"] = int(edits_at)
            break
    else:
        item = {"pattern": pattern, "correction": correction,
                "hits": 1, "last_seen": time.time()}
        if clean_raw:
            item["last_raw"] = clean_raw
        if edits_at is not None:
            item["edits_at"] = int(edits_at)
        lessons.append(item)
    lessons.sort(key=lambda e: -e.get("hits", 1))
    try:
        with open(lessons_path(), "w", encoding="utf-8") as f:
            json.dump(lessons[:50], f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def redeem_lesson(cmd, cfg=None):
    """命令执行成功 → 对应坑位扣减一次;扣到 0 即移除,账本不再只进不出。

    仅在该 pattern 确实命中账本时才写回,普通成功命令不产生额外磁盘写。
    """
    n = norm_cmd(cmd)
    if not n or not (cfg or {}).get("lessons", True):
        return
    try:
        with open(lessons_path(), encoding="utf-8") as f:
            lessons = json.load(f)
        lessons = lessons if isinstance(lessons, list) else []
    except Exception:
        return
    changed = False
    kept = []
    for entry in lessons:
        if isinstance(entry, dict) and entry.get("pattern") == n:
            changed = True
            entry.pop("last_raw", None)
            entry["hits"] = entry.get("hits", 1) - 1
            if entry["hits"] <= 0:
                continue
        kept.append(entry)
    if not changed:
        return
    try:
        with open(lessons_path(), "w", encoding="utf-8") as f:
            json.dump(kept, f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def _guard_action(action, entry, current_edits):
    """硬拦截降级:命中坑位后若已发生新的编辑,判定为"修复后验证",只软预警。

    current_edits 为 None(调用方未提供)或账本未记录 edits_at 时行为不变,
    保证既有单测探针语义不被改写。
    """
    if action != "block" or current_edits is None:
        return action
    edits_at = entry.get("edits_at") if isinstance(entry, dict) else None
    if edits_at is None:
        return action
    if current_edits > edits_at:
        return "warn"
    return action


def check_lesson_guard(cmd, cfg=None, current_edits=None):
    """命令执行前对照教训登记簿:
      - 原样命令(last_raw)再次执行,或同一模式累计失败循环 >= lesson_guard_hits 次 → ("block", entry)
      - 期间已编辑过文件(编辑解锁) → 降级 ("warn", entry)
      - 仅归一化模式命中但已改过参数/脚本序号且未达硬拦截阈值 → ("warn", entry)
      - 未命中或开关关闭 → (None, None)
    """
    cfg = cfg or {}
    if not cfg.get("enabled", True) or not cfg.get("lessons", True) or not cfg.get("lesson_guard", True):
        return None, None
    n = norm_cmd(cmd)
    r = raw_cmd(cmd)
    if not n and not r:
        return None, None
    try:
        with open(lessons_path(), encoding="utf-8") as f:
            lessons = json.load(f)
        alive = _lessons_alive(lessons if isinstance(lessons, list) else [],
                               cfg.get("lessons_ttl_days", 0))
    except Exception:
        return None, None
    guard_hits = max(1, int(cfg.get("lesson_guard_hits", 2)))
    for entry in alive:
        last_raw = entry.get("last_raw") or ""
        if r and last_raw and r == last_raw:
            return _guard_action("block", entry, current_edits), entry
        if n and entry.get("pattern") == n:
            if entry.get("hits", 1) >= guard_hits:
                return _guard_action("block", entry, current_edits), entry
            return "warn", entry
    return None, None


def top_lessons(n=3, cfg=None):
    try:
        with open(lessons_path(), encoding="utf-8") as f:
            lessons = json.load(f)
        alive = _lessons_alive(lessons if isinstance(lessons, list) else [],
                               (cfg or {}).get("lessons_ttl_days", 0))
        return alive[:n]
    except Exception:
        return []


def lessons_text(state, cfg=None):
    lessons = top_lessons(3, cfg)
    if not lessons:
        return None
    # 内容没变就不重复注入(每 5 个回合强制重注一次,防上下文压缩后丢失)
    sig = "|".join("{}x{}".format(e["pattern"], e.get("hits", 1)) for e in lessons)
    count = state.get("prompt_resets", 0)
    if state.get("lessons_sig") == sig and count % 5 != 0:
        return None
    state["lessons_sig"] = sig
    lines = ["📚 【AI 抬头 · 已知坑位】请勿重复:"]
    for i, e in enumerate(lessons, 1):
        lines.append("{i}. [{hits} 次] {p} —— {c}".format(
            i=i, hits=e.get("hits", 1), p=e["pattern"], c=e.get("correction", "")))
    return "\n".join(lines)


def _extract_path(ti):
    if not isinstance(ti, dict):
        return ""
    for k in _PATH_KEYS:
        v = ti.get(k)
        if v:
            return str(v)
    return ""


def record_edit_hash(state, cfg, data):
    """记录 Edit/Write 后文件内容的短 hash;内容回到先前见过的状态 → 折返(返回 True)。"""
    ti = data.get("tool_input") or data.get("toolInput") or {}
    path = _extract_path(ti)
    if not path:
        return False
    path = os.path.abspath(str(path))
    try:
        with open(path, "rb") as f:
            h = hashlib.md5(f.read()).hexdigest()[:12]
    except Exception:
        return False
    hashes = state.setdefault("file_hashes", {})
    seen = hashes.setdefault(path, [])
    hit = len(seen) >= 1 and h in seen[:-1]
    seen.append(h)
    hashes[path] = seen[-cfg["foldback_window"]:]
    if len(hashes) > 16:
        for k in list(hashes)[:-16]:
            hashes.pop(k, None)
    return hit


def record_edit_churn(state, cfg, data, now):
    """记录同文件短窗口编辑时间戳;在 rewrite_churn_window_sec 内达 rewrite_churn_count 次 → 高频重写。

    针对 Issue #1 盲区:流式输出损坏后反复重写同一文件,每次内容都是新垃圾导致折返指纹永不命中,
    且 edits 持续增长掩盖了空跑。命中后清空该文件窗口防连环刷屏。
    """
    win = cfg.get("rewrite_churn_window_sec", 0)
    limit = cfg.get("rewrite_churn_count", 0)
    if win <= 0 or limit <= 0:
        return None
    ti = data.get("tool_input") or data.get("toolInput") or {}
    path = _extract_path(ti)
    if not path:
        return None
    norm_p = os.path.abspath(str(path))
    table = state.setdefault("file_edit_times", {})
    cutoff = now - win
    times = [ts for ts in table.get(norm_p, []) if ts >= cutoff]
    times.append(now)
    table[norm_p] = times[-max(limit, 16):]
    if len(table) > 16:
        for k in list(table)[:-16]:
            table.pop(k, None)
    if len(times) >= limit:
        table[norm_p] = []
        return (str(path)[:120], len(times))
    return None


def load_config():
    """默认值 ← 插件根 config.json ← ~/.zcode/ai-look-up.json ← 项目 .zcode/ai-look-up.json ← LOOKUP_* 环境变量"""
    cfg = dict(DEFAULTS)
    candidates = []
    plugin_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    candidates.append(os.path.join(plugin_root, "config.json"))
    candidates.append(os.path.expanduser("~/.zcode/ai-look-up.json"))
    candidates.append(os.path.join(os.getcwd(), ".zcode", "ai-look-up.json"))
    for path in candidates:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                for k in DEFAULTS:
                    if k in data:
                        cfg[k] = data[k]
        except Exception:
            pass
    for k in DEFAULTS:
        raw = os.environ.get("LOOKUP_" + k.upper())
        if raw is None or raw == "":
            continue
        try:
            if k in BOOL_KEYS:
                cfg[k] = raw.strip().lower() in ("1", "true", "yes", "on")
            elif isinstance(DEFAULTS[k], bool):
                cfg[k] = raw.strip().lower() in ("1", "true", "yes", "on")
            elif isinstance(DEFAULTS[k], int):
                cfg[k] = int(float(raw))
            elif isinstance(DEFAULTS[k], float):
                cfg[k] = float(raw)
            else:
                cfg[k] = raw
        except Exception:
            pass
    return cfg


def read_stdin_json():
    try:
        raw = sys.stdin.read()
        if raw and raw.strip():
            return json.loads(raw)
    except Exception:
        pass
    return {}


def state_dir():
    base = os.environ.get("LOOKUP_STATE_DIR") or os.path.join(
        tempfile.gettempdir(), "zcode-ai-look-up"
    )
    os.makedirs(base, exist_ok=True)
    return base


def session_id(data, argv):
    sid = ""
    if isinstance(data, dict):
        sid = data.get("session_id") or data.get("sessionId") or ""
    if not sid:
        sid = os.environ.get("CLAUDE_SESSION_ID") or os.environ.get("ZCODE_SESSION_ID") or ""
    if not sid and "--session" in argv:
        i = argv.index("--session")
        if i + 1 < len(argv):
            sid = argv[i + 1]
    sid = str(sid).strip() or "default"
    return re.sub(r"[^A-Za-z0-9_.-]", "_", sid)[:120]


def state_path(sid):
    return os.path.join(state_dir(), sid + ".json")


def new_state(sid, now):
    return {
        "v": 1,
        "session_id": sid,
        "started_at": now,
        "last_event_at": now,
        "tool_calls": 0,
        "by_tool": {},
        "edits": 0,
        "edits_since_reminder": 0,
        "calls_since_reminder": 0,
        "calls_at_stretch_start": 0,
        "fail_streak": 0,
        # 夹心式失败：同一归一化命令在"无文件修改、无该命令成功"期间的连败，
        # 以及两次失败之间穿插的只读成功段数。用于识别 Fail→Read→Fail→Read→Fail。
        "cmd_fail_norm": "",
        "cmd_fail_streak": 0,
        "cmd_fail_interleaves": 0,
        "last_was_cmd_fail": False,
        "total_failures": 0,
        "recent_cmds": [],
        "reminders": 0,
        "last_reminder_at": 0.0,
        "last_fail_reminder_at": 0.0,
        "last_trigger": "",
        "stop_blocks": 0,
        "prompt_resets": 0,
        "last_clock_tick_at": 0.0,
        "clock_ticks": 0,
        "clock_interval": 0,
        "recent_log": [],
        # 双层目标：initial_goal 是会话最初的实质任务（不被"继续/好的"冲掉），
        # last_goal 是当前指令。审查材料优先用前者，后者仅在实质指令时覆盖。
        "initial_goal": "",
        "last_goal": "",
        "reviews": 0,
        "lessons_sig": "",
        "file_hashes": {},
        "file_edit_times": {},
        "pending_reminders": [],
        "drift_checks": 0,
        "last_drift_at": 0.0,
        "calls_at_last_drift": 0,
        "replan_rounds": 0,
        "calls_at_replan": 0,
        "replans": 0,
        "auto_continues": 0,
    }


def load_state(sid, now):
    try:
        with open(state_path(sid), encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict) or state.get("v") != 1:
            raise ValueError("bad state")
    except Exception:
        return new_state(sid, now)
    for k, v in new_state(sid, now).items():
        state.setdefault(k, v)
    return state


def _warn(msg):
    """异常路径的诊断出口：一律走 stderr，不污染 hook 的 stdout 协议。"""
    try:
        sys.stderr.write("[lookup] %s\n" % msg)
        sys.stderr.flush()
    except Exception:
        pass


def save_state(sid, state):
    """原子落盘。Windows 上 os.replace 会撞并发句柄的共享冲突，必须重试到
    真的写进去为止——旧实现 3 次失败就 `return`，等于静默丢一次状态更新：
    CI 上只表现为「计数少 1」，现场什么都没留下。
    """
    tmp = None
    try:
        target = state_path(sid)
        # 每进程独立临时名：无锁降级路径下两个进程不会互相踩同一个 .tmp。
        tmp = "%s.tmp.%d.%s" % (target, os.getpid(), uuid.uuid4().hex[:8])
        data = json.dumps(state, ensure_ascii=False, indent=1)
        last = None
        for attempt in range(6):
            try:
                with open(tmp, "w", encoding="utf-8") as f:
                    f.write(data)
                os.replace(tmp, target)
                return
            except OSError as e:
                last = e
                time.sleep(min(0.3, 0.02 * (2 ** attempt)))
        _warn("save_state: 重试 6 次仍写不进 %s（本次更新丢失）: %r" % (target, last))
    except Exception as e:
        _warn("save_state: 异常 %r" % (e,))
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


class state_lock(object):
    """跨进程文件锁：保护「load → 处理 → save」整段，避免并发钩子互相覆盖状态。

    P2-1：钩子是独立短命进程，多个事件可能并发落到同一 <sid>.json；
    没有锁时后写的会整体覆盖先写的（实测 20 并发只保住 7~9 次记录）。

    设计要点：
      * 锁文件**常驻**，互斥由 OS 锁提供：Windows 用 msvcrt 字节锁，
        POSIX 用 flock。持锁期间句柄一直打开，进程退出/崩溃由内核自动释放。
      * 不再 create/remove/rename 锁文件：那套方案在 Windows 上会被等待者的
        读句柄卡住 DeleteFile（锁泄漏），stale rename 又有把活锁抢走的窗口。
        CI windows 的 20 并发偶发丢更新正是这两处叠加。
      * 锁内容 = `pid:token` 仅用于心跳归属判断和诊断，不承担互斥。
      * 有界等待：拿不到锁最多等 wait 秒就放行，绝不卡住会话（可用性优先）。

    ★ v0.8 心跳：持锁者定期重写 token 刷新 mtime。若超过 STALE_AFTER 没有
    心跳，保留旧语义允许超时接管（防 holder 假死）；正常并发由 OS 锁互斥，
    不会走到这条路径。
    """

    STALE_AFTER = 15.0     # 心跳超过这么久没更新，即可安全接管
    HEARTBEAT_SEC = 5.0    # 心跳间隔（须显著小于 STALE_AFTER，留冗余）
    LOCK_OFFSET = 1024     # Windows 字节锁避开 token 区，等待者仍能读 token

    def __init__(self, sid, wait=None):
        self.path = state_path(sid) + ".lock"
        if wait is None:
            try:
                wait = float(os.environ.get("LOOKUP_LOCK_WAIT", "2.0"))
            except Exception:
                wait = 2.0
        self.wait = wait
        self.token = "%d:%s" % (os.getpid(), uuid.uuid4().hex)
        self.acquired = False
        self.degraded = False     # True = 超时后无锁执行（会丢更新，仅保可用性）
        self._os_locked = False   # True = 真正持有内核文件锁（区分 stale 超时接管）
        self._fd = None           # 持锁期间保持打开；进程死亡由内核释放锁
        self._hb_stop = threading.Event()
        self._hb_thread = None

    def _holder_token(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                return (f.read() or "").strip()
        except Exception:
            return ""

    def _write_owner(self):
        """经自己的句柄写 token；写操作同时刷新 mtime，兼作心跳。"""
        if self._fd is None:
            return
        try:
            os.lseek(self._fd, 0, os.SEEK_SET)
            os.ftruncate(self._fd, 0)
            os.write(self._fd, self.token.encode("ascii"))
            # Windows/NTFS 会缓存 mtime 到句柄关闭；flush 后等待者才能看到心跳。
            os.fsync(self._fd)
        except OSError:
            pass

    def heartbeat(self):
        """刷新锁文件 mtime，告诉等待者"我还活着"。只在自己仍持有锁时刷。"""
        if not self.acquired:
            return
        # 被超时接管后 token 已换代，不能给新持有者的锁续命。
        # 不永久停线程：若只是读到写入中的空内容，下一轮还能恢复。
        if self._holder_token() != self.token:
            return
        self._write_owner()

    def _start_heartbeat(self):
        def _loop():
            # wait(x) 在 stop 被 set 时立即返回，因此这里天然随 __exit__ 退出。
            while not self._hb_stop.wait(self.HEARTBEAT_SEC):
                self.heartbeat()
        t = threading.Thread(target=_loop, name="state-lock-hb", daemon=True)
        t.start()
        self._hb_thread = t

    def _stop_heartbeat(self):
        self._hb_stop.set()
        t = self._hb_thread
        if t is not None:
            try:
                t.join(timeout=1.0)
            except Exception:
                pass
            self._hb_thread = None

    def _try_os_lock(self):
        """对持久锁文件加 OS 锁。进程退出/崩溃时由内核自动释放。"""
        if self._fd is None:
            self._fd = os.open(self.path, os.O_CREAT | os.O_RDWR |
                               getattr(os, "O_BINARY", 0))
        os.lseek(self._fd, self.LOCK_OFFSET, os.SEEK_SET)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(self._fd, msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(self._fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self._os_locked = True

    def _is_stale(self):
        """只有心跳超时才算失效；进程死亡由 OS 锁自动释放，不靠 PID 猜测。"""
        try:
            return time.time() - os.path.getmtime(self.path) > self.STALE_AFTER
        except OSError:
            return False

    def _degrade(self, why):
        """超时降级：不卡会话（可用性优先），但必须留痕。"""
        self.degraded = True
        if self.wait >= 5.0 or os.environ.get("LOOKUP_LOCK_DEBUG"):
            _warn("state_lock: %s（wait=%.1fs），降级为无锁执行" % (why, self.wait))
        return self

    def __enter__(self):
        deadline = time.time() + max(0.0, self.wait)
        while True:
            try:
                self._try_os_lock()
                self.acquired = True
                self._write_owner()
                self._start_heartbeat()      # ★ v0.8：持锁期间持续刷 mtime
                return self
            except OSError:
                if self._is_stale():
                    # 保留 v0.8 语义：持锁者超过 STALE_AFTER 没心跳，允许接管。
                    # 正常并发永远走不到这里（OS 锁已互斥，进程死亡自动解锁）。
                    self.acquired = True
                    self._write_owner()
                    self._start_heartbeat()  # 接管者也要续心跳
                    return self
                if time.time() >= deadline:
                    return self._degrade("等待超时")
                # 抖动退避，避免所有等待者同相位敲打慢盘/杀软。
                time.sleep(0.02 + random.uniform(0.0, 0.03))

    def __exit__(self, *exc):
        if not self.acquired:
            return False
        self._stop_heartbeat()               # ★ v0.8：先停心跳，再删锁
        fd, self._fd = self._fd, None
        was_os_locked, self._os_locked = self._os_locked, False
        if fd is not None:
            if was_os_locked:
                try:
                    os.lseek(fd, self.LOCK_OFFSET, os.SEEK_SET)
                    if os.name == "nt":
                        import msvcrt
                        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                    else:
                        import fcntl
                        fcntl.flock(fd, fcntl.LOCK_UN)
                except OSError:
                    pass
            try:
                os.close(fd)
            except OSError:
                pass
        return False


def reset_stretch(state, cfg, now):
    """开启新的工作时段:重置回合内的节奏计数,保留会话累计。

    P2-2：`reminders` 也必须在这里清零。原实现只加不减，同一会话累计 12 次后
    配额永久耗尽——用户开新任务也不再有任何提醒（新任务静默失守）。
    配额的本意是「单个回合内别刷屏」,不是「整个会话只能用 12 次」。
    """
    state["started_at"] = now
    state["calls_at_stretch_start"] = state["tool_calls"]
    state["calls_since_reminder"] = 0
    state["edits_since_reminder"] = 0
    state["fail_streak"] = 0
    state["cmd_fail_norm"] = ""
    state["cmd_fail_streak"] = 0
    state["cmd_fail_interleaves"] = 0
    state["last_was_cmd_fail"] = False
    state["recent_cmds"] = []
    state["clock_interval"] = 0
    state["reminders"] = 0
    state["auto_continues"] = 0
    # 注意:这里绝不能动 last_reminder_at / last_fail_reminder_at。
    # 证据窗口(上面清零的那些)已经保证新回合不可能"立刻触发",而把冷却基准
    # 拉到 now 会给每个新回合装填一个完整的 cooldown_sec 静默窗——回合开头
    # 5 分钟内的空跑全部漏报(e2e 场景 A 实测)。


def extract_cmd(data):
    ti = data.get("tool_input")
    if ti is None:
        ti = data.get("toolInput")
    if isinstance(ti, str):
        return ti.strip()
    if isinstance(ti, dict):
        for k in _CMD_KEYS:
            v = ti.get(k)
            if isinstance(v, str):
                return v
    return ""


_SEARCH_ONLY_TOOLS = {"grep", "glob", "webfetch", "websearch", "search",
                      "grep_search", "find_by_name", "find_files"}
_READ_TOOLS = {"read", "read_file", "view_file"}
_RANGE_KEYS = ("offset", "limit", "start_line", "end_line", "StartLine", "EndLine")


def non_shell_repeat_sig(tool, data):
    """非 Shell 只读工具的重复签名:(norm, raw);无法判定重复时返回 ("", "")。

    只对两类调用生效:
      A) 搜索/网络/查询类(Grep/Glob/WebFetch/...) —— 按查询主体判重;
      B) 带显式行号范围的 Read —— 按 文件+区间 判重。
    裸 Read(仅 file_path)刻意不参与:它是各宿主里最常见的"推进步数"垫脚调用,
    纳入判重会让所有正常浏览都误报空转。
    """
    ti = data.get("tool_input") or data.get("toolInput") or {}
    if not isinstance(ti, dict):
        return "", ""
    t_low = str(tool or "").lower()
    if t_low in _SEARCH_ONLY_TOOLS:
        q = ti.get("pattern") or ti.get("query") or ti.get("url") or ti.get("path") or ""
        if not q:
            return "", ""
        norm = "%s:%s" % (t_low, raw_cmd(str(q)).lower()[:80])
        try:
            dumped = json.dumps(ti, sort_keys=True, ensure_ascii=False)
        except Exception:
            dumped = str(q)
        raw = "%s:%s" % (t_low, raw_cmd(dumped))
        return norm, raw
    if t_low in _READ_TOOLS:
        if not any(ti.get(k) is not None and ti.get(k) != "" for k in _RANGE_KEYS):
            return "", ""
        p = _extract_path(ti).replace("\\", "/").lower()
        if not p:
            return "", ""
        rng = ",".join("%s=%s" % (k, ti[k]) for k in _RANGE_KEYS if ti.get(k) is not None)
        sig = "read:%s#%s" % (p, rng)
        return sig, sig
    return "", ""


_SCRIPT_EXTS = _SPEC.get("script_extensions", ["py", "js", "ts", "mjs", "cjs", "sh", "ps1", "bat"])
SCRIPT_RX = re.compile(r"\.(?:" + "|".join(map(re.escape, _SCRIPT_EXTS)) + r")$", re.I)
INTERPRETERS = set(_SPEC.get("interpreters",
                             ["python", "python3", "py", "node", "bash", "sh", "pwsh", "powershell", "perl", "ruby"]))
SEQ_RX = re.compile(r"[\d_-]+(?=\.\w+$)")
_INLINE_FLAGS = {"-c", "-m", "-e", "-p", "--eval", "--print"}


def norm_cmd(cmd):
    """把一条命令归一化成"程序 + 目标主体",用于识别换汤不换药的重复执行。

    python _peek2.py / python _peek3.py      →  "python _peek.py"         (判定重复)
    python -u _peek2.py                      →  "python _peek.py"         (跳过解释器 flag)
    python manage.py migrate / manage.py test → "python manage.py migrate" (无序号入口脚本保留子命令)
    grep -rn "foo" a / grep -rn "bar" b      →  不同                      (不判重复)
    """
    s = (cmd or "").strip().lower()
    if not s:
        return ""
    s = re.sub(r"\s+", " ", s)
    parts = re.split(r"&&|\|\||;", s)
    s = parts[-1].strip() if parts else s
    toks = [t for t in s.split(" ") if t]
    if not toks:
        return ""
    head = toks[0].replace("\\", "/").split("/")[-1].strip("\"'")
    head = re.sub(r"\.exe$", "", head)

    if head in INTERPRETERS and len(toks) > 1:
        idx = 1
        while idx < len(toks):
            t_clean = toks[idx].strip("\"'")
            if t_clean in _INLINE_FLAGS:
                return s  # -c / -m 等内联或模块执行不截断
            if t_clean.startswith("-"):
                idx += 1
                continue
            break
        if idx < len(toks):
            second = toks[idx].replace("\\", "/").split("/")[-1].strip("\"'")
            if SCRIPT_RX.search(second):
                stripped = SEQ_RX.sub("", second)
                has_seq = stripped != second
                rest = [t.strip("\"'") for t in toks[idx + 1:]]
                subcmds = [t for t in rest if t and not t.startswith("-")]
                if not has_seq and subcmds:
                    return (head + " " + stripped + " " + " ".join(subcmds)).strip()
                return (head + " " + stripped).strip()
        return s   # 非脚本形态不截断:任何 token 截断都会制造误报(-c 脚本/build2/git 分支)

    return s


def raw_cmd(cmd):
    """压缩空白后的原始命令,用于识别"同一命令带同样参数原样重跑"。"""
    return " ".join((cmd or "").split())


def repeat_hit(state, cfg):
    cmds = state.get("recent_cmds")[-cfg["repeat_window"]:]
    if len(cmds) < cfg["repeat_cmd_count"]:
        return None
    last = cmds[-1]["n"]
    if not last:
        return None
    count = sum(1 for c in cmds if c["n"] == last)
    if count >= cfg["repeat_cmd_count"]:
        return {"prefix": last, "count": count}
    return None


def exact_repeat_hit(state, cfg):
    """最近窗口内出现 N 条完全相同的原样命令(参数级)。"""
    cmds = state.get("recent_cmds")[-cfg["repeat_window"]:]
    if len(cmds) < cfg["repeat_cmd_count"]:
        return None
    last = cmds[-1].get("r", "")
    if not last:
        return None
    count = sum(1 for c in cmds if c.get("r", "") == last)
    if count >= cfg["repeat_cmd_count"]:
        return {"raw": last, "count": count}
    return None


def fmt_minutes(state, now):
    return max(0.0, (now - state.get("started_at", now)) / 60.0)


def fire(state, cfg, now, kind, text, cooldown, fail_at=None, stamp_key=None,
         cooldown_key="last_reminder_at"):
    """统一发火口:所有触发器的状态维护都必须走这里,不许各写一份。

    参数:
      fail_at      —— pending 快照里的连败数。默认取当前 fail_streak;
                      但 no-output/long-run 等在 handle_post_use 里调用时,
                      fail_streak 已被提前清零,须由调用方传入清零前的值。
      stamp_key    —— 除 last_reminder_at 外,额外要戳的冷却键名(如 fail-loop
                      的 "last_fail_reminder_at")。为 None 则不额外戳。
      cooldown_key —— 冷却以哪个键为准。fail-loop 用独立冷却,故传
                      "last_fail_reminder_at";其余默认共用 last_reminder_at。

    ★ v0.8 收编 fail-loop:此前 handle_post_fail 绕过本函数、手工复刻了
    下面全部 7 项状态维护。那种写法让"新增一个触发器"必须再抄一份,
    且 F1 缺陷(漏抄 3 项)正是这么来的。现在 fail-loop 也走本函数,
    Python 侧不再有任何手工路径。
    """
    if not cfg["enabled"]:
        return None
    if state["reminders"] >= cfg["max_reminders"]:
        return None
    if now - state.get(cooldown_key, 0.0) < cooldown:
        return None
    state["reminders"] += 1
    state["last_reminder_at"] = now
    if stamp_key:
        state[stamp_key] = now
    state["last_trigger"] = kind
    state["calls_since_reminder"] = 0
    state["edits_since_reminder"] = 0
    cur = state.get("recent_cmds", [])
    pending = state.setdefault("pending_reminders", [])
    pending.append({
        "kind": kind,
        "calls_at": state["tool_calls"],
        "edits_at": state["edits"],
        "fail": state["fail_streak"] if fail_at is None else fail_at,
        "fails_at": state.get("total_failures", 0),
        "norm": cur[-1]["n"] if cur else "",
    })
    state["pending_reminders"] = pending[-10:]
    return text


def local_hm(ts):
    return time.strftime("%H:%M", time.localtime(ts))


def report_line(cfg):
    """用户可见性:静默 ≠ 无感。

    additionalContext 只进 AI 上下文,用户在 UI 里看不见——"插件到底触发没有"
    无从感知(实测教训:用户以为插件从没触发过)。开启 show_to_user 后,提醒类
    注入末尾附一条呈报指令,要求 AI 在下一次可见回复开头用一行向用户简报:
    「AI 抬头提醒了我:<原因>,我接下来:<动作>」。时钟锚点与坑位登记属常规注入,
    不附呈报指令,避免每回合刷屏。
    """
    if not cfg.get("show_to_user"):
        return ""
    return ("📣 【呈报】请在你的下一次可见回复开头,用一行向用户简报本提醒:"
            "「AI 抬头提醒了我:<触发原因>,我接下来:<一句话动作>」。仅此一行,不要展开。")


def nudge_text(state, cfg, now, specific):
    mins = fmt_minutes(state, now)
    lines = [
        "🔔 【AI 抬头 · 中途自我审查】时钟 {h},本段 {m:.0f} 分钟/{c} 次调用,修改 {e} 次。停一下,自查:".format(
            h=local_hm(now), m=mins,
            c=state["calls_since_reminder"],
            e=state["edits_since_reminder"]),
        "① 对照最初目标是否偏移?② 最近 5 次调用有无新信息?若无 → 正在空跑。",
    ]
    if specific:
        lines.append("③ " + specific)
    lines.append("→ 一句话结论:继续 / 换方法 / 先向用户汇报,然后再继续。")
    next_rem = state.get("reminders", 0) + 1
    if next_rem >= cfg.get("escalate_after_reminders", 3):
        lines.append(
            "⚠️ 第 {n} 次提醒仍无改善——停止当前方法,直接向用户汇报卡点。".format(
                n=next_rem))
    rl = report_line(cfg)
    if rl:
        lines.append(rl)
    return "\n".join(lines)


def clock_text(state, now):
    return (
        "🕐 【AI 抬头 · 本地时钟】{h},已进行 {m:.0f} 分钟(开始于 {hs})。"
        "耗时预估/汇报以此为准,勿自估。"
    ).format(h=local_hm(now), hs=local_hm(state.get("started_at", now)), m=fmt_minutes(state, now))


def replan_reset(state):
    """两类里程碑的共用复位点:任一触发后,回合计数与步数基线同时归零。

    只由 replan_text 的调用方在确认触发后调用——计数"自上次全局重规划以来"的
    语义由这里单独维护,不随负向提醒(fire)或新回合(reset_stretch)复位。
    """
    state["replan_rounds"] = 0
    state["calls_at_replan"] = state["tool_calls"]
    state["replans"] = state.get("replans", 0) + 1


def replan_text(rounds, steps, cfg):
    """轮次里程碑提醒文案。rounds/steps 为自上次全局重规划以来的真实累计。"""
    lines = [
        "🧭 【AI 抬头 · 轮次里程碑】已连续 {r} 个回合 / {s} 次调用没做全局重规划。"
        "停一下,先重新规划全局:".format(r=rounds, s=steps),
        "① 跳出当前子问题,回到最初目标:整体进展到哪一步?剩余路径有哪些?",
        "② 检视当前方法是否在钻牛角尖(局部最优):列出 2~3 条备选路线并比较;",
        "③ 若当前路线仍是最优,一句话说明依据后继续;否则换路线,或向用户汇报卡点。",
    ]
    if (rounds >= 2 * cfg["round_replan_rounds"]
            or steps >= 2 * cfg["step_replan_calls"]):
        lines.append(
            "⚠️ 本里程碑拖到阈值的两倍才触发——上次的重规划提醒八成被无视了。"
            "本轮必须先规划再动手;若上轮规划后仍走的原路线,这次请直接向用户汇报卡点。")
    rl = report_line(cfg)
    if rl:
        lines.append(rl)
    return "\n".join(lines)


def brief_of(data, tool):
    """结构化参数摘要:Bash 取命令,文件类工具取路径,其余取参数 JSON 前段。"""
    if is_shell_tool(tool):
        return extract_cmd(data)[:100]
    ti = data.get("tool_input") or data.get("toolInput") or {}
    if isinstance(ti, dict):
        p = _extract_path(ti)
        if p:
            return p[:100]
        for k in ("url", "query"):
            if ti.get(k):
                return str(ti[k])[:100]
        try:
            return json.dumps(ti, ensure_ascii=False)[:80]
        except Exception:
            return ""
    return ""


def _first_line_80(text):
    s = str(text or "").strip()
    if not s:
        return ""
    line = s.splitlines()[0].strip()
    return line[:80].replace("\n", " ")


def extract_err(data):
    """从失败事件里提取一行错误摘要(前 80 字),供审查材料直接引用根因。

    顺序:data.error → tool_response(字典取 error/stderr/output/message,
    字符串直接取)。取不到返回 ""。
    """
    if not isinstance(data, dict):
        return ""
    err = data.get("error")
    if err:
        if isinstance(err, dict):
            err = err.get("message") or err.get("error") or ""
        if err:
            return _first_line_80(err)
    resp = data.get("tool_response")
    if resp is None:
        resp = data.get("toolResponse")
    if isinstance(resp, dict):
        for k in ("error", "stderr", "output", "message"):
            v = resp.get(k)
            if v:
                return _first_line_80(v)
    elif isinstance(resp, str):
        return _first_line_80(resp)
    return ""


def build_review_material(state, cfg, now, kind, detail):
    log = state.get("recent_log", [])
    # 先按"连续同工具段"折叠、再取最近 N 段:关键旧证据不因新同形刷屏被挤出窗口
    runs = []
    for e in log:
        if runs and runs[-1][0].get("tool") == e.get("tool"):
            runs[-1].append(e)
        else:
            runs.append([e])
    runs = runs[-cfg["review_log_size"]:]
    log_lines = []
    for run in runs:
        t = run[0].get("tool", "?")
        fails = sum(1 for e in run if not e.get("ok"))
        head = (run[0].get("brief") or "无")[:40]
        tail = (run[-1].get("brief") or "")[:40]
        if len(run) > 1:
            mark = "✗{}/{}, ".format(fails, len(run)) if fails else ""
            line = "{t}×{n}({mark}{a} … {b})".format(
                t=t, n=len(run), mark=mark, a=head, b=tail)
        else:
            line = "[{t}{ok}] {b}".format(
                t=t, ok=" ✗" if fails else "", b=(run[0].get("brief") or "无")[:60])
        if fails:
            # 失败段直接带上最后一条错误摘要:审查者不必只凭"某命令失败了"猜根因
            last_err = next((e.get("err") for e in reversed(run) if e.get("err")), "")
            if last_err:
                line += " [错误: " + str(last_err) + "]"
        log_lines.append(line)
    dist = ", ".join("{k}×{v}".format(k=k, v=v) for k, v in
                     sorted(state.get("by_tool", {}).items(), key=lambda kv: -kv[1])[:4])
    _ig = state.get("initial_goal") or ""
    _lg = state.get("last_goal") or ""
    if _ig and _lg and _ig != _lg:
        task_line = ("【任务】" + clip_goal(_ig)
                     + " (当前指令: " + clip_goal(_lg, 60, 40) + ")")
    else:
        task_line = "【任务】" + clip_goal(_lg or _ig)
    parts = [
        "【审查材料】触发: " + kind,
        task_line,
        "【统计】{m:.0f} 分钟/{c} 次调用/修改 {e},连败 {f},累计败 {t}。".format(
            m=fmt_minutes(state, now), c=state.get("tool_calls", 0),
            e=state.get("edits", 0), f=state.get("fail_streak", 0),
            t=state.get("total_failures", 0)),
        "【分布】" + (dist or "无"),
        "【最近调用(旧→新)】",
    ]
    parts.extend(log_lines)
    if detail:
        parts.append("【细节】" + detail)
    return "\n".join(parts)


def call_llm_review(state, cfg, now, kind, detail, system=REVIEW_SYSTEM):
    """直调一次 OpenAI 兼容接口,返回解析后的 verdict dict;任何失败返回 None。"""
    api_key = cfg.get("llm_api_key") or ""
    if not api_key:
        return None
    material = build_review_material(state, cfg, now, kind, detail)
    payload = json.dumps({
        "model": cfg.get("llm_model") or "deepseek-chat",
        "temperature": 0,
        "max_tokens": 200,
        "messages": [
            {"role": "system", "content": system},
            {"role": "user", "content": material},
        ],
    }).encode("utf-8")
    base = (cfg.get("llm_api_base") or "https://api.deepseek.com").rstrip("/")
    req = urllib.request.Request(
        base + "/chat/completions", data=payload, method="POST",
        headers={
            "Authorization": "Bearer " + api_key,
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=cfg.get("llm_timeout_sec", 12)) as resp:
            data = json.loads(resp.read().decode("utf-8", "replace"))
        text = data["choices"][0]["message"]["content"]
    except Exception:
        return None
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        obj = json.loads(text[start:end + 1])
    except Exception:
        return None
    if obj.get("verdict") not in VERDICT_LABEL:
        return None
    return {
        "verdict": obj["verdict"],
        "reason": str(obj.get("reason", ""))[:300],
        "suggestion": str(obj.get("suggestion", ""))[:300],
    }


def finalize_text(state, cfg, now, kind, detail, static_text):
    """提醒发出前的最后一站:llm_review 开启时追加独立审查结论,失败回退静态文案。
    on-track 仅对模糊型触发(no-output/long-run)用短确认;机械证据型忽略判定,
    保留完整静态清单——连续失败/零产出是既成事实,不能被"仍在正轨"放行。

    另外:升级阶梯到末档且开启 deliver_review 时,投递一次第三通道审查
    （不在此处等待——watcher 异步审,结论由后续钩子事件捎带注入）。"""
    # 第三通道投递：末档才投，避免常态消耗用户 API 额度
    if (cfg.get("deliver_review")
            and state.get("reminders", 0) >= cfg.get("escalate_after_reminders", 3)):
        deliver_review_request(cfg, state, now, kind, detail)
    if not cfg.get("llm_review"):
        return static_text
    verdict = call_llm_review(state, cfg, now, kind, detail)
    if verdict is None:
        return static_text
    state["reviews"] = state.get("reviews", 0) + 1
    if verdict["verdict"] == "on-track":
        if kind not in FUZZY_KINDS:
            return static_text
        return (static_text.split("\n")[0]
                + "\n🔎 【AI 抬头 · 独立审查】仍在正轨(" + (verdict["reason"] or "无异常")
                + ")——保持节奏。")
    return (static_text + "\n🔎 【AI 抬头 · 独立审查】" + VERDICT_LABEL[verdict["verdict"]]
            + "(" + (verdict["reason"] or "未给出") + ")建议:"
            + (verdict["suggestion"] or "未给出"))


def post_use_output(text, cfg=None):
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": text,
        }
    }
    # systemMessage 在 ZCode 是"schema 认、UI 不显示"(zcode.cjs 钩子 schema 实证),
    # 但 Claude Code / WorkBuddy 类宿主会直接把它显示给用户——纯增益,不破坏校验。
    # Stop 事件除外:ZCode 的 Stop+block 路径会把 systemMessage 与 reason 双双注入
    # additionalContext,造成 AI 重复看见,故 stop_output 不加。
    if cfg is not None and cfg.get("show_to_user"):
        out["systemMessage"] = text.split("\n", 1)[0]
    return out


def post_fail_output(text, cfg=None):
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PostToolUseFailure",
            "additionalContext": text,
        }
    }
    if cfg is not None and cfg.get("show_to_user"):
        out["systemMessage"] = text.split("\n", 1)[0]
    return out


def stop_output(reason):
    return {"decision": "block", "reason": reason}


def pre_use_block_output(reason, cfg=None):
    out = {
        "decision": "block",
        "reason": reason,
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        },
    }
    if cfg is not None and cfg.get("show_to_user"):
        out["systemMessage"] = reason.split("\n", 1)[0]
    return out


def pre_use_warn_output(text, cfg=None):
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "additionalContext": text,
        }
    }
    if cfg is not None and cfg.get("show_to_user"):
        out["systemMessage"] = text.split("\n", 1)[0]
    return out


def handle_pre_use(cfg, data, state, now):
    state["last_event_at"] = now
    tool = str(data.get("tool_name") or data.get("toolName") or "Unknown")
    if not is_shell_tool(tool):
        return None
    cmd = extract_cmd(data)
    # current_edits:命中坑位后若期间发生过编辑,判定为"修复后验证"→ 降级软预警
    action_kind, entry = check_lesson_guard(cmd, cfg, current_edits=state.get("edits", 0))
    if not action_kind or not entry:
        return None
    pat = entry.get("pattern", "")
    hits = entry.get("hits", 1)
    corr = entry.get("correction", "")
    if action_kind == "block":
        lines = [
            "🛑 【AI 抬头 · 坑位拦截】命令命中已登记 {h} 次的失败坑位 `{p}`，已阻止重复执行。".format(
                h=hits, p=pat),
            "历史教训: " + corr,
            "请先修改命令参数/脚本逻辑或换一种方法；若确需绕过，请先向用户说明根因。",
        ]
        rl = report_line(cfg)
        if rl:
            lines.append(rl)
        return pre_use_block_output("\n".join(lines), cfg)
    lines = [
        "⚠️ 【AI 抬头 · 坑位预警】该命令归一化模式 `{p}` 曾触发失败循环({h} 次)。".format(
            p=pat, h=hits),
        "历史教训: " + corr,
    ]
    return pre_use_warn_output("\n".join(lines), cfg)


def handle_post_use(cfg, data, state, now):
    if now - state.get("last_event_at", now) > STALE_AFTER_SEC:
        reset_stretch(state, cfg, now)
    state["last_event_at"] = now
    tool = str(data.get("tool_name") or data.get("toolName") or "Unknown")
    state["tool_calls"] += 1
    state["calls_since_reminder"] += 1
    state["by_tool"][tool] = state["by_tool"].get(tool, 0) + 1
    fail_before = state["fail_streak"]       # 保存清零前的连败数,供 pending 快照
    state["fail_streak"] = 0

    # 第三通道取回：watcher 异步审完的结论在此捎带注入（先于本地触发器）。
    # 取回要过三道闸（场景指纹/过期/步数），不过闸的静默丢弃——见 REVIEW_CHANNEL.md。
    # 注意：只注入、**不提前 return**——否则本次调用进不了 recent_log，
    # 材料会与实际调用序列脱节（tool_calls 已 +1，日志却没有这条）。
    pending_verdicts = take_review_results(state, cfg, now) if cfg.get("deliver_review") else []
    auto_events = take_auto_events(state, cfg, now)
    carried_parts = []
    if auto_events:
        carried_parts.append(format_auto_events(auto_events))
    if pending_verdicts:
        carried_parts.extend(pending_verdicts)
    carried = "\n".join(carried_parts) if carried_parts else ""

    def emit(text):
        """带上前一次捎带的独立审查结论一起输出(有则拼在前)。

        调用点传进来的 text 一律非空;carried 为空时退化为原行为。
        只能拼一次——carried 在闭包里恒真值,递归实现会无限递归。
        """
        if carried:
            return post_use_output(carried + "\n" + text, cfg)
        return post_use_output(text, cfg)

    if is_productive_tool(tool):
        state["edits"] += 1
        state["edits_since_reminder"] += 1
        # 有代码修改 → 不是原地盲试,夹心连败计数整体失效
        state["cmd_fail_norm"] = ""
        state["cmd_fail_streak"] = 0
        state["cmd_fail_interleaves"] = 0
        state["last_was_cmd_fail"] = False
        if cfg["edit_foldback"] and record_edit_hash(state, cfg, data):
            state["foldback_hit"] = True
            ti = data.get("tool_input") or data.get("toolInput") or {}
            state["foldback_path"] = (_extract_path(ti) or "?")[:120]
        if cfg["rewrite_churn"]:
            churn = record_edit_churn(state, cfg, data, now)
            if churn:
                state["rewrite_churn_hit"] = churn
    elif is_shell_tool(tool):
        cmd = extract_cmd(data)
        n = norm_cmd(cmd)
        r = raw_cmd(cmd)
        if n or r:
            recent = state.get("recent_cmds", [])
            recent.append({"t": now, "n": n, "r": r})
            state["recent_cmds"] = recent[-cfg["max_recent_cmds"]:]
        # 命令跑通了 → 夹心连败终结,同时从账本里消掉一次对应坑位
        state["cmd_fail_norm"] = ""
        state["cmd_fail_streak"] = 0
        state["cmd_fail_interleaves"] = 0
        state["last_was_cmd_fail"] = False
        if cfg.get("lessons"):
            redeem_lesson(cmd, cfg)
    else:
        # 只读工具成功:fail_streak 照旧清零(原有语义),但若刚发生同命令失败,
        # 记一次"穿插只读段"——夹心死循环的识别依据。
        if state.get("cmd_fail_streak", 0) > 0 and state.get("last_was_cmd_fail"):
            state["cmd_fail_interleaves"] = state.get("cmd_fail_interleaves", 0) + 1
            state["last_was_cmd_fail"] = False
        n, r = non_shell_repeat_sig(tool, data)
        if n or r:
            recent = state.get("recent_cmds", [])
            recent.append({"t": now, "n": n, "r": r})
            state["recent_cmds"] = recent[-cfg["max_recent_cmds"]:]
    log = state.get("recent_log", [])
    log.append({"tool": tool, "brief": brief_of(data, tool), "ok": True})
    # 原始条目保留窗口放宽(材料构造时才按段折叠压缩),否则关键旧证据进不了材料
    state["recent_log"] = log[-max(cfg["review_log_floor"], cfg["review_log_size"]):]

    # ── 提醒有效性结算(自适应) ──
    evaluate_pending(state, cfg)

    # ── 触发器按证据强度排序,命中第一个即返回 ──
    # 0a) 折返编辑:文件内容改了又改回
    if cfg["edit_foldback"] and state.get("foldback_hit"):
        state["foldback_hit"] = False
        fb_path = state.get("foldback_path", "")
        text = fire(
            state, cfg, now, "edit-foldback",
            nudge_text(
                state, cfg, now,
                "文件 {p} 的内容回到了先前见过的状态——改了又改回是典型的原地打转,"
                "请确认这条修改路径是否还有意义,或者你已经在这个文件上折返了多次。".format(
                    p=fb_path),
            ),
            kind_cooldown(cfg, "edit-foldback", cfg["cooldown_sec"]),
            fail_at=fail_before,
        )
        if text:
            return emit(finalize_text(
                state, cfg, now, "edit-foldback",
                "文件内容折返: {p}".format(p=fb_path),
                text))
    # 0a-2) 同文件短窗口高频重写(抓输出损坏反复重写等折返指纹看不见的局部打转)
    if cfg["rewrite_churn"] and state.get("rewrite_churn_hit"):
        rc_path, rc_cnt = state["rewrite_churn_hit"]
        state["rewrite_churn_hit"] = None
        win_min = max(1, int(round(cfg["rewrite_churn_window_sec"] / 60.0)))
        text = fire(
            state, cfg, now, "rewrite-churn",
            nudge_text(
                state, cfg, now,
                "文件 {p} 在 {m} 分钟内已被高频重写 {n} 次——反复覆写同一文件可能是输出损坏重做或在局部打转,"
                "请先通读该文件当前完整内容、确认改动是否真正推进目标。".format(
                    p=rc_path, m=win_min, n=rc_cnt),
            ),
            kind_cooldown(cfg, "rewrite-churn", cfg["cooldown_sec"]),
            fail_at=fail_before,
        )
        if text:
            return emit(finalize_text(
                state, cfg, now, "rewrite-churn",
                "同文件高频重写 {n} 次: {p}".format(n=rc_cnt, p=rc_path),
                text))
    # 0b) 完全相同的命令原样重复(参数级,证据最强)
    if state["calls_since_reminder"] >= cfg["repeat_min_calls"]:
        hit = exact_repeat_hit(state, cfg)
        if hit:
            text = fire(
                state, cfg, now, "exact-repeat",
                nudge_text(
                    state, cfg, now,
                    "完全相同的命令已原样执行 {n} 次:`{cmd}`。"
                    "同样的输入必然得到同样的结果——请换参数、换方法,或停下来重新评估。".format(
                        n=hit["count"], cmd=hit["raw"][:120]),
                ),
                kind_cooldown(cfg, "exact-repeat", cfg["cooldown_sec"]),
                fail_at=fail_before,
            )
            if text:
                return emit(finalize_text(
                    state, cfg, now, "exact-repeat",
                    "原样命令重复 {n} 次: {cmd}".format(n=hit["count"], cmd=hit["raw"][:100]),
                    text))
    # 1) 重复命令空转(归一化相似)
    if state["calls_since_reminder"] >= cfg["repeat_min_calls"]:
        hit = repeat_hit(state, cfg)
        if hit:
            text = fire(
                state, cfg, now, "repeat-cmds",
                nudge_text(
                    state, cfg, now,
                    "检测到重复执行:归一化后为 \"{p} …\" 的命令在本段已出现 {n} 次。"
                    "同样的命令大概率得到同样的结果——请换参数、换思路,或停下来重新评估。".format(
                        p=hit["prefix"], n=hit["count"]),
                ),
                kind_cooldown(cfg, "repeat-cmds", cfg["cooldown_sec"]),
                fail_at=fail_before,
            )
            if text:
                return emit(finalize_text(
                    state, cfg, now, "repeat-cmds",
                    "相似命令重复 {n} 次: {p}".format(n=hit["count"], p=hit["prefix"]),
                    text))
    # 2) 会话超长且从未产出修改
    if (state["edits"] == 0
            and fmt_minutes(state, now) >= cfg["long_run_minutes"]
            and state["calls_since_reminder"] >= cfg["long_run_min_calls"]):
        text = fire(
            state, cfg, now, "long-run",
            nudge_text(
                state, cfg, now,
                "本段会话已持续约 {m:.0f} 分钟,还没有任何文件被修改。"
                "如果当前路径走不通,请考虑向用户说明卡点,而不是继续消耗时间。".format(
                    m=fmt_minutes(state, now)),
            ),
            kind_cooldown(cfg, "long-run", cfg["cooldown_sec"]),
            fail_at=fail_before,
        )
        if text:
            return emit(finalize_text(
                state, cfg, now, "long-run",
                "运行 {m:.0f} 分钟零修改".format(m=fmt_minutes(state, now)),
                text))
    # 3) 调用量大但期间零修改
    if (state["calls_since_reminder"] >= cfg["call_nudge_interval"]
            and state["edits_since_reminder"] == 0):
        text = fire(
            state, cfg, now, "no-output",
            nudge_text(
                state, cfg, now,
                "自上次审查以来 {c} 次工具调用没有产生任何文件修改——"
                "要么是在合理地调研,要么是在空跑。请用证据判断是哪一种。".format(
                    c=state["calls_since_reminder"]),
            ),
            kind_cooldown(cfg, "no-output", cfg["cooldown_sec"]),
            fail_at=fail_before,
        )
        if text:
            return emit(finalize_text(
                state, cfg, now, "no-output",
                "{c} 次调用零修改".format(c=state["calls_since_reminder"]),
                text))
    # 3.5) 目标漂移巡检:每 N 次调用用独立审查者对照最初目标(需要 llm_api_key)
    if (cfg["drift_check"] and cfg.get("llm_api_key")
            and state["tool_calls"] - state.get("calls_at_last_drift", 0) >= cfg["drift_check_calls"]
            and now - state.get("last_drift_at", 0.0) >= cfg["drift_cooldown_sec"]):
        state["last_drift_at"] = now
        state["calls_at_last_drift"] = state["tool_calls"]
        state["drift_checks"] = state.get("drift_checks", 0) + 1
        verdict = call_llm_review(state, cfg, now, "goal-drift", "巡检:目标对齐",
                                  system=REVIEW_DRIFT_SYSTEM)
        if verdict and verdict["verdict"] in ("drifting", "stuck"):
            state["reviews"] = state.get("reviews", 0) + 1
            drift_text = (
                "🎯 【AI 抬头 · 目标漂移巡检】判定: " + DRIFT_LABEL[verdict["verdict"]]
                + "\n漂移表现: " + (verdict["reason"] or "(未给出)")
                + "\n收束建议: " + (verdict["suggestion"] or "(未给出)")
                + "\n请对照最初任务,决定:把当前子任务收敛回主线 / 明确其为目标之一并告知用户 / 放弃。")
            rl = report_line(cfg)
            if rl:
                drift_text += "\n" + rl
            return emit(drift_text)

    # 3.7) 步数里程碑:每 N 次调用无条件强制一次全局重规划。
    #      与负向触发器互不挡路:负向提醒命中时本触发器让路(下一调用再触发),
    #      但 fire() 不复位 calls_at_replan——步数照常累计,不会因负向提醒而漏发。
    #      走 emit() 与其它触发器一致,捎带的第三通道结论不丢。
    #      enabled 检查同理自带(fire() 罩不到)。
    if cfg.get("enabled") and cfg.get("step_replan"):
        steps = state["tool_calls"] - state.get("calls_at_replan", 0)
        if steps >= cfg["step_replan_calls"]:
            rounds = state.get("replan_rounds", 0)
            replan_reset(state)
            return emit(replan_text(rounds, steps, cfg))
    # 4) 本地时钟锚点(最低优先级:空跑提醒优先,且其刚发出 2 分钟内时钟静默)
    if cfg["clock_tick"] and now - state.get("last_reminder_at", 0.0) >= 120:
        interval = state.get("clock_interval") or cfg["clock_tick_minutes"]
        tick_sec = interval * 60
        if (now - state.get("last_clock_tick_at", 0.0) >= tick_sec
                and fmt_minutes(state, now) >= cfg["clock_tick_minutes"]):
            state["last_clock_tick_at"] = now
            state["clock_ticks"] = state.get("clock_ticks", 0) + 1
            if cfg["clock_tick_backoff"]:
                state["clock_interval"] = min(max(interval * 2, 1), cfg["clock_tick_max_minutes"])
            else:
                state["clock_interval"] = cfg["clock_tick_minutes"]
            return emit(clock_text(state, now))
    # 无本地触发的普通事件也要把捎带结论送出去:结论文件在 take_review_results
    # 里已被删除,不在此注入就永远丢失(JS 端 deliver() 无此问题,任何事件都注入)。
    if carried:
        return post_use_output(carried, cfg)
    return None


def handle_post_fail(cfg, data, state, now):
    state["last_event_at"] = now
    state["fail_streak"] += 1
    state["total_failures"] += 1
    tool_name = str(data.get("tool_name") or data.get("toolName") or "Unknown")
    # 夹心式失败状态机:同一归一化命令在"无文件修改、无该命令成功"期间累计失败,
    # 并记录两次失败之间穿插的只读成功段数。Fail→Read→Fail→Read→Fail 时,
    # fail_streak 每轮被 Read 清零,只有这组计数能识别"原地盲试"。
    cur_norm = norm_cmd(extract_cmd(data)) if is_shell_tool(tool_name) else ""
    if cur_norm and cur_norm == state.get("cmd_fail_norm"):
        state["cmd_fail_streak"] = state.get("cmd_fail_streak", 0) + 1
    else:
        state["cmd_fail_norm"] = cur_norm
        state["cmd_fail_streak"] = 1 if cur_norm else 0
        state["cmd_fail_interleaves"] = 0
    state["last_was_cmd_fail"] = bool(cur_norm)
    pending_verdicts = take_review_results(state, cfg, now) if cfg.get("deliver_review") else []
    auto_events = take_auto_events(state, cfg, now)
    carried_parts = []
    if auto_events:
        carried_parts.append(format_auto_events(auto_events))
    if pending_verdicts:
        carried_parts.extend(pending_verdicts)
    carried = "\n".join(carried_parts) if carried_parts else ""

    def emit_fail(t):
        if carried:
            return post_fail_output(carried + "\n" + t, cfg)
        return post_fail_output(t, cfg)

    log = state.get("recent_log", [])
    entry = {"tool": tool_name, "brief": brief_of(data, tool_name), "ok": False}
    err = extract_err(data)
    if err:
        entry["err"] = err
    log.append(entry)
    state["recent_log"] = log[-max(cfg["review_log_floor"], cfg["review_log_size"]):]
    interleaved_hit = (state.get("cmd_fail_interleaves", 0) >= 2
                       and state.get("cmd_fail_streak", 0) >= cfg["fail_streak_threshold"])
    if state["fail_streak"] < cfg["fail_streak_threshold"] and not interleaved_hit:
        return post_fail_output(carried, cfg) if carried else None
    # 夹心触发时 fail_streak 可能被只读成功清零过,对外报数取两者较大值
    streak = max(state["fail_streak"], state.get("cmd_fail_streak", 0))
    # ★ v0.8:fail-loop 收编进 fire()。此前这里是手工复刻的整套状态维护,
    #   漏抄了 3 项(F1)。现在前置门槛(连败阈值)留在这里,其余全部交给 fire()。
    #   冷却基准用 last_fail_reminder_at(独立于其它触发器),故 cooldown_key
    #   与 stamp_key 都指向它。
    text = fire(
        state, cfg, now, "fail-loop",
        "\n".join([
            "🔔 【AI 抬头 · 失败循环】你已连续失败 {n} 次。请勿再用同样的方式重试:".format(
                n=streak),
            "1. 完整读取最近一次的错误信息,定位根因(而不是只看表面症状);",
            "2. 判断:这是可以修复的问题,还是方法本身不可行?",
            "3. 换方法、修复后再试;若连续两次换方法仍失败,停下来向用户汇报卡点。",
        ]),
        kind_cooldown(cfg, "fail-loop", cfg["fail_cooldown_sec"]),
        fail_at=streak,
        stamp_key="last_fail_reminder_at",
        cooldown_key="last_fail_reminder_at",
    )
    if not text:
        return post_fail_output(carried, cfg) if carried else None
    if state.get("reminders", 0) >= cfg.get("escalate_after_reminders", 3):
        text += "\n⚠️ 这已是本会话第 {n} 次提醒。请考虑完全放弃当前路径,直接向用户汇报。".format(
            n=state["reminders"])
    rl = report_line(cfg)
    if rl:
        text += "\n" + rl
    state["fail_streak"] = 0
    # 触发即闭环:夹心计数一并归零,下一轮从干净状态重新累计
    state["cmd_fail_norm"] = ""
    state["cmd_fail_streak"] = 0
    state["cmd_fail_interleaves"] = 0
    state["last_was_cmd_fail"] = False
    if cfg.get("lessons"):
        last_fail = next((e for e in reversed(state.get("recent_log", [])) if not e.get("ok")), None)
        if last_fail:
            register_lesson(
                norm_cmd(last_fail.get("brief", "")) or "未知模式",
                "连续失败 {n} 次后被打断——换方法前请先读错误定位根因,勿重复此方式".format(n=streak),
                cfg,
                raw=last_fail.get("brief", ""),
                edits_at=state.get("edits", 0))
    return emit_fail(finalize_text(
        state, cfg, now, "fail-loop",
        "连续失败 {n} 次".format(n=streak),
        text))


def handle_prompt(cfg, data, state, now):
    state["last_event_at"] = now
    state["prompt_resets"] += 1
    reset_stretch(state, cfg, now)
    # 捕获任务描述,供独立审查者使用(尽力而为)。双层目标:短确认回复不冲掉初始任务。
    goal = data.get("prompt") or data.get("user_prompt") or ""
    if isinstance(goal, str) and goal.strip():
        update_goals(state, goal)
    parts = []
    # 回合里程碑:连续 N 个回合未做全局重规划 → 新回合开始时强制抬头。
    # 步数下限挡住纯寒暄轮;计数跨回合累计,只有真正触发才复位(见 replan_reset)。
    # 与 JS 端同形:enabled=false 时连同里程碑一起静默(里程碑不走 fire(),
    # fire() 里的 enabled 检查罩不到这里,必须自带)。
    if cfg.get("enabled") and cfg.get("round_replan"):
        state["replan_rounds"] = state.get("replan_rounds", 0) + 1
        steps = state["tool_calls"] - state.get("calls_at_replan", 0)
        if (state["replan_rounds"] >= cfg["round_replan_rounds"]
                and steps >= cfg["round_replan_min_calls"]):
            rounds = state["replan_rounds"]
            replan_reset(state)
            parts.append(replan_text(rounds, steps, cfg))
    # 回合开始即注入历史教训,防"认坑后再踩"(内容未变则跳过,每 5 回合强制重注)
    if cfg.get("lessons"):
        lt = lessons_text(state, cfg)
        if lt:
            parts.append(lt)
    # 自我推进：回合开始时捎带待消费事件与活跃任务表进度锚点
    if cfg.get("enabled") and cfg.get("auto_advance"):
        auto_events = take_auto_events(state, cfg, now)
        if auto_events:
            parts.append(format_auto_events(auto_events))
        plan = load_auto_plan(state.get("session_id", "default"))
        anchor = format_plan_anchor(plan, cfg) if plan else ""
        if anchor:
            parts.append(anchor)
    if parts:
        out = {
            "hookSpecificOutput": {
                "hookEventName": "UserPromptSubmit",
                "additionalContext": "\n\n".join(parts),
            }
        }
        # systemMessage:ZCode 侧解析但不显示,Claude Code/WorkBuddy 类宿主直接
        # 显示给用户;ZCode 用户可见性由提醒文案里的 📣 呈报指令承担。
        if cfg.get("show_to_user"):
            out["systemMessage"] = parts[0].split("\n", 1)[0]
        return out
    return None


def handle_stop(cfg, data, state, now):
    state["last_event_at"] = now
    if not cfg["enabled"]:
        return None
    if cfg["stop_check"] and state.get("stop_blocks", 0) < 2:
        if (state["edits"] == 0
                and state["tool_calls"] >= cfg["stop_min_calls"]
                and fmt_minutes(state, now) >= cfg["long_run_minutes"]):
            elapsed = fmt_minutes(state, now)
            state["stop_blocks"] = state.get("stop_blocks", 0) + 1
            reset_stretch(state, cfg, now)
            reason = "\n".join([
                "🔔 【AI 抬头 · 结束前审查】这轮会话累计 {c} 次工具调用、约 {m:.0f} 分钟,"
                "但没有任何文件被修改。在结束回复之前,请先:".format(
                    c=state["tool_calls"], m=elapsed),
                "1. 明确向用户汇报:你做了什么尝试、卡在哪里、下一步建议是什么;",
                "2. 如果还有未完成的检查,先完成再结束;",
                "3. 不要默默结束一段没有产出的长时间运行。",
            ])
            rl = report_line(cfg)
            if rl:
                reason += "\n" + rl
            return stop_output(reason)

    # ── 自我推进引擎（v0.11）：有待消费事件或就绪阶段时，自动续推下一阶段 ──
    if not cfg.get("auto_advance"):
        return None
    sid = state.get("session_id", "default")
    events = take_auto_events(state, cfg, now)
    plan = load_auto_plan(sid)
    if not events and (not plan or plan.get("status") != "active"):
        return None

    # 刹车优先于油门：空跑升级末档或正处于失败循环时，停止自动续推，交还给用户
    if (state.get("reminders", 0) >= cfg.get("escalate_after_reminders", 3)
            or state.get("fail_streak", 0) >= cfg.get("fail_streak_threshold", 3)):
        return None

    max_cont = int(cfg.get("auto_max_continues", 8))
    if state.get("auto_continues", 0) >= max_cont:
        return None

    action, stage, _reason = evaluate_auto_plan(plan, cfg) if plan else ("inactive", None, "")
    if action == "done" and plan is not None:
        plan["status"] = "completed"
        save_auto_plan(sid, plan)

    if action in ("blocked", "confirm"):
        return None

    if events or action == "advance":
        state["auto_continues"] = state.get("auto_continues", 0) + 1
        reason = build_auto_advance_prompt(
            state, cfg, plan if action == "advance" else None,
            stage if action == "advance" else None, events,
        )
        return stop_output(reason)
    return None


def judgment(state, cfg):
    score = 0
    if (state["calls_since_reminder"] >= cfg["call_nudge_interval"]
            and state["edits_since_reminder"] == 0):
        score += 2
    if state.get("recent_cmds") and exact_repeat_hit(state, cfg):
        score += 2
    if state.get("recent_cmds") and repeat_hit(state, cfg):
        score += 2
    if state["fail_streak"] >= 2:
        score += 1
    if score == 0:
        return "健康"
    if score == 1:
        return "留意"
    return "空跑嫌疑高"


def latest_state_file():
    best = None
    for name in sorted(os.listdir(state_dir())):
        p = os.path.join(state_dir(), name)
        if name.endswith(".json") and (best is None or os.path.getmtime(p) > os.path.getmtime(best)):
            best = p
    return best


def handle_status(cfg, argv):
    sid = session_id({}, argv)
    path = state_path(sid)
    if not os.path.exists(path):
        # 指定会话没有记录时,回退到最近活跃的状态文件
        best = latest_state_file()
        if best is None:
            print("AI 抬头:当前没有会话监控状态(还没有任何工具调用记录)。")
            return 0
        path = best
    with open(path, encoding="utf-8") as f:
        state = json.load(f)
    now = time.time()
    by_tool = state.get("by_tool", {})
    tools = ", ".join("{k}×{v}".format(k=k, v=v) for k, v in
                      sorted(by_tool.items(), key=lambda kv: -kv[1]))
    print("AI 抬头 · 会话监控状态")
    print("  状态文件 : {p}".format(p=path))
    print("  本地时间 : {h}(本段开始于 {hs})".format(
        h=local_hm(now), hs=local_hm(state.get("started_at", now))))
    print("  运行时长 : {m:.1f} 分钟(会话累计 {c} 次工具调用)".format(
        m=fmt_minutes(state, now), c=state.get("tool_calls", 0)))
    print("  工具分布 : {t}".format(t=tools or "无"))
    print("  文件修改 : {e} 次   失败: 连续 {f} / 累计 {t}".format(
        e=state.get("edits", 0), f=state.get("fail_streak", 0),
        t=state.get("total_failures", 0)))
    print("  提醒     : 已注入 {r}/{m} 次,上次触发: {k}".format(
        r=state.get("reminders", 0), m=cfg["max_reminders"],
        k=state.get("last_trigger") or "—"))
    print("  轮次     : 自上次全局重规划 {rp} 个回合 / {rs} 次调用,里程碑已注入 {rr} 次".format(
        rp=state.get("replan_rounds", 0),
        rs=state["tool_calls"] - state.get("calls_at_replan", 0),
        rr=state.get("replans", 0)))
    recent = [c["n"] for c in state.get("recent_cmds", [])][-5:]
    print("  最近命令 : {r}".format(r=" | ".join(recent) or "无"))
    plan = load_auto_plan(state.get("session_id", sid))
    if plan:
        stages = plan.get("stages") or []
        done = sum(1 for s in stages if s.get("status") == "completed")
        print("  自我推进 : 状态 {st} ({d}/{t} 阶段完成), 本回合已续推 {c}/{m} 次".format(
            st=plan.get("status"), d=done, t=len(stages),
            c=state.get("auto_continues", 0), m=cfg.get("auto_max_continues", 8)))
    print("  判定     : {j}".format(j=judgment(state, cfg)))
    return 0


def handle_reset(argv):
    sid = session_id({}, argv)
    p = state_path(sid)
    if not os.path.exists(p):
        # 手动运行 reset 没有 stdin 会话信息,回退到最近活跃的状态文件
        p = latest_state_file() or p
    try:
        os.remove(p)
        print("已重置会话监控状态: {p}".format(p=p))
    except FileNotFoundError:
        print("没有找到状态文件({p}),无需重置。".format(p=p))
    return 0


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    argv = sys.argv[1:]
    action = argv[0] if argv else "post-use"
    if action in ("status",):
        return handle_status(load_config(), argv)
    if action in ("reset",):
        return handle_reset(argv)

    cfg = load_config()
    data = read_stdin_json()
    sid = session_id(data, argv)
    now = time.time()

    # P2-1：整段 load→处理→save 持锁，避免并发钩子互相覆盖状态。
    with state_lock(sid):
        state = load_state(sid, now)

        out = None
        if action == "pre-use":
            out = handle_pre_use(cfg, data, state, now)
        elif action == "post-use":
            out = handle_post_use(cfg, data, state, now)
        elif action == "post-fail":
            out = handle_post_fail(cfg, data, state, now)
        elif action == "prompt":
            out = handle_prompt(cfg, data, state, now)
        elif action == "stop":
            out = handle_stop(cfg, data, state, now)
        else:
            return 0

        save_state(sid, state)
    if out:
        sys.stdout.write(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
