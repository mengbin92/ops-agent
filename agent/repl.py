"""REPL 前端：交互式终端。

命令：/new 新会话 · /resume 恢复历史会话 · /copy [all] 复制回复 · /quit 退出
SSE 输出：每条助手消息组装、脱敏后以 Markdown 渲染。
"""
from __future__ import annotations

import copy
import datetime
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from . import goal as goal_mod
from . import loop, markdown, session as sess_mod, tools

# ---- 语义配色：按信息类型/重要程度区分，NO_COLOR 或非 TTY 自动禁色 ----
_USE_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None

C_RED = "\033[31m"
C_YELLOW = "\033[33m"
C_GREEN = "\033[32m"
C_CYAN = "\033[36m"
C_DIM = "\033[2m"
C_BOLD = "\033[1m"
C_RESET = "\033[0m"


def _c(color: str, text: str) -> str:
    text = markdown.terminal_text(text)
    return f"{color}{text}{C_RESET}" if _USE_COLOR else text


def info(msg: str) -> None:
    """系统提示（次要信息）：暗色。"""
    print(_c(C_DIM, msg))


def ok(msg: str) -> None:
    """成功确认：绿色。"""
    print(_c(C_GREEN, msg))


def warn(msg: str) -> None:
    """警告/降级/中断：黄色。"""
    print(_c(C_YELLOW, msg))


def error(msg: str) -> None:
    """错误/拒绝：红色。"""
    print(_c(C_RED, msg), file=sys.stderr)


def result_color(result: str) -> str:
    """工具结果按内容嗅探定色：拒绝/错误=红，成功=绿，降级=黄，其余=暗。"""
    head = result[:300]
    if any(k in head for k in ("[opsx 拒绝]", "[错误]", "[超时]", "[失败]", "[opsx 错误]")):
        return C_RED
    if any(k in head for k in ("审批戳已创建", "执行成功", "已恢复文件", "[完成]")):
        return C_GREEN
    if any(k in head for k in ("不可用", "降级", "视为用户拒绝")):
        return C_YELLOW
    return C_DIM

try:
    import readline  # noqa: F401 —— 导入即给 input() 加上行编辑与方向键历史
except ImportError:  # Windows 无 readline
    readline = None  # type: ignore[assignment]

HISTORY_FILE = tools.core.STATE_DIR / "repl_history"
HISTORY_LIMIT = 1000
_KEY_BEGIN = re.compile(r"""(?:(?:export\s+)?[A-Za-z_]\w*\s*=\s*["']?)?"""
                        r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----")
_KEY_END = re.compile(r"""-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----["']?""")
_KEY_DATA = re.compile(r"[A-Za-z0-9+/]+={0,2}")
_KEY_METADATA = re.compile(r"(?:Proc-Type:\s*4,ENCRYPTED|DEK-Info:\s*[\w-]+,[0-9a-fA-F]+)", re.I)


def _history_supported() -> bool:
    methods = ("get_current_history_length", "get_history_item", "replace_history_item")
    return all(callable(getattr(readline, method, None)) for method in methods)


def _redact_history() -> bool:
    changed = False
    inside_key = False
    for index in range(readline.get_current_history_length()):
        item = readline.get_history_item(index + 1)
        if item is None:
            continue
        lines = item.split("\n")
        next_item = readline.get_history_item(index + 2) or ""
        for i, line in enumerate(lines):
            value = line.strip()
            if _KEY_END.fullmatch(value):
                inside_key = False
                lines[i] = tools.core.REDACTED
                continue
            if _KEY_BEGIN.fullmatch(value):
                inside_key = True
            elif inside_key:
                following = lines[i + 1] if i + 1 < len(lines) else next_item.partition("\n")[0]
                # A short lowercase word can be a command after an interrupted paste (e.g. date).
                # It is a key fragment if the next line closes the frame.
                short_word = len(value) < 64 and value.isalpha() and value.islower()
                inside_key = (not value or bool(_KEY_METADATA.fullmatch(value))
                              or bool(_KEY_DATA.fullmatch(value)
                                      and (not short_word or _KEY_END.fullmatch(following.strip()))))
            if inside_key:
                lines[i] = tools.core.REDACTED
        safe = tools.core.redact("\n".join(lines))
        if safe != item:
            readline.replace_history_item(index, safe)
            changed = True
    return changed


def _load_history() -> None:
    if _history_supported() and HISTORY_FILE.exists():
        try:
            readline.read_history_file(str(HISTORY_FILE))
            if _redact_history():
                _save_history()
        except (OSError, NotImplementedError):
            pass


def _save_history() -> None:
    if not _history_supported():
        return
    try:
        _redact_history()
        readline.set_history_length(HISTORY_LIMIT)
        HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with tempfile.TemporaryDirectory(dir=HISTORY_FILE.parent) as tmp:
            path = Path(tmp) / "history"
            readline.write_history_file(str(path))
            os.chmod(path, 0o600)
            os.replace(path, HISTORY_FILE)
    except (OSError, NotImplementedError):
        pass


def _ask_style(question: str) -> tuple[str, str]:
    """确认框样式：R3/不可逆 → 红粗警示；其余需确认 → 黄色醒目。"""
    danger = any(k in question for k in ("R3", "不可逆", "无回滚"))
    if danger:
        return C_RED + C_BOLD, "⚠ 不可逆操作确认"
    return C_YELLOW, "agent 请求确认"


def _is_libedit() -> bool:
    return readline is not None and "libedit" in (getattr(readline, "__doc__", None) or "")


def make_prompt(text: str, color: str = C_CYAN + C_BOLD) -> str:
    """input() 提示符。

    GNU readline：\\001/\\002 包裹 ANSI 序列，告诉它这些字符不占显示宽度，
    否则 ↑/↓ 历史重绘时会按错误宽度擦除、留下残影。
    libedit（macOS 自带）：不支持忽略标记 → 退化为无色提示符，根治残影。
    """
    if not _USE_COLOR or _is_libedit():
        return text
    return f"\001{color}\002{text}\001{C_RESET}\002"


def _terminal_ask(question: str) -> str:
    question = markdown.terminal_text(tools.core.redact(question))
    border, title = _ask_style(question)
    line = "─" * 40
    print()
    print(_c(border, f"╭─ {title} {line}"))
    for ln in question.splitlines():
        print(_c(border, "│ ") + ln)
    print(_c(border, f"╰{line}{'─' * len(title)}"))
    try:
        return input(make_prompt("你的回答> ", border)).strip()
    except (EOFError, KeyboardInterrupt):
        return "（用户中断，视为拒绝）"


def copy_to_clipboard(text: str) -> str:
    """复制到系统剪贴板：macOS pbcopy，Linux wl-copy/xclip。返回结果说明。"""
    for cmd in (["pbcopy"], ["wl-copy"], ["xclip", "-selection", "clipboard"]):
        if shutil.which(cmd[0]):
            try:
                subprocess.run(cmd, input=text, text=True, check=True,
                               capture_output=True, timeout=5)
                return f"已复制到剪贴板（{cmd[0]}，{len(text)} 字符）"
            except (subprocess.SubprocessError, OSError) as e:
                return f"[复制失败] {cmd[0]}: {e}"
    return "[复制失败] 未找到 pbcopy / wl-copy / xclip，请手动复制"


class ReplState:
    def __init__(self, model: str | None):
        self.model = model
        self.session = sess_mod.Session()
        self.last_reply = ""  # 原始 markdown，供 /copy 使用

    def reply(self, text: str) -> None:
        self.last_reply = text
        print(f"\n{markdown.render(text, color=_USE_COLOR)}\n", flush=True)

    def emit(self, kind: str, payload) -> None:
        if kind == "text":
            self.reply(payload)
        elif kind == "tool":
            if payload["phase"] == "call":
                args_preview = str(payload["args"])[:200]
                print(_c(C_CYAN, f"  ▸ 调用 {payload['name']}({args_preview})"))
            else:
                preview = payload["result"].replace("\n", " ")[:200]
                print(_c(result_color(payload["result"]),
                         f"  ◂ {payload['name']}: {preview}"))


def _continue_goal(state: "ReplState", ctx: tools.ToolContext) -> None:
    """一轮结束后按目标状态自动续跑，直到完成/受阻/轮次用尽。"""
    ctx = copy.copy(ctx)
    ctx.goal_continuation = False  # 续跑轮可结束目标，但新增和重置预算须等用户输入。
    while True:
        try:
            msg = goal_mod.continuation(state.session.id)
        except goal_mod.GoalError as e:
            warn(f"[目标] {e}")
            return
        if not msg:
            return
        info("↻ 目标续跑中…")
        loop.run_turn(msg, state.session, ctx, on_event=state.emit,
                      model=state.model, on_delta=state.reply)


def _pick_session() -> sess_mod.Session | None:
    """列出历史会话并让用户选择恢复。"""
    sessions = sess_mod.list_sessions()
    if not sessions:
        info("(无历史会话)")
        return None
    for i, s in enumerate(sessions[:20], 1):
        ts = datetime.datetime.fromtimestamp(s["mtime"]).strftime("%m-%d %H:%M")
        detail = markdown.terminal_text(f"[{ts}] {s['id']}（{s['turns']} 轮）{s['preview']}")
        print(f"  {_c(C_CYAN, str(i).rjust(2) + '.')} {detail}")
    try:
        choice = input(make_prompt("恢复哪个会话（编号，回车取消）> ", C_CYAN)).strip()
    except (EOFError, KeyboardInterrupt):
        return None
    if not choice.isdigit() or not (1 <= int(choice) <= len(sessions[:20])):
        return None
    picked = sessions[int(choice) - 1]
    try:
        return sess_mod.Session(picked["id"])
    except (OSError, ValueError) as e:
        # 损坏/刚被并发修剪的会话文件不该炸掉 REPL：警告后留在当前会话
        warn(f"[会话恢复失败] {picked['id']}: {e}")
        return None


def _pause_goal(state: ReplState) -> None:
    try:
        if (goal_mod.get(state.session.id) or {}).get("status") == "active":
            goal_mod.update(state.session.id, "pause")
    except goal_mod.GoalError as e:
        warn(f"[目标] {e}")


def main(model: str | None = None) -> int:
    state = ReplState(model)
    ctx = tools.ToolContext(ask_user=_terminal_ask if sys.stdin.isatty() else None, model=model,
                            session_id=state.session.id, goal_continuation=True)
    _load_history()
    info(f"ops-agent REPL（会话 {state.session.id}，模型 {model or '默认'}）。")
    info("/new 新会话 · /resume 恢复会话 · /goal 查看/暂停/恢复目标 · "
         "/copy [all] 复制回复 · /quit 退出 · ↑/↓ 翻历史")
    prompt = make_prompt("ops> ")
    while True:
        try:
            line = input(prompt).strip()
        except (EOFError, KeyboardInterrupt):
            print()
            _save_history()
            return 0
        if not line:
            continue
        if line in ("/quit", "/exit", "/q"):
            _save_history()
            return 0
        if line == "/new":
            state.session = sess_mod.Session()
            ctx.session_id = state.session.id
            state.last_reply = ""
            ok(f"已开启新会话 {state.session.id}")
            continue
        if line == "/resume":
            picked = _pick_session()
            if picked:
                state.session = picked
                ctx.session_id = picked.id
                state.last_reply = ""
                ok(f"已恢复会话 {picked.id}（{len(picked.messages)} 条消息）")
            continue
        if line == "/goal" or line.startswith("/goal "):
            try:
                sub = line[len("/goal"):].strip()
                if sub in ("stop", "pause"):
                    goal_mod.update(state.session.id, "pause")
                    ok("目标已暂停（/goal resume 可恢复）")
                elif sub == "resume":
                    goal_mod.update(state.session.id, "resume")
                    ok("目标已恢复（续跑预算已重置）")
                    _continue_goal(state, ctx)
                else:
                    info(goal_mod.format_one(goal_mod.get(state.session.id)))
            except (goal_mod.GoalError, loop.llm.LLMError) as e:
                warn(f"[目标] {e}")
            except KeyboardInterrupt:
                _pause_goal(state)
                warn("\n[已打断当前轮次]")
            continue

        if line.startswith("/copy"):
            if line.strip() == "/copy all":
                text = "\n\n".join(m["content"] for m in state.session.messages
                                   if m.get("role") == "assistant" and m.get("content"))
            else:
                text = state.last_reply
            if text:
                result = copy_to_clipboard(text)
                (ok if result.startswith("已复制") else error)(result)
            else:
                info("(暂无可复制的回复)")
            continue
        try:
            loop.run_turn(line, state.session, ctx, on_event=state.emit,
                          model=state.model, on_delta=state.reply)
            _continue_goal(state, ctx)
        except loop.llm.LLMError as e:
            error(f"[LLM 错误] {e}")
        except KeyboardInterrupt:
            _pause_goal(state)
            warn("\n[已打断当前轮次]")
