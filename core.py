"""opsx 核心库：纯函数，CLI 与未来 MCP server 共用。"""
from __future__ import annotations

import difflib
import hashlib
import fcntl
import fnmatch
import glob
import json
import math
import os
import re
import selectors
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

STATE_DIR = Path(os.environ.get("OPSX_STATE_DIR", str(Path.home() / ".ops-agent")))
REPO_DIR = Path(__file__).resolve().parent

_RANK = {"R0": 0, "R1": 1, "R2": 2, "R3": 3}
MAX_APPROVAL_USES = 100      # 单个审批戳最多可用次数（防止"一次批准、长期免检"）


class OpsxError(Exception):
    pass


class OutputLimitExceeded(OpsxError):
    """命令输出超过采集上限，进程已被终止。

    单独一类：远程命令因此中断时，远端可能仍在执行，调用方须按 unknown 处理
    而不是 failed。本机进程组已被 killpg，与超时同样归为明确失败。"""


class TargetBusy(OpsxError):
    """目标正被另一次变更占用。单独一类是为了让调用方区分"并发冲突"与其它错误：
    前者要用自己的退出码/提示（不是"你的命令有问题"）。"""


# ---- 秘密脱敏与敏感文件：模型请求、会话、审计、输出落盘共用同一出口 ----
# 只是降低外泄概率的启发式：不宣称能识别所有秘密（加密内容、二进制、自定义格式会漏）。

REDACTED = "[已脱敏]"
SECRET_ENV_KEYS = ("OPSAGENT_API_KEY", "OPSAGENT_A2A_TOKEN", "OPSAGENT_SMTP_PASSWORD")
READ_OUTPUT_LIMIT = 32 * 1024 * 1024
# 变更命令的输出上限：比只读路径宽（完整输出是执行证据），但不再无界——
# Popen.communicate 会把 stdout+stderr 全量缓冲进内存。
CHANGE_OUTPUT_LIMIT = 128 * 1024 * 1024
# 快照/回滚链路把文件整份读进内存（本机 read_bytes，远程经 SSH stdout），
# 超过它的文件不支持自动快照与回滚：报错中止变更，而不是把 agent 内存打满。
SNAPSHOT_FILE_LIMIT = 1024 * 1024 * 1024
_PEM_KEY = re.compile(r"-----BEGIN[ A-Z0-9]*PRIVATE KEY-----.*?-----END[ A-Z0-9]*PRIVATE KEY-----",
                      re.S)
_AUTH_HEADER = re.compile(r"(?i)\b(authorization\s*:\s*(?:bearer|basic|token)\s+)\S+")
_SECRET_NAME = re.compile(
    r"(?i)(?:password|passwd|secret|token|api[_-]?key|apikey|access[_-]?key|"
    r"private[_-]?key|credential|auth)")
# 普通词恰好含凭据关键字（author / authority / secretary / tokenizer…）：不是键名。
# 用显式白名单而不是收紧关键字——不在表里的词仍按凭据方向处理，宁可多脱不可漏脱。
_BENIGN_NAME = re.compile(
    r"(?i)^(?:[a-z0-9]+[_\-.])?"
    r"(?:authors?|authored|authoring|authorit(?:y|ies)|secretar(?:y|ies)|tokeni[sz]\w*)"
    r"(?:[_\-.](?:name|names|email|id|url|date|time|by|info|since|until))?$")
# 键名两段刻意有界（{0,64}）：无界的 `[A-Za-z0-9_.-]*` 会在每个词边界把剩余整段
# 扫到串尾再回溯，连字符/点密集的长串（minified JS、URL-safe base64、签名段）是
# 平方级耗时——4.5 万字符 8 秒、32 万字符要数小时，脱敏本身就能把 agent 卡死。
# 代价是键名前缀超过 64 字符的赋值不再被这条规则识别；现实里的配置键远短于此。
_SECRET_KV = re.compile(
    r"(?i)([\"']?)\b([A-Za-z0-9_.-]{0,64}(?:password|passwd|secret|token|api[_-]?key|apikey|"
    r"access[_-]?key|private[_-]?key|credential|auth)[A-Za-z0-9_.-]{0,64})\1"
    r"(\s*[=:]\s*)(\"[^\"]*\"|'[^']*'|\S+)")
_TOKEN = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"xox[abprs]-[A-Za-z0-9-]{10,}|(?:AKIA|ASIA)[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,})\b")

# 命中即视为凭据文件（read 直接拒绝；命令里出现即拒绝，避免内容进模型或落盘）。
_SENSITIVE_FILE_PATTERNS = [
    r"(?i)(?:^|/)id_(?:rsa|dsa|ecdsa|ed25519)$",
    r"(?i)(?:^|/)\.env(?:\.(?!example$|sample$|template$)[^/\s]+)?$",
    r"(?i)(?:^|/)\.(?:netrc|pgpass|git-credentials|npmrc|pypirc|my\.cnf)$",
    r"(?i)(?:^|/)[^/\s]+\.(?:key|p12|pfx|jks|keystore)$",
    r"(?i)(?:^|/)[^/\s]*(?:priv|secret)[^/\s]*\.pem$",
    r"(?:^|/)\.ssh/(?:id_[^/\s]+|identity)$",
    r"(?i)(?:^|/)\.kube/config$",
    r"(?i)(?:^|/)\.aws/credentials$",
    r"(?i)(?:^|/)\.docker/config\.json$",
    r"(?:^|/)\.config/gh/hosts\.yml$",
    r"(?i)(?:^|/)ssh_host_[^/\s]*_key$",
    r"(?:^|/)etc/kubernetes/[^/\s]*\.conf$",
    r"(?i)(?:^|/)private/[^/\s]+\.pem$",
    r"(?:^|/)(?:shadow|gshadow)$",
    # 通知配置里的 webhook URL / SMTP 密码本身就是凭据（Slack/钉钉的 path 即 token）：
    # 0600 挡不住同 uid 的模型进程，必须按敏感文件拦截读取。
    r"(?:^|/)\.ops-agent/notify\.json$",
]
# 敏感目录：read 拒绝；命令仅在"会打印内容"时拒绝（ls -l ~/.ssh 仍可用于确认权限）。
_SENSITIVE_DIR_PATTERNS = [
    r"(?i)(?:^|/)\.ssh(?:/|$)",
    r"(?i)(?:^|/)\.aws(?:/|$)",
    r"(?i)(?:^|/)\.gnupg(?:/|$)",
    r"(?i)(?:^|/)\.kube(?:/|$)",
    r"(?i)(?:^|/)\.config/gcloud(?:/|$)",
    r"(?:^|/)\.ops-agent/snapshots(?:/|$)",  # 默认状态目录：快照原件供恢复，不读进模型
    # 整个状态目录的递归读取会顺带扫到 notify.json（webhook/SMTP 凭据）。只匹配目录本身，
    # ~/.ops-agent/reports/*.md 这类子路径不受影响（巡检报告仍要能读）。
    r"(?:^|/)\.ops-agent/?$",
]
# k8s Secret 值：默认表格/describe 不输出值，-o yaml/json/jsonpath 等会输出明文（base64）。
_KUBECTL_GET_SECRET = re.compile(r"\bkubectl\b.*?\bget\b.*?\bsecrets?\b", re.I)
_KUBECTL_VALUE_OUTPUT = re.compile(
    r"\s-o(?:=(?!name\b)\S+|\s+(?!name\b)\S+|(?![=\s]|name\b)\S+)"
    r"|\s--output(?:=|\s+)(?!name\b)\S+"
    r"|\s--template(?:=|\s+)\S+"
    r"|\s--go-template(?:-file)?(?:=|\s+)\S+", re.I)
_CONTENT_READERS = frozenset({
    "cat", "less", "more", "head", "tail", "grep", "egrep", "fgrep", "strings", "xxd",
    "od", "hexdump", "base64", "base32", "awk", "sed", "cut", "tr", "dd", "cp", "mv",
    "scp", "rsync", "tar", "zip", "gzip", "gunzip", "openssl", "ssh-keygen", "python",
    "python3", "perl", "ruby", "node", "bash", "sh", "zsh", "source", "curl", "wget",
    "vi", "vim", "nano",
})
MAX_SENSITIVE_GLOB_MATCHES = 1024


def _secret_name(name) -> bool:
    """键名/词是否指向凭据。普通词（author 等）虽含关键字也不算。"""
    key = str(name).strip()
    return bool(_SECRET_NAME.search(key)) and not _BENIGN_NAME.match(key)


def _redact_kv(match) -> str:
    if not _secret_name(match.group(2)):
        return match.group(0)
    return match.group(1) + match.group(2) + match.group(1) + match.group(3) + REDACTED


def redact(text: str) -> str:
    """把常见凭据/私钥换成占位符；幂等，可重复用于同一段文本。"""
    if not isinstance(text, str) or not text:
        return text
    for key in SECRET_ENV_KEYS:
        secret = os.environ.get(key, "")
        if len(secret) > 4:
            text = text.replace(secret, REDACTED)
    text = _PEM_KEY.sub(REDACTED + " 私钥", text)
    text = _AUTH_HEADER.sub(r"\1" + REDACTED, text)
    text = _SECRET_KV.sub(_redact_kv, text)
    return _TOKEN.sub(REDACTED, text)


def redact_obj(value, *, leaf=None):
    """会话记录脱敏：字符串脱敏，dict/list 递归复制（不改原对象）。

    leaf：替换叶子字符串的处理（接收并返回一个值），默认 redact。它同时是各持久化
    通道（会话装载、执行记录、事件…）共用的"嵌套过深"闸门——递归形状只在这里定义
    一次。只想借这道闸门探测结构、不需要真脱敏的调用方（会话列表）传一个原样返回的
    leaf：遍历路径与栈消耗完全相同，但不跑正则。
    """
    leaf = leaf or redact
    if isinstance(value, str):
        return leaf(value)
    if isinstance(value, dict):
        return {k: (REDACTED if isinstance(v, str) and v and _secret_name(k)
                    else redact_obj(v, leaf=leaf)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_obj(v, leaf=leaf) for v in value]
    return value


def sensitive_path(path: str) -> bool:
    if not isinstance(path, str):
        return False
    real = os.path.realpath(os.path.expanduser(path))
    return (real == os.path.realpath(STATE_DIR / "notify.json") or
            any(re.search(p, path) for p in _SENSITIVE_FILE_PATTERNS))


def sensitive_dir(path: str) -> bool:
    if not isinstance(path, str):
        return False
    real = os.path.realpath(os.path.expanduser(path))
    snapshots = os.path.realpath(STATE_DIR / "snapshots")
    return (real == os.path.realpath(STATE_DIR) or real == snapshots or
            real.startswith(snapshots + os.sep) or
            _protected_state_copy(real) or
            any(re.search(p, path) for p in _SENSITIVE_DIR_PATTERNS))


def _protected_state_copy(path: str) -> bool:
    """备份和恢复副本含未脱敏原件，尚未切换状态目录时也保护读取出口。"""
    candidate = Path(path)
    for directory in (candidate, *candidate.parents):
        try:
            # manifest is published last; an interrupted backup still contains raw
            # credentials in state.tar and needs the same read protection.
            if (directory / "state.tar").is_file():
                return True
            if ((directory / ".ops-agent-recovered").is_file()
                    and directory != Path(os.path.realpath(STATE_DIR))):
                return True
        except OSError:
            continue
    return False


def _path_probes(cand: str) -> list[str]:
    """候选路径的等价写法：原样、词法归一、去掉 glob 段后的目录。

    `grep -r x ~/.ops-agent/.`、`~/.ops-agent/*`、`~/.ops-agent/n*` 指向同一目录，
    只按原始字符串匹配会被绕过；这里把候选归一后再判。
    """
    out = []
    for value in (cand, os.path.expandvars(cand)):
        if not value:
            continue
        norm = os.path.normpath(value)
        for probe in (value, norm):
            if probe not in out:
                out.append(probe)
        parts = norm.split("/")
        while parts and any(ch in parts[-1] for ch in "*?["):
            parts.pop()
        trimmed = "/".join(parts) or "/"
        if trimmed not in out:
            out.append(trimmed)
    return out


def sensitive_command(cmd: str, strict: bool = False) -> str | None:
    """命令入口的敏感文件限制：返回命中的路径，命中则整条命令拒绝。

    保守策略：引用凭据文件一律拒绝；敏感目录只有会打印内容的命令才拒绝。
    strict=True 用于远程命令：本机无法 stat 目标机文件，裸文件名也按敏感处理。
    """
    if not isinstance(cmd, str):
        return None
    for seg in _segments(cmd):
        try:
            lexer = shlex.shlex(seg, posix=True, punctuation_chars="<>")
            lexer.whitespace_split = True
            lexer.commenters = ""
            words = list(lexer)
        except ValueError:
            words = seg.split()
        if not words:
            continue
        # Shell removes quotes and escapes inside words before invoking kubectl.
        # Checking only the source text misses e.g. se''crets and --r''aw.
        parsed = " ".join(words)
        command = words[0]
        if command.startswith("KUBECONFIG=") and len(words) > 1:
            command = words[1]
        glob_hit = _sensitive_content_glob(seg, command, strict)
        if glob_hit:
            return glob_hit
        if command == "kubectl" and _has_option_expansion(seg, words):
            return "kubectl 动态资源/选项展开（无法确认是否输出 Secret/集群凭据）"
        if _KUBECTL_GET_SECRET.search(parsed) and _KUBECTL_VALUE_OUTPUT.search(parsed):
            return "kubectl get secret -o yaml/json（禁止输出 Secret 值）"
        if (re.search(r"\bkubectl\b.*\b(?:get|config\s+view)\b", parsed)
                and any(w == "--raw" or w.startswith("--raw=") for w in words)):
            return "kubectl --raw（禁止绕过 Secret/集群凭据读取保护）"
        if not strict and Path(words[0]).name == "ssh" and len(words) > 1:
            inner = sensitive_command(words[-1], strict=True)  # ssh host "cat id_rsa"
            if inner:
                return inner
        readers = any(Path(w).name in _CONTENT_READERS for w in words)
        skip_next = False
        for w in words:
            if skip_next:  # find -name id_rsa / --kubeconfig path：参数不是被读取的文件
                skip_next = False
                continue
            if re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", w):
                continue  # 环境变量赋值不是读取文件（KUBECONFIG=... kubectl get）
            if w.startswith(("--kubeconfig=", "-kubeconfig=")):
                continue  # kubectl 读 kubeconfig 输出的是集群信息，不是文件内容
            if w in ("-name", "-iname", "--name", "--kubeconfig", "-kubeconfig"):
                skip_next = True
                continue
            cand = w.split("=", 1)[1] if w.startswith("-") and "=" in w else w
            cand = cand.strip("'\"")
            if not cand or cand.startswith("-"):
                continue
            # 裸文件名可能是搜索词（grep id_rsa app.log）：只有确实指向当前目录里的
            # 敏感文件时才拒绝；带路径分隔符/~/点前缀的一律按路径处理。
            if "/" not in cand and "~" not in cand and not os.path.isfile(
                    os.path.expanduser(cand)) and not strict:
                continue
            for probe in _path_probes(cand):
                if sensitive_path(probe):
                    return cand
                expanded = os.path.expanduser(probe)
                real = os.path.realpath(expanded)
                if real != probe and sensitive_path(real):
                    return cand  # 符号链接/相对路径最终指向凭据文件
                if readers and (sensitive_dir(probe) or sensitive_dir(real)):
                    return cand
                    # 目录规则也要看 realpath：cd 到软链目录再 cat 同样不该放行
    return None


def validate_arguments(value, schema: dict, path: str = "参数") -> None:
    types = {"string": str, "integer": int, "boolean": bool,
             "object": dict, "array": list}
    kind = schema.get("type")
    if kind in types and (not isinstance(value, types[kind]) or
                          (kind == "integer" and isinstance(value, bool))):
        raise OpsxError(f"{path} 须为 {kind}")
    if "enum" in schema and value not in schema["enum"]:
        raise OpsxError(f"{path} 须为 {schema['enum']} 之一")
    if kind == "object":
        for key in schema.get("required", []):
            if key not in value:
                raise OpsxError(f"缺少参数: {path}.{key}")
        for key, child in schema.get("properties", {}).items():
            if key in value:
                validate_arguments(value[key], child, f"{path}.{key}")
    elif kind == "array":
        for i, child in enumerate(value):
            validate_arguments(child, schema.get("items", {}), f"{path}[{i}]")


def load_config() -> dict:
    cfg = {"readonly_patterns": [], "risk_rules": {"R1": [], "R2": [], "R3": []}}
    _parse_config(REPO_DIR / "config.yaml", cfg)
    override = STATE_DIR / "config.override.yaml"
    if override.exists():
        _parse_config(override, cfg)
    return cfg


def _parse_config(path: Path, cfg: dict) -> None:
    """极简行解析：顶层 `key:` 开段，`- value` 为条目，# 为注释。值为原始正则。"""
    section = None
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeError) as e:
        raise OpsxError(f"配置读取失败 {path}: {e}") from e
    for lineno, raw in enumerate(lines, 1):
        line = raw.rstrip()
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if s.endswith(":") and not s.startswith("- "):
            section = s[:-1]
            if section not in ("readonly_patterns", "risk_rules", "R1", "R2", "R3"):
                raise OpsxError(f"配置段非法 {path}:{lineno}: {section}")
            continue
        if s.startswith("- ") and section:
            item = s[2:].strip()
            try:
                re.compile(item)
            except re.error as e:
                raise OpsxError(f"配置正则非法 {path}:{lineno}: {e}") from e
            if section == "readonly_patterns":
                cfg["readonly_patterns"].append(item)
            elif section in ("R1", "R2", "R3"):
                cfg["risk_rules"][section].append(item)
            else:
                raise OpsxError(f"配置条目位置非法 {path}:{lineno}")
        else:
            raise OpsxError(f"配置语法非法 {path}:{lineno}: {s}")


def classify(cmd: str, target: str | None = None) -> tuple[str, str | None]:
    """复合命令分段取最高风险级。返回 (级别, 命中的最高风险分段)。

    target 非空表示命令将在注册的远程目标上执行：本机白名单里个别命令
    （裸 `env`）对远端收紧为 R2，见 `_remote_only_blocked`。
    """
    if not isinstance(cmd, str) or not cmd.strip(" \t\n"):
        raise OpsxError("命令须为非空字符串")
    config = load_config()
    ssh_level = _classify_ssh(cmd.strip(" \t\n"))
    if ssh_level is not None:
        return ssh_level, cmd if ssh_level != "R0" else None
    remote = target is not None
    level, matched = "R0", None
    for seg in _segments(cmd):
        seg_level = _classify_single(seg, config, remote=remote)
        if _RANK[seg_level] > _RANK[level]:
            level, matched = seg_level, seg
    return level, matched


def _classify_ssh(cmd: str) -> str | None:
    m = re.fullmatch(r'ssh[ \t]+([A-Za-z0-9_@.\[\]:][A-Za-z0-9_@.\[\]:-]*)[ \t]+"([^"\\]+)"[ \t]*', cmd)
    if not m:
        return None
    if _has_shell_expansion(cmd):
        return "R2"  # 外层双引号先由本地 shell 展开，内层单引号不能保护它。
    inner = m[2]
    if re.search(r"(?:^|[;&|\n])\s*env\b", inner) or is_kubectl_diff(inner):
        return "R2"  # 裸 SSH 无法清理远程环境
    return classify(inner)[0]


def _shell_syntax(text: str) -> str:
    """Mask quoted/escaped data and comments, preserving shell operator offsets."""
    # 非空白占位保留参数边界，避免把引用的重定向目标跳过并借用后续 /dev/null。
    masked = list(text)
    quote, in_word = None, False
    i = 0
    while i < len(text):
        ch = text[i]
        if quote == "'":
            masked[i] = "\0"
            if ch == "'":
                quote = None
        elif ch == "\\":
            masked[i] = "\0"
            if i + 1 < len(text) and (quote is None or text[i + 1] in '$`"\\\n'):
                i += 1
                masked[i] = "\0"
                if text[i] != "\n":
                    in_word = True
        elif ch == '"' or (ch == "'" and quote is None):
            masked[i] = "\0"
            quote = None if quote == ch else ch
            in_word = True
        elif quote is not None:
            masked[i] = "\0"
        elif ch == "#":
            if not in_word:
                end = text.find("\n", i)
                end = len(text) if end < 0 else end
                masked[i + 1:end] = " " * (end - i - 1)
                i = end - 1
            else:
                masked[i] = "\0"
        else:
            in_word = ch not in " \t\n;|&()<>"
        i += 1
    return "".join(masked)


def _has_shell_expansion(seg: str) -> bool:
    """Unexpanded shell parameters can manufacture otherwise forbidden options."""
    seg = _strip_comment(seg)
    quote = None
    i = 0
    while i < len(seg):
        ch = seg[i]
        if quote == "'":
            if ch == "'":
                quote = None
        elif ch == "\\":
            i += 1
        elif ch == '"':
            quote = None if quote == '"' else '"'
        elif ch == "'" and quote is None:
            quote = "'"
        elif ch == "`" or (ch == "$" and i + 1 < len(seg) and (
                seg[i + 1].isalnum() or seg[i + 1] in "_{([@*#?-$!"
                or (quote is None and seg[i + 1] in "'\""))):
            return True
        i += 1
    return False


def _shell_tokens(seg: str) -> list[tuple[str, set[str]]]:
    """Decode words while retaining which wildcard/brace characters are active."""
    tokens = []
    token, active, quote = [], set(), None
    i = 0
    while i <= len(seg):
        ch = seg[i] if i < len(seg) else " "
        if quote == "'":
            if ch == "'":
                quote = None
            else:
                token.append(ch)
        elif ch == "\\" and i + 1 < len(seg):
            i += 1
            token.append(seg[i])
        elif ch == '"':
            quote = None if quote == '"' else '"'
        elif ch == "'" and quote is None:
            quote = "'"
        elif ch == "#" and quote is None and not token:
            break
        elif ch.isspace() and quote is None:
            if token:
                tokens.append(("".join(token), active))
            token, active = [], set()
        else:
            token.append(ch)
            if quote is None and ch in "*?[{},":
                active.add(ch)
        i += 1
    return tokens


def _sensitive_content_glob(seg: str, command: str, strict: bool) -> str | None:
    if Path(command).name not in _CONTENT_READERS:
        return None
    matched = 0
    for token, active in _shell_tokens(seg):
        if "{" in active and "}" in token and ("," in active or ".." in token):
            return f"{token}（内容读取不允许未引用的 brace 展开，请先列出文件并指定明确路径）"
        if not active.intersection("*?["):
            continue
        if strict:
            return f"{token}（远程内容通配无法核实敏感路径，请先列出文件并指定明确路径）"
        pattern = os.path.expanduser(os.path.expandvars(token))
        for candidate in glob.iglob(pattern):
            matched += 1
            if matched > MAX_SENSITIVE_GLOB_MATCHES:
                return f"{token}（通配匹配超过 {MAX_SENSITIVE_GLOB_MATCHES} 项，无法完成敏感路径检查）"
            real = os.path.realpath(candidate)
            if (sensitive_path(candidate) or sensitive_path(real)
                    or sensitive_dir(candidate) or sensitive_dir(real)):
                return candidate
    return None


def _has_option_expansion(seg: str, words: list[str]) -> bool:
    """Recognize glob/brace syntax manufacturing flags or kubectl resources.

    Only commands with known write/helper options need this check. Quoted
    patterns and path-prefixed globs remain ordinary read arguments.
    """
    command = words[0] if words else ""
    if command.startswith("KUBECONFIG=") and len(words) > 1:
        command = words[1]
    if command not in ("find", "git", "journalctl", "less", "docker", "kubectl"):
        return False
    flags = ("-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint", "-fprint0",
             "-fprintf", "-fls", "--output", "--open-files-in-pager", "--upload-pack",
             "--exec", "--ext-diff", "--textconv", "--rotate", "--flush", "--sync",
             "--vacuum-time", "--vacuum-size", "--vacuum-files", "--setup-keys",
             "--update-catalog", "--relinquish-var", "--smart-relinquish-var",
             "--log-file", "--LOG-FILE", "-o", "-O")
    tokens = _shell_tokens(seg)
    for token, active in tokens:
        if not active or token.startswith(("/", "./", "../")):
            continue
        glob = bool(active.intersection("*?["))
        brace = "{" in active and "}" in token and ("," in active or ".." in token)
        if command == "kubectl" and (glob or brace):
            return True  # se* / se{cret,crets} can reveal Secret values without naming them.
        if glob and (token.startswith("-") or any(
                fnmatch.fnmatchcase(flag, token) for flag in flags)):
            return True
        if brace:
            if token.startswith(("-", "{")):
                return True
    return False


def _remote_only_blocked(seg: str) -> bool:
    """远程执行时按 R2 处理的本机只读命令：裸 `env`。

    config.yaml 对裸 `ssh 主机 "env"` 的拒绝只覆盖 `_classify_ssh`；同一件事经
    `bash` 工具的 target 参数（`_classify_single`）下发时曾按本机白名单放行 R0，
    远程环境变量（更可能含生产密钥）就进了模型上下文。收紧点放在判定里而不是
    靠调用方记得：check / approve / _stamp_valid / exec_change 都按目标分类。
    `env` 带参数（`env FOO=1 cmd`）本来就不在只读白名单里。
    """
    try:
        words = shlex.split(_strip_comment(seg))
    except ValueError:
        return False
    return bool(words) and words[0] == "env"


def _has_write_marker(seg: str) -> bool:
    """白名单形状但藏写行为时不按只读放行。

    覆盖：重定向（仅 stderr 到 /dev/null 或 fd 复制豁免）、`&>`全量重定向、
    tee、find -exec/-delete、命令替换（`$(...)`/反引号，可在只读命令里藏任意写操作）。
    """
    try:
        words = shlex.split(_strip_comment(seg))
    except ValueError:
        return True  # 不能可靠解析的 shell 片段不作为只读放行。
    if words and words[0].startswith("KUBECONFIG="):
        words = words[1:]  # 与 _classify_single 的赋值前缀处理一致。
    parsed = " ".join(words)
    if _has_option_expansion(seg, words):
        return True
    command = words[0] if words else ""
    if (command == "kubectl" and len(words) > 1 and words[1] in _KUBECTL_DRY_RUN_VERBS
            and not _kubectl_preview_dry_run(words[2:])):
        return True
    syntax = _shell_syntax(seg)
    if command == "find" and re.search(
            r"-(?:exec|execdir|ok|okdir|delete|fprint|fprint0|fprintf|fls)\b", parsed):
        return True
    if _has_shell_expansion(seg) or "<(" in syntax or ">(" in syntax:
        return True
    if re.search(r"&>{1,2}", syntax):
        return True
    long_options = [w.partition("=")[0] for w in words
                    if w.startswith("--") and w != "--"]
    dangerous_options = ("--rotate", "--flush",
                         "--sync", "--relinquish-var", "--smart-relinquish-var",
                         "--setup-keys", "--update-catalog", "--vacuum-time",
                         "--vacuum-size", "--vacuum-files")
    # getopt/parse-options commonly accept unique abbreviations of long flags.
    if command == "journalctl" and any(
            full.startswith(option) for option in long_options for full in dangerous_options):
        return True
    if words[:3] == ["docker", "compose", "config"] and any(
            (w.startswith("-o") and not w.startswith("--"))
            or (w.startswith("--") and w != "--" and any(
                flag.startswith(w.partition("=")[0]) for flag in ("--output", "--lock-image-digests")))
            for w in words[3:]):
        return True
    if words and words[0] == "git":
        if any(full.startswith(option) for option in long_options
               for full in ("--output", "--open-files-in-pager", "--upload-pack",
                            "--exec", "--ext-diff", "--textconv")):
            return True  # 这些看似读取的命令可显式运行任意 helper。
        if len(words) > 1 and words[1] == "grep" and any(
                w.startswith("-") and not w.startswith("--") and "O" in w
                for w in words[2:]):
            return True  # git grep -O[<pager>] 可指定任意程序。
    if words and words[0] == "less" and any(
            w.startswith("+") or (w.startswith("--") and w != "--" and any(
                option.startswith(w.partition("=")[0]) for option in ("--log-file", "--LOG-FILE")))
            or (w.startswith("-") and not w.startswith("--") and any(c in w for c in "oO"))
            for w in words[1:]):
        return True  # 初始命令可含 shell escape；-o/-O 会写日志文件。
    for m in re.finditer(r"(\d*)>{1,2}[ \t]*((?:&[0-9]+|/dev/null)(?=[ \t]|$))?", syntax):
        if m.group(1) != "2" or m.group(2) is None:
            return True
    return False


def _classify_single(seg: str, config: dict, remote: bool = False) -> str:
    ssh_level = _classify_ssh(seg)
    if ssh_level is not None:
        return ssh_level
    # KUBECONFIG=... 只改变选中的集群，不改变执行的二进制：覆盖默认 kubeconfig 的只读排查照常放行。
    # 写标记仍看原始段：赋值里的 $(...) 不能在剥离后被忘掉。
    raw = seg
    seg = re.sub(r"^KUBECONFIG=[^\s]+[ \t]+", "", seg)
    if remote and _remote_only_blocked(seg):
        return "R2"
    for pat in config["readonly_patterns"]:
        if re.search(pat, seg):
            if _has_write_marker(raw):
                break  # 带写标记：跳过只读放行，落入风险规则
            return "R0"
    for pat in config["risk_rules"]["R3"]:
        if re.search(pat, seg):
            return "R3"
    for pat in config["risk_rules"]["R2"]:
        if re.search(pat, seg):
            return "R2"
    for pat in config["risk_rules"]["R1"]:
        if re.search(pat, seg):
            return "R1"
    return "R2"  # 未知命令安全方向默认


AUDIT_ROTATE_BYTES = 10 * 1024 * 1024  # ponytail: 单备份轮转 audit.jsonl.1，需要多代次再加


def _ensure_state_dir() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(STATE_DIR, 0o700)


def _append_jsonl(path: Path, record: dict) -> None:
    """Append under the log's writer lock, preserving entries after a torn write."""
    line = json.dumps(record, ensure_ascii=False).encode("utf-8", "backslashreplace") + b"\n"
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "ab") as handle:
        os.fchmod(handle.fileno(), 0o600)
        size = os.fstat(handle.fileno()).st_size
        if size and os.pread(handle.fileno(), 1, size - 1) != b"\n":
            handle.write(b"\n")
        handle.write(line)


def audit(event: str, **fields) -> None:
    _ensure_state_dir()
    path = STATE_DIR / "audit.jsonl"
    # 常规记录同样脱敏：审计留证据，不长期保存明文密钥/私钥。
    rec = {"ts": datetime.now(timezone.utc).isoformat(), "event": event,
           **redact_obj(fields)}
    with open(STATE_DIR / "audit.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.exists() and path.stat().st_size > AUDIT_ROTATE_BYTES:
            os.replace(path, STATE_DIR / "audit.jsonl.1")
        _append_jsonl(path, rec)


def _safe_audit(event: str, **fields) -> None:
    """变更路径的审计写入：失败不打断已完成的变更，但必须让人看见。

    为什么不能直接用 audit：一次 exec 已经执行完，此时 audit 因磁盘满抛 OSError，
    会把"执行完成"变成"调用方收到异常、看不到输出"，进而可能被当成"没执行"重跑。
    """
    try:
        audit(event, **fields)
    except OSError as e:
        print(f"[opsx] 警告：审计写入失败（{type(e).__name__}: {e}）——"
              "本次变更状态以 executions 记录为准，但缺审计留痕", file=sys.stderr)


def normalize(cmd: str) -> str:
    if re.search(r"['\"\\\n\r]", cmd):
        return cmd  # 引号、转义及换行中的空白会改变 shell 语义
    return re.sub(r"[ \t]+", " ", cmd.strip(" \t"))


# ---- 审批绑定的实际执行环境 ----
# 同一命令在不同主机 / 目录 / k8s context / KUBECONFIG 下语义不同：批准后环境变化即失效。

_SEGMENT_RE = re.compile(r"&&|\|\||[;|\n]|(?<!>)&(?!>)")
_KUBECTL_SEG_RE = re.compile(r"(?:^|[\s/\"'])kubectl(?=[\s\"']|$)")


def _segments(cmd: str) -> list[str]:
    """仅按未引用、未转义的 shell 分隔符切段，保留原始参数。"""
    parts, start = [], 0
    for match in _SEGMENT_RE.finditer(_shell_syntax(cmd)):
        parts.append(cmd[start:match.start()])
        start = match.end()
    parts.append(cmd[start:])
    return [seg.strip(" \t") for seg in parts if seg.strip(" \t")]


def _strip_comment(seg: str) -> str:
    """去掉 shell 注释：`kubectl apply … # --context=prod` 里的 context 不会被执行。"""
    comment = _shell_syntax(seg).find("#")
    return (seg[:comment] if comment >= 0 else seg).strip(" \t")


def _kubectl_segments(cmd: str) -> list[str]:
    return [seg for seg in (_strip_comment(s) for s in _segments(cmd or ""))
            if seg and _KUBECTL_SEG_RE.search(seg)]


_KUBECTL_FLAGS_WITH_VALUE = frozenset({
    "-n", "--namespace", "--context", "--kubeconfig", "-o", "--output", "--cluster",
    "--user", "--server", "--token", "--as", "--as-group", "--request-timeout", "-s",
    "--certificate-authority", "--client-certificate", "--client-key", "--cache-dir",
    "-f", "--filename", "-k", "--kustomize", "-l", "--selector", "--field-selector",
    "--field-manager", "--dry-run", "--timeout", "--grace-period", "--replicas",
    "--revision", "--image", "--type", "-p", "--patch", "--patch-file",
})
_KUBECTL_READ_VERBS = frozenset({"get", "describe", "logs", "top", "api-resources",
                                 "explain", "version", "cluster-info", "diff"})
_KUBECTL_DRY_RUN_VERBS = frozenset({"apply", "create", "replace", "patch", "set",
                                   "scale", "annotate", "label"})
_KUBECTL_PREVIEW_BOOL_FLAGS = frozenset({"--allow-missing-template-keys", "--all",
                                        "--force", "--force-conflicts", "--local",
                                        "--overwrite", "--prune", "--record", "--recursive",
                                        "--save-config", "--server-side", "-R"})


def _kubectl_preview_dry_run(args: list[str]) -> bool:
    dry_run = None
    previous_unknown = False
    i = 0
    while i < len(args):
        word = args[i]
        if word == "--":
            break
        flag, sep, value = word.partition("=")
        if flag == "--dry-run":
            if previous_unknown or dry_run is not None:
                return False
            if not sep:
                i += 1
                value = args[i] if i < len(args) else ""
            dry_run = value
        elif word in _KUBECTL_FLAGS_WITH_VALUE:
            i += 1
        # An unfamiliar option may consume the following token as its value.
        previous_unknown = (word.startswith("-") and not sep and flag != "--dry-run"
                            and word not in _KUBECTL_FLAGS_WITH_VALUE
                            and word not in _KUBECTL_PREVIEW_BOOL_FLAGS
                            and not (not word.startswith("--") and len(word) > 2
                                     and word[:2] in _KUBECTL_FLAGS_WITH_VALUE))
        i += 1
    return dry_run in {"server", "client", "true"}


def _kubectl_read_only(seg: str) -> bool:
    """kubectl 段的动词是否只读（用于 --context 要求与审核展示）。"""
    try:
        words = shlex.split(seg)
    except ValueError:
        words = seg.split()
    for i, w in enumerate(words):
        if Path(w).name != "kubectl":
            continue
        j = i + 1
        while j < len(words):
            w = words[j]
            if w in _KUBECTL_FLAGS_WITH_VALUE:
                j += 2
                continue
            if w.startswith("-"):
                j += 1
                continue
            if w == "auth":
                return j + 1 < len(words) and words[j + 1] in ("can-i", "whoami")
            return w in _KUBECTL_READ_VERBS
    return False


def _kubectl_scope_values(seg: str) -> tuple[list[str], list[str]]:
    """只采集 kubectl 的实际 argv 参数，字符串内容不能冒充作用域选项。"""
    try:
        words = shlex.split(seg, comments=True)
    except ValueError:
        return [], []
    start = next((i + 1 for i, word in enumerate(words)
                  if Path(word).name == "kubectl"), None)
    if start is None:
        # sh -c 的内层脚本不属于已解析的 argv，不能据此声称绑定了实际 context。
        return [], []
    contexts, namespaces = [], []
    i = start
    while i < len(words):
        word = words[i]
        if word == "--":
            break
        if word in ("--context", "--namespace", "-n"):
            values = contexts if word == "--context" else namespaces
            values.append(words[i + 1] if i + 1 < len(words) else "")
            i += 2
            continue
        if word.startswith("--context="):
            contexts.append(word.partition("=")[2])
        elif word.startswith("--namespace="):
            namespaces.append(word.partition("=")[2])
        elif word.startswith("-n") and len(word) > 2:
            namespaces.append(word[2:].removeprefix("="))
        elif word in _KUBECTL_FLAGS_WITH_VALUE:
            i += 2
            continue
        i += 1
    return contexts, namespaces


def k8s_scope(cmd: str) -> dict:
    segments = _kubectl_segments(cmd)
    changes = [seg for seg in segments if not _kubectl_read_only(seg)]
    for seg in changes or segments:
        ctx, ns = _kubectl_scope_values(seg)
        return {"context": ctx[-1] if ctx else "",
                "namespace": ns[-1] if ns else ""}
    return {"context": "", "namespace": ""}


def is_kubectl_diff(cmd: str) -> bool:
    """识别预演白名单的 kubectl diff 段，供执行入口清理 KUBECTL_EXTERNAL_DIFF。"""
    for seg in _segments(cmd or ""):
        s = _strip_comment(seg)
        s = re.sub(r"^KUBECONFIG=[^\s]+[ \t]+", "", s)
        if re.match(r"kubectl[ \t]+diff(?=[ \t]|$)", s):
            return True
    return False


def local_env() -> dict:
    return {"scope": "local", "host": socket.gethostname() or "localhost",
            "cwd": os.path.realpath(os.getcwd()),
            "kubeconfig": os.environ.get("KUBECONFIG", "")}


def resolve_env(cmd: str, target: str | None = None) -> dict:
    if target:
        import remote  # 延迟导入：remote 依赖 core，模块级导入会成环
        env = remote.target_env(target)
    else:
        env = local_env()
    if _kubectl_segments(cmd or ""):
        env["k8s"] = k8s_scope(cmd)
    return env


def format_env(env: dict) -> str:
    """执行环境的人读描述。

    除了主机/目录/context，也要带上 kubeconfig、SSH 身份与选项：同名 context
    可以指向不同集群，SSH 身份/选项会改变实际执行主体——确认框里看不到这些，
    人就没法核对"批准的是哪个环境"。授权比对另用 env_identity()。
    """
    if env.get("scope") == "remote":
        user = f"{env['user']}@" if env.get("user") else ""
        line = f"目标 {env.get('target')}（{user}{env.get('host')}:{env.get('port')}）"
        if env.get("identity"):
            line += f"，身份文件 {env['identity']}"
        if env.get("options"):
            line += f"，ssh 选项 {' '.join(str(o) for o in env['options'])}"
    else:
        line = f"本机 {env.get('host')}，工作目录 {env.get('cwd')}"
    k8s = env.get("k8s") or {}
    if k8s.get("context"):
        line += f"，k8s context={k8s['context']}"
        if k8s.get("namespace"):
            line += f" namespace={k8s['namespace']}"
    if env.get("kubeconfig"):
        line += f"，kubeconfig={env['kubeconfig']}"
    return line


def env_identity(env: dict) -> str:
    """执行环境的稳定序列化（授权比对用）。

    比 format_env 严格：所有影响实际执行目标的字段都参与，展示文案的措辞变化
    不会影响历史答复的匹配。
    """
    return json.dumps(env, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def cmd_hash(cmd: str, target: str | None = None) -> str:
    """审批戳文件名键。远程目标参与哈希：在 A 机器批准的命令不能拿到 B 机器执行。"""
    key = f"{target}\n{normalize(cmd)}" if target else normalize(cmd)
    return hashlib.sha256(key.encode()).hexdigest()


def _validate_k8s_change_scope(cmd: str) -> None:
    kubectl = [seg for seg in _kubectl_segments(cmd) if not _kubectl_read_only(seg)]
    scopes = [_kubectl_scope_values(seg) for seg in kubectl]
    contexts = [context for context, _ in scopes]
    if any(not values or any(not value or any(ch in value for ch in "$`\\")
                             for value in values) for values in contexts):
        raise OpsxError("kubectl 变更须在命令中显式指定非空、无变量展开的 --context："
                        "审批绑定实际 context，不能用当前默认 context 执行")
    if len({value for values in contexts for value in values}) > 1:
        raise OpsxError("同一命令里的 kubectl 段使用了不同 --context：请拆开分别审批执行")
    if any(not value or any(ch in value for ch in "$`\\")
           for _, namespaces in scopes for value in namespaces):
        raise OpsxError("kubectl 变更的 namespace 须为非空、无变量展开的固定值")


# ---- 目标级写锁：同一目标同一时刻只允许一个变更在执行 ----
# 为什么需要：快照→执行→(下一步)验证这条链路不是原子的，两个会话交错执行时，
# 后一个的快照可能已经包含前一个的改动，"回滚到快照"就回到一个中间态。
# 锁按目标划分（本机算一个目标）：不同目标的变更互不阻塞，同一目标必须串行。
_TARGET_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
LOCAL_TARGET = "local"
LOCAL_LOCK_FILE = "@local"
DEFAULT_LOCK_WAIT = 0.0      # 默认不等待：并发写入立即失败，比两边互等更可诊断


def _lock_name(target: str | None, *, env: dict | None = None) -> str:
    """锁文件名。本机用 `@local` 而不是 `local`：`local` 是合法目标名，
    否则"本机"与"名为 local 的远程目标"会抢同一把锁，互相误判占用。"""
    if target is None:
        return LOCAL_LOCK_FILE
    if not isinstance(target, str) or not _TARGET_RE.fullmatch(target):
        raise OpsxError(f"非法的锁目标名: {target!r}（1-64 位字母数字._-）")
    config = env
    if config is None:
        import remote
        try:
            config = remote.get_target(target)
        except remote.RemoteError:
            return target  # 未注册名称仍可供本地锁诊断使用。
    endpoint = json.dumps([str(config.get("host") or target).lower().rstrip("."),
                           str(config.get("port") or 22)])
    return "ssh-" + hashlib.sha256(endpoint.encode()).hexdigest()


def _lock_path(target: str | None, *, env: dict | None = None) -> Path:
    return STATE_DIR / "locks" / f"{_lock_name(target, env=env)}.lock"


def _validate_lock_args(target: str | None, wait) -> None:
    """锁相关参数的校验，单独暴露给 exec_change 提前调用。

    否则 `--wait-lock -1` 这类参数错误会发生在记录已经建好、锁还没拿到的时候，
    被记成一条"结果未知"，并要求人去核实一条根本没下发的命令。
    """
    _lock_name(target)
    if type(wait) not in (int, float) or not math.isfinite(wait) or wait < 0:
        raise OpsxError("锁等待秒数须为非负数值")


def _read_lock_owner(fd: int) -> str:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 4096).decode("utf-8", "replace").strip()
        info = json.loads(raw) if raw else {}
    except (OSError, ValueError):
        return ""
    if not isinstance(info, dict):
        return ""
    bits = []
    if info.get("execution_id"):
        bits.append(f"execution {info['execution_id']}")
    if info.get("pid"):
        bits.append(f"pid {info['pid']}")
    if info.get("actor"):
        bits.append(f"来源 {info['actor']}")
    return "，".join(bits)


@contextmanager
def target_lock(target: str | None, wait: float = DEFAULT_LOCK_WAIT,
                actor: str = "", execution_id: str | None = None):
    """目标级排他锁。拿不到就抛 OpsxError（不做静默等待）。

    wait：最多等待秒数。默认 0 = 立即失败，错误里带持有者信息，让人能判断是
    "另一个会话正在改"还是"上次崩了留下的锁"（flock 随进程退出自动释放，
    所以后者不会发生，残留文件不代表被锁）。
    """
    _validate_lock_args(target, wait)
    path = _lock_path(target)
    _ensure_state_dir()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    paths = [path]
    if target is not None and path.name != f"{target}.lock":
        # 同时持有旧版按名称创建的锁，升级期间不能绕过仍在执行的旧进程。
        import remote
        aliases = {target}
        for alias in remote.load_targets():
            if _TARGET_RE.fullmatch(alias) and _lock_name(alias) == path.stem:
                aliases.add(alias)
        paths += [path.with_name(f"{alias}.lock") for alias in sorted(aliases)]
    name = target or LOCAL_TARGET
    deadline = time.monotonic() + wait
    handles = []
    try:
        for candidate in paths:
            fd = os.open(candidate, os.O_RDWR | os.O_CREAT, 0o600)
            held = [fd, False]
            handles.append(held)
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held[1] = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        break
                    time.sleep(0.1)
            if not held[1]:
                owner = _read_lock_owner(fd)
                detail = f"（当前持有者：{owner}）" if owner else ""
                raise TargetBusy(
                    f"目标 {name} 正在被另一次变更占用{detail}：拒绝并发写入。"
                    "等它结束后重试；flock 随进程退出自动释放，残留的锁文件本身不代表被占用。")
        payload = json.dumps({"pid": os.getpid(), "target": name, "actor": actor,
                              "execution_id": execution_id,
                              "at": time.strftime("%Y-%m-%d %H:%M:%S")}, ensure_ascii=False)
        for fd, _ in handles:
            try:
                os.ftruncate(fd, 0)
                os.lseek(fd, 0, os.SEEK_SET)
                data = payload.encode("utf-8")
                if os.write(fd, data) != len(data):
                    raise OSError("目标锁持有者信息写入不完整")
            except OSError as e:
                raise OpsxError(f"无法记录目标锁持有者，已中止变更: {e}") from e
        _safe_audit("target-lock", target=name, actor=actor, execution_id=execution_id)
        yield
    finally:
        for fd, acquired in reversed(handles):
            try:
                if acquired:
                    try:
                        os.ftruncate(fd, 0)
                    except OSError:
                        pass
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        if any(acquired for _, acquired in handles):
            _safe_audit("target-unlock", target=name, actor=actor, execution_id=execution_id)


MAX_IMPACT_CHARS = 2000       # 影响面说明上限：确认框要整段给人看完
MAX_SNAPSHOT_DECL = 64        # 单次审批最多声明的快照文件/命令条数


def _norm_snap_cmds(cmds) -> list[list[str]]:
    """快照命令归一化为 [command, name] 排序列表：戳里存 dict、工具侧传 tuple，比对比齐。"""
    out = []
    for c in cmds or []:
        if isinstance(c, dict):
            out.append([str(c.get("command") or ""), str(c.get("name") or "")])
        elif isinstance(c, (list, tuple)) and len(c) == 2:
            out.append([str(c[0] or ""), str(c[1] or "")])
    return sorted(out)


def _validate_declarations(impact, snapshot_files, snapshot_cmds):
    """变更单字段（影响面 + 快照声明）的形状校验，返回值即归一化结果。

    None 表示"未提供"（旧入口/CLI 直批）：戳里没有对应键，执行时不做强一致校验。
    """
    if impact is not None:
        if not isinstance(impact, str) or not impact.strip():
            raise OpsxError("影响面 impact 须为非空字符串：写清将改什么状态、影响哪些服务")
        impact = redact(impact.strip())[:MAX_IMPACT_CHARS]
    if snapshot_files is not None:
        if not isinstance(snapshot_files, list) or len(snapshot_files) > MAX_SNAPSHOT_DECL:
            raise OpsxError(f"snapshot_files 须为不超过 {MAX_SNAPSHOT_DECL} 项的路径列表")
        if any(not isinstance(f, str) or not f.strip() for f in snapshot_files):
            raise OpsxError("snapshot_files 各项须为非空路径字符串")
        snapshot_files = sorted(str(f).strip() for f in snapshot_files)
    if snapshot_cmds is not None:
        if not isinstance(snapshot_cmds, list) or len(snapshot_cmds) > MAX_SNAPSHOT_DECL:
            raise OpsxError(f"snapshot_cmds 须为不超过 {MAX_SNAPSHOT_DECL} 项的命令列表")
        for c in snapshot_cmds:
            command = c.get("command") if isinstance(c, dict) else (c[0] if isinstance(c, (list, tuple)) and c else None)
            if not isinstance(command, str) or not command.strip():
                raise OpsxError("snapshot_cmds 各项须含非空 command")
        snapshot_cmds = [{"command": c[0], "name": c[1]}
                         for c in _norm_snap_cmds(snapshot_cmds)]
    return impact, snapshot_files, snapshot_cmds


def approve(cmd: str, ttl_seconds: int = 900, force: bool = False,
            target: str | None = None, env: dict | None = None,
            uses: int = 1, impact: str | None = None,
            snapshot_files: list[str] | None = None,
            snapshot_cmds: list | None = None) -> Path:
    if type(ttl_seconds) is not int or ttl_seconds <= 0:
        raise OpsxError("审批 TTL 须为正整数秒")
    if type(force) is not bool:
        raise OpsxError("force 须为布尔值")
    if type(uses) is not int or not 1 <= uses <= MAX_APPROVAL_USES:
        raise OpsxError(f"审批可用次数须为 1-{MAX_APPROVAL_USES} 的整数（默认 1：一次一变）")
    impact, snapshot_files, snapshot_cmds = _validate_declarations(
        impact, snapshot_files, snapshot_cmds)
    level, _ = classify(cmd, target)
    if level == "R0":
        raise OpsxError("只读命令无需审批戳")
    if level == "R3" and not force:
        raise OpsxError("R3 命令需 --force 显式确认（不可逆操作）")
    if level == "R3" and uses != 1:
        # 不可逆操作不接受"一次批准、多次执行"：重复生效的代价无法回滚
        raise OpsxError("R3 不可逆操作的审批只能使用 1 次（uses 必须为 1）")
    env = env or resolve_env(cmd, target)
    _validate_k8s_change_scope(cmd)
    stamp = {
        "cmd_hash": cmd_hash(cmd, target),
        "cmd": cmd,
        "target": target,
        "env": env,
        "created": time.time(),
        "ttl": ttl_seconds,
        "force": force,
        "level": level,
        "method": "manual",
        # 次数受控：默认一次一变。uses>1 是给"必须重试同一命令"的场景（如幂等部署脚本），
        # 每次都必须在执行时消耗，不能在预检时消耗。
        "uses": uses,
        "used": 0,
    }
    # 变更单（影响面 + 快照声明）随戳保存：只在使用新入口声明时才写入键，
    # 执行侧据此强校验"执行的快照参数 = 批准的快照计划"。
    if impact is not None:
        stamp["impact"] = impact
    if snapshot_files is not None:
        stamp["snapshot_files"] = snapshot_files
    if snapshot_cmds is not None:
        stamp["snapshot_cmds"] = snapshot_cmds
    p = STATE_DIR / "approvals" / (stamp["cmd_hash"] + ".json")
    _ensure_state_dir()
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # 与 consume_stamp 共用 approvals 的 flock 并原子替换：否则并发的"消耗"会用旧内容
    # 覆盖刚写入的新授权（新 uses 丢失、used 回退），或让 reader 读到半截 JSON。
    with open(p.parent / ".mutex", "a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(stamp, out, ensure_ascii=False, indent=2)
            os.replace(tmp, p)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    prune_approvals()  # 顺带清理过期戳
    _safe_audit("approve", cmd=cmd, level=level, ttl=ttl_seconds, force=force, target=target,
          env=env, uses=uses, impact=impact,
          declared_snapshots={"files": len(snapshot_files or []),
                              "cmds": len(snapshot_cmds or [])})
    return p


def _stamp_uses(stamp: dict) -> tuple[int, int]:
    """(允许次数, 已用次数)。旧戳没有这两个字段：按"还剩一次未用"处理。"""
    uses = stamp.get("uses", 1)
    used = stamp.get("used", 0)
    if type(uses) is not int or not 1 <= uses <= MAX_APPROVAL_USES:
        return 0, 0
    if type(used) is not int or used < 0:
        return 0, 0
    return uses, used


def _stamp_valid(stamp, cmd: str, target: str | None, env: dict | None) -> bool:
    """审批戳是否仍然可用（只读判断，不消耗次数）。

    check_stamp 与 consume_stamp 共用同一份判定：分成两套逻辑时，
    迟早会出现"预检通过、执行时却按另一套规则拒绝/放行"的不一致。
    """
    if not isinstance(stamp, dict) or not isinstance(stamp.get("cmd"), str):
        return False
    uses, used = _stamp_uses(stamp)
    return (_stamp_live(stamp) and used < uses and
            stamp.get("cmd_hash") == cmd_hash(cmd, target) and
            normalize(stamp.get("cmd") or "") == normalize(cmd) and
            stamp.get("target") == target and stamp.get("env") == env and
            stamp.get("level") == classify(cmd, target)[0] and
            (stamp.get("level") != "R3" or (stamp.get("force") is True and uses == 1)))


def check_stamp(cmd: str, target: str | None = None, env: dict | None = None) -> bool:
    p = STATE_DIR / "approvals" / (cmd_hash(cmd, target) + ".json")
    if not p.exists():
        return False
    try:
        s = json.loads(p.read_text(encoding="utf-8"))
        _validate_k8s_change_scope(cmd)
        if env is None:
            env = resolve_env(cmd, target)
        return _stamp_valid(s, cmd, target, env)
    except Exception:  # noqa: BLE001 —— 环境解析或戳内容任何异常都按无效处理（安全方向）
        return False


def consume_stamp(cmd: str, target: str | None = None,
                  env: dict | None = None, *, snapshot_files=None,
                  snapshot_cmds=None) -> int | None:
    """原子地消耗一次审批，返回剩余次数；戳无效/已用完返回 None。

    必须由真正执行变更的路径调用（exec_change / remote.exec_change），且要在
    "确定要执行"之后：放在 check/hook 预检里会把戳提前用掉，用户什么都没改成，
    授权却没了。整个过程在 approvals 的 flock 内完成，两个进程同时消耗不会双花。
    """
    p = STATE_DIR / "approvals" / (cmd_hash(cmd, target) + ".json")
    _ensure_state_dir()
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    remaining = None
    with open(p.parent / ".mutex", "a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            if not p.exists():
                return None
            try:
                stamp = json.loads(p.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return None
            try:
                _validate_k8s_change_scope(cmd)
                current_env = resolve_env(cmd, target)
            except Exception:  # noqa: BLE001 —— 含 RemoteError：解析不出环境就不放行
                return None
            if env is not None and env != current_env:
                return None
            env = current_env
            if (not _stamp_valid(stamp, cmd, target, env)
                    or _snapshot_declaration_error(stamp, snapshot_files, snapshot_cmds)):
                return None
            uses, used = _stamp_uses(stamp)
            stamp["used"] = used + 1
            tmp = p.with_name(f".{p.name}.{os.getpid()}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                json.dump(stamp, out, ensure_ascii=False, indent=2)
            os.replace(tmp, p)
            remaining = uses - stamp["used"]
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    _safe_audit("approve-consume", cmd=cmd, target=target, remaining=remaining)
    return remaining


def stamp_exhausted(cmd: str, target: str | None = None) -> bool:
    """戳还在有效期内，但可用次数已用完：给"请重新批准"而不是"没有审批"。"""
    p = STATE_DIR / "approvals" / (cmd_hash(cmd, target) + ".json")
    if not p.exists():
        return False
    try:
        stamp = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(stamp, dict) or not _stamp_live(stamp):
            return False
        uses, used = _stamp_uses(stamp)
        return used >= uses
    except (OSError, ValueError):
        return False


def _stamp_live(stamp) -> bool:
    if not isinstance(stamp, dict):
        return False
    created, ttl = stamp.get("created"), stamp.get("ttl")
    return (type(created) in (int, float) and type(ttl) in (int, float) and
            math.isfinite(created) and math.isfinite(ttl) and ttl > 0 and
            created <= time.time() < created + ttl)


def prune_approvals() -> None:
    """清理已过期的审批戳。"""
    adir = STATE_DIR / "approvals"
    if not adir.exists():
        return
    with open(adir / ".mutex", "a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        for p in adir.glob("*.json"):
            try:
                s = json.loads(p.read_text(encoding="utf-8"))
                if not _stamp_live(s):
                    p.unlink()
            except (json.JSONDecodeError, KeyError, TypeError, OSError, UnicodeError, OverflowError):
                p.unlink(missing_ok=True)  # 损坏文件一并清掉


def revoke(cmd: str, target: str | None = None) -> bool:
    """撤销审批戳（用户取消变更/提前失效）。返回是否确有戳被删除。"""
    p = STATE_DIR / "approvals" / (cmd_hash(cmd, target) + ".json")
    _ensure_state_dir()
    p.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    # 与 approve/consume 共用同一把锁：否则"消耗"在锁内已读到戳，撤销删掉后它又把
    # 文件写回去（used+1），撤销被静默推翻。
    with open(p.parent / ".mutex", "a+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            existed = p.exists()
            p.unlink(missing_ok=True)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)
    _safe_audit("revoke", cmd=cmd, target=target, existed=existed)
    return existed


def get_stamp(cmd: str, target: str | None = None) -> dict | None:
    """读取审批戳原文（不判有效期、不消耗次数）。执行前核对声明用。"""
    p = STATE_DIR / "approvals" / (cmd_hash(cmd, target) + ".json")
    if not p.exists():
        return None
    try:
        stamp = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return stamp if isinstance(stamp, dict) else None


def check_snapshot_declaration(cmd: str, target: str | None,
                               snapshot_files, snapshot_cmds) -> str | None:
    """审批戳声明过快照计划时，执行参数必须与之完全一致。

    人批准的是整条变更单（含"改前备份什么"），不是一条孤立的命令字符串：
    执行侧少带/多带快照都意味着实际执行内容与批准内容不符。旧戳与 CLI 直批
    （戳里没有声明键）不做强校验。返回错误消息或 None。
    """
    return _snapshot_declaration_error(get_stamp(cmd, target), snapshot_files, snapshot_cmds)


def _snapshot_declaration_error(stamp, snapshot_files, snapshot_cmds) -> str | None:
    if not stamp or not ("snapshot_files" in stamp or "snapshot_cmds" in stamp):
        return None
    want_files = sorted(str(f) for f in stamp.get("snapshot_files") or [])
    want_cmds = _norm_snap_cmds(stamp.get("snapshot_cmds"))
    got_files = sorted(str(f) for f in (snapshot_files or []))
    got_cmds = _norm_snap_cmds(snapshot_cmds)
    if want_files != got_files or want_cmds != got_cmds:
        return (
            "[opsx] 拒绝执行：快照参数与审批戳声明不一致"
            f"（批准的文件 {len(want_files)} 个/命令 {len(want_cmds)} 条；"
            f"本次传入文件 {len(got_files)} 个/命令 {len(got_cmds)} 条）。\n"
            "人批准的快照计划是变更单的一部分：按批准内容执行，"
            "或先 ops_revoke 再重新提交变更单。"
        )
    return None


def collect_state() -> dict:
    """快照与审批戳的统一读取，opsx list / MCP / agent 工具共用。"""
    sdir = STATE_DIR / "snapshots"
    snapshots = sorted(p.name for p in sdir.iterdir() if p.is_dir()) if sdir.exists() else []
    approvals = []
    adir = STATE_DIR / "approvals"
    if adir.exists():
        for p in sorted(adir.glob("*.json")):
            try:
                st = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(st, dict):
                    continue
                uses, used = _stamp_uses(st)
                if (not _stamp_live(st) or not isinstance(st.get("cmd"), str)
                        or not isinstance(st.get("env"), dict) or used >= uses):
                    continue  # 已用尽的戳不是"可用授权"，列出来会让人误判还有额度
                if st.get("level") not in _RANK or st.get("target") is not None and not isinstance(st["target"], str):
                    continue
                approvals.append({"cmd": st["cmd"], "level": st["level"], "ttl": st["ttl"],
                                  "target": st.get("target")})
            except (json.JSONDecodeError, KeyError, TypeError, OSError, UnicodeError, OverflowError):
                continue
    return {"snapshots": snapshots, "approvals": approvals}


def format_state(state: dict) -> list[str]:
    """快照/审批戳摘要（opsx list 与 agent ops_list 共用，避免两处格式漂移）。"""
    lines = []
    if state["snapshots"]:
        lines += ["== snapshots =="] + state["snapshots"]
    if state["approvals"]:
        lines.append("== approvals ==")
        lines += [f"{redact(a['cmd'])[:80]}  (level={a['level']}, ttl={a['ttl']}s, "
                  f"{'target=' + a['target'] if a.get('target') else '本机'})"
                  for a in state["approvals"]]
    return lines


def stamp_env_mismatch(cmd: str, target: str | None = None,
                       env: dict | None = None) -> bool:
    """戳存在但执行环境不同：给用户明确的“重新批准”提示，而不是当成没有戳。"""
    p = STATE_DIR / "approvals" / (cmd_hash(cmd, target) + ".json")
    if not p.exists():
        return False
    try:
        s = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(s, dict) or not isinstance(s.get("env"), dict):
            return False
        return s["env"] != (env if env is not None else resolve_env(cmd, target))
    except Exception:  # noqa: BLE001 —— 解析失败按无提示处理
        return False


def check(cmd: str, target: str | None = None, env: dict | None = None, *,
          read_only: bool = False) -> tuple[int, str]:
    level, matched = classify(cmd, target)
    hit = sensitive_command(cmd, strict=bool(target))
    if hit:
        audit("check", cmd=cmd, level=level, result="deny-sensitive", target=target, path=hit)
        return 2, redact(f"[opsx] 拒绝执行：命令涉及敏感凭据/Secret（{hit}），"
                         "密钥/私钥/Secret 值不读取、不写入。确认文件存在与权限请用 ls -l；"
                         "确需读取请由人直接操作。")
    if level == "R0":
        audit("check", cmd=cmd, level=level, result="allow", target=target)
        return 0, "只读命令，放行"
    if read_only:
        audit("check", cmd=cmd, level=level, result="deny-nonread", target=target)
        return 2, (f"此入口仅允许 R0 只读命令（判定为 {level}）。"
                   "请先提交变更单，经确认后使用 ops_exec 或 opsx exec。")
    if check_stamp(cmd, target, env):
        audit("check", cmd=cmd, level=level, result="allow-stamp", target=target)
        return 0, "有效审批戳，放行"
    if stamp_exhausted(cmd, target):
        audit("check", cmd=cmd, level=level, result="deny-exhausted", target=target)
        return 2, ("[opsx] 审批戳已用尽（该授权只允许有限次执行）：请重新批准本次变更。"
                   "一次批准对应一次执行，避免旧授权被反复复用。")
    if stamp_env_mismatch(cmd, target, env):
        audit("check", cmd=cmd, level=level, result="deny-env", target=target)
        return 2, ("[opsx] 审批戳的执行环境已变化（主机/工作目录/KUBECONFIG/k8s context 不同），"
                   "请重新批准后再执行。")
    audit("check", cmd=cmd, level=level, result="deny", target=target)
    hit = f"（命中分段：{matched}）" if matched else ""
    return 2, redact(
        f"[opsx] 拒绝执行：该命令判定为 {level}{hit}。"
        "请先向用户提交变更单（风险说明+回滚计划），经确认后使用 opsx exec 执行。"
    )


def check_snapshot_cmd(cmd: str, target: str | None = None) -> tuple[int, str]:
    return check(cmd, target, read_only=True)


def _new_snapshot_id() -> str:
    return datetime.now().strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:6]


def begin_snapshot() -> tuple[str, Path]:
    _ensure_state_dir()
    sid = _new_snapshot_id()
    d = STATE_DIR / "snapshots" / sid
    d.mkdir(parents=True, exist_ok=True, mode=0o700)  # 快照可能含密钥/配置，仅本人可读
    return sid, d


def sensitive_snapshot_path(path_str: str) -> str | None:
    """快照源的敏感路径判定：与命令读取同一套规则（含等价写法与 realpath）。

    没有这一层，`cat ~/.ssh/id_rsa` 被拒而 `snapshot_file` 原样拷贝——凭据经快照
    落盘（还会被 state_backup 打进 state.tar）、回滚预览的 diff 只做模式脱敏，
    shadow 哈希这类形态会原样进入确认框与模型上下文。快照通道必须同样收紧。
    """
    if not isinstance(path_str, str) or not path_str.strip():
        return None
    for probe in _path_probes(path_str):
        if sensitive_path(probe):
            return probe
        expanded = os.path.expanduser(probe)
        real = os.path.realpath(expanded)
        if real != probe and sensitive_path(real):
            return probe  # 符号链接/相对路径最终指向凭据文件
        if sensitive_dir(probe) or sensitive_dir(real):
            return probe  # 敏感目录内的文件（.ssh/config、快照原件等）同样不拷贝
    return None


def _snapshot_file_into(d: Path, path_str: str, items: list) -> None:
    hit = sensitive_snapshot_path(path_str)
    if hit:
        raise OpsxError(
            f"快照源是敏感路径，拒绝复制: {hit}。密钥/私钥/Secret 文件不进快照；"
            "确需变更凭据文件请人工备份（cp）后再走变更流程。")
    src = Path(path_str)
    if not src.is_file():
        raise OpsxError(f"快照源不是文件: {path_str}")
    if src.stat().st_size > SNAPSHOT_FILE_LIMIT:
        raise OpsxError(f"快照源超过 {SNAPSHOT_FILE_LIMIT} 字节上限，拒绝复制: {path_str}。"
                        "快照整份读入内存，过大的文件请人工备份后再走变更流程")
    dest = d / "files" / str(src.resolve()).lstrip("/")
    dest.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dest)
    if dest.stat().st_size > SNAPSHOT_FILE_LIMIT:
        # 复制期间文件增长：不留超限副本（调用方会清理整个快照目录）
        raise OpsxError(f"快照源在复制期间超过 {SNAPSHOT_FILE_LIMIT} 字节上限: {path_str}")
    items.append({
        "type": "file",
        "src": str(src.resolve()),
        "dest": str(dest.relative_to(d)),
        "mode": stat.S_IMODE(src.stat().st_mode),
    })


def _kill_process_group(process: subprocess.Popen) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except PermissionError as denied:
        # macOS can return EPERM while the last member is exiting. Verify the
        # whole group is gone before preserving the original capture error.
        try:
            process.wait(timeout=0.1)
        except subprocess.TimeoutExpired:
            raise denied
        try:
            os.killpg(process.pid, 0)
        except ProcessLookupError:
            return
        raise denied


def run_shell(cmd: str, timeout: float, env: dict | None = None, *,
              max_output_bytes: int | None = None) -> subprocess.CompletedProcess:
    """超时终止整个进程组，避免 shell 退出后子进程继续变更。

    env 缺省继承当前进程环境。agent 自身的凭据（SECRET_ENV_KEYS）在任何路径都不
    进子进程：只读路径靠 capture_read_output 剔除，但审批后的变更命令走的是另一条
    分支，曾把 OPSAGENT_API_KEY / SMTP 密码原样交给被批准的脚本。剔除放在这里统一做。
    kubectl diff 只使用内置差异命令。"""
    child_env = dict(os.environ if env is None else env)
    for key in SECRET_ENV_KEYS:
        child_env.pop(key, None)
    if is_kubectl_diff(cmd):
        child_env.pop("KUBECTL_EXTERNAL_DIFF", None)
    if max_output_bytes is not None:
        result = capture_read_output(["/bin/sh", "-c", cmd], timeout, max_output_bytes,
                                     env=child_env, merge_stderr=False)
        return subprocess.CompletedProcess(cmd, result.returncode,
                                           result.stdout.decode("utf-8", "replace"),
                                           result.stderr.decode("utf-8", "replace"))
    with subprocess.Popen(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, encoding="utf-8", errors="replace", env=child_env,
                          start_new_session=True) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            _kill_process_group(process)
            process.communicate()
            raise
        return subprocess.CompletedProcess(cmd, process.returncode, stdout, stderr)


def capture_read_output(argv: list[str], timeout: float, max_bytes: int, *,
                        env: dict | None = None, merge_stderr: bool = True) -> subprocess.CompletedProcess:
    """Collect stdout and stderr under a shared byte limit."""
    deadline = time.monotonic() + timeout
    stdout, stderr = bytearray(), bytearray()
    size = 0
    env = {key: value for key, value in (os.environ if env is None else env).items()
           if key not in SECRET_ENV_KEYS}
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT if merge_stderr else subprocess.PIPE,
                          env=env, start_new_session=True) as process:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ, stdout)
                if process.stderr is not None:
                    selector.register(process.stderr, selectors.EVENT_READ, stderr)
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not (ready := selector.select(remaining)):
                        raise subprocess.TimeoutExpired(argv, timeout)
                    for key, _ in ready:
                        chunk = os.read(key.fd, min(65536, max_bytes + 1 - size))
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        size += len(chunk)
                        if size > max_bytes:
                            raise OutputLimitExceeded(f"采集输出超过 {max_bytes} 字节上限；请缩小范围")
                        key.data.extend(chunk)
            code = process.wait(timeout=max(0, deadline - time.monotonic()))
        except BaseException:
            _kill_process_group(process)
            raise
    return subprocess.CompletedProcess(argv, code, bytes(stdout), bytes(stderr))


def _snapshot_output_name(name: str, items: list) -> str:
    base = f"cmd-{(name or 'output').replace('/', '_')}"
    fname, number = base + ".txt", 2
    while any(item.get("output") == fname for item in items):
        fname = f"{base}-{number}.txt"
        number += 1
    return fname


def _snapshot_cmd_into(d: Path, cmd: str, name: str, items: list) -> None:
    code, msg = check_snapshot_cmd(cmd)
    if code != 0:
        raise OpsxError(msg)
    r = run_shell(cmd, timeout=60, max_output_bytes=READ_OUTPUT_LIMIT)
    if r.returncode != 0:
        raise OpsxError(f"状态抓取命令失败({r.returncode}): {cmd}\n{r.stderr[:500]}")
    fname = _snapshot_output_name(name, items)
    (d / fname).write_text(r.stdout, encoding="utf-8")
    items.append({"type": "cmd", "cmd": cmd, "name": name, "output": fname})


def _write_meta(d: Path, sid: str, items: list, **extra) -> None:
    meta = {"id": sid, "created": datetime.now(timezone.utc).isoformat(), "items": items,
            **extra}
    (d / "meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")


def snapshot_file(path_str: str) -> str:
    sid, d = begin_snapshot()
    items: list = []
    try:
        _snapshot_file_into(d, path_str, items)
        _write_meta(d, sid, items)
    except (OpsxError, OSError) as e:
        shutil.rmtree(d, ignore_errors=True)
        raise OpsxError(f"文件快照失败: {e}") from e
    audit("snapshot", id=sid, kind="file", src=path_str)
    prune_snapshots()
    return sid


def snapshot_cmd(cmd: str, name: str = "") -> str:
    code, msg = check_snapshot_cmd(cmd)
    if code != 0:
        raise OpsxError(msg)
    sid, d = begin_snapshot()
    items: list = []
    try:
        _snapshot_cmd_into(d, cmd, name, items)
        _write_meta(d, sid, items)
    except (OpsxError, OSError, subprocess.SubprocessError) as e:
        shutil.rmtree(d, ignore_errors=True)
        raise OpsxError(f"命令快照失败: {e}") from e
    audit("snapshot", id=sid, kind="cmd", cmd=cmd)
    prune_snapshots()
    return sid


_SNAPSHOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def snapshot_dir(snapshot_id: str) -> Path:
    """快照目录。id 来自模型/用户：允许路径分隔符就能让 rollback 读写任意目录。"""
    if not isinstance(snapshot_id, str) or not _SNAPSHOT_ID_RE.fullmatch(snapshot_id):
        raise OpsxError(f"非法快照 id: {snapshot_id!r}")
    d = STATE_DIR / "snapshots" / snapshot_id
    if d.is_symlink():
        raise OpsxError(f"快照目录不能为符号链接: {snapshot_id}")
    return d


def load_snapshot(snapshot_id: str) -> tuple[Path, dict]:
    d = snapshot_dir(snapshot_id)
    if not d.is_dir():
        raise OpsxError(f"快照不存在: {snapshot_id}")
    try:
        meta = json.loads((d / "meta.json").read_text(encoding="utf-8"))
        if not isinstance(meta, dict) or meta.get("id") != snapshot_id or not isinstance(meta.get("items"), list):
            raise ValueError("元数据形状非法")
        if meta.get("target") is not None and not isinstance(meta["target"], str):
            raise ValueError("快照目标非法")
        if meta.get("env") is not None and not isinstance(meta["env"], dict):
            raise ValueError("快照环境非法")
        for item in meta["items"]:
            if not isinstance(item, dict) or item.get("type") not in ("file", "cmd"):
                raise ValueError("快照条目非法")
            key = "dest" if item["type"] == "file" else "output"
            archived = Path(item[key])
            if archived.is_absolute() or not (d / archived).is_file():
                raise ValueError("快照文件不存在或路径非法")
            (d / archived).resolve().relative_to(d.resolve())
            if item["type"] == "file":
                if (not isinstance(item["src"], str) or not item["src"].startswith("/")
                        or "\x00" in item["src"] or ".." in Path(item["src"]).parts):
                    raise ValueError("源文件路径须为绝对路径")
                if item.get("mode") is not None and (type(item["mode"]) is not int
                                                     or not 0 <= item["mode"] <= 0o7777):
                    raise ValueError("文件权限非法")
                if item.get("owner") is not None and not isinstance(item["owner"], str):
                    raise ValueError("属主记录非法")
                if "resolved_path" in item and (not isinstance(item["resolved_path"], str)
                        or not item["resolved_path"].startswith("/") or "\x00" in item["resolved_path"]):
                    raise ValueError("真实文件路径须为绝对路径")
            elif not isinstance(item.get("cmd"), str):
                raise ValueError("快照命令非法")
        return d, meta
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise OpsxError(f"快照元数据损坏: {snapshot_id}: {e}") from e


DIFF_LIMIT = 4000  # 回滚预览里的差异展示上限（按字符）
DIFF_MAX_LINES = 2000   # 参与比对与脱敏的行数上限：difflib 近似 O(n·m)，大文件先截行再比


def _head_lines(data: bytes) -> tuple[list[str], bool]:
    """前 DIFF_MAX_LINES 行与"是否被截断"。非 UTF-8 抛 UnicodeDecodeError 交给调用方。"""
    text = data.decode("utf-8")
    lines, start = [], 0
    while len(lines) < DIFF_MAX_LINES:
        end = text.find("\n", start)
        if end < 0:
            if start < len(text):
                lines.append(text[start:])
            return lines, False
        lines.append(text[start:end])
        start = end + 1
    return lines, start < len(text)


def _diff_text(current: bytes, archived: bytes, src: str, snapshot_id: str) -> str:
    try:
        cur, cur_clipped = _head_lines(current)
        old, old_clipped = _head_lines(archived)
    except UnicodeDecodeError:
        return "（二进制文件，差异从略）"
    # 整段脱敏后再切行：私钥块跨行，逐行脱敏会让 PEM 正文漏出来。
    cur = redact("\n".join(cur)).splitlines()
    old = redact("\n".join(old)).splitlines()
    if "\x00" in "\n".join(cur) or "\x00" in "\n".join(old):
        return "（二进制文件，差异从略）"
    diff = "\n".join(difflib.unified_diff(
        cur, old, fromfile=f"当前 {src}", tofile=f"快照 {snapshot_id}", lineterm="", n=2))
    clipped = cur_clipped or old_clipped
    same = current == archived
    if diff:
        pass
    elif same:
        diff = "（内容与快照一致）"
    elif clipped:
        diff = (f"（前 {DIFF_MAX_LINES} 行的脱敏文本预览无差异；"
                "变化可能在被脱敏的内容或之后的行）")
    else:
        diff = "（内容有变化，脱敏后的文本预览无差异）"
    # 截行提示放在最前面而不是末尾：末尾会被 DIFF_LIMIT 截断砍掉，而这条提示正是
    # 解释"预览为什么只覆盖文件开头"的那一句。完全一致时不必提示。
    if clipped and not same:
        diff = f"...[文件超过前 {DIFF_MAX_LINES} 行，差异只比对前 {DIFF_MAX_LINES} 行]\n{diff}"
    return diff if len(diff) <= DIFF_LIMIT else diff[:DIFF_LIMIT] + "\n...[差异已截断]"


def _local_restore_path(src: str) -> Path:
    # Local snapshots store an absolute, resolved source path. A parent replaced
    # by a symlink must not redirect preview, backup or restore into another tree.
    # The final component may be a symlink: atomic replace replaces that link,
    # preserving the established local rollback behavior without writing through it.
    path = Path(os.path.abspath(src))
    try:
        parent = path.parent.resolve()
    except (OSError, RuntimeError) as e:
        raise OpsxError(f"无法确认本机文件父目录真实路径: {src}") from e
    if parent != path.parent:
        raise OpsxError(f"本机文件父目录真实路径已改变: {src}，拒绝回滚")
    hit = sensitive_snapshot_path(src)
    if hit:
        raise OpsxError(f"本机回滚路径涉及敏感路径: {hit}")
    return path


def _local_read_state(src: str) -> tuple[bool, bytes]:
    try:
        p = _local_restore_path(src)
        try:
            info = p.stat()
        except FileNotFoundError:
            return False, b""
        if not stat.S_ISREG(info.st_mode):
            raise OpsxError(f"本机回滚路径不是普通文件: {src}")
        if info.st_size > SNAPSHOT_FILE_LIMIT:
            raise OpsxError(f"本机文件超过 {SNAPSHOT_FILE_LIMIT} 字节上限，无法读取做回滚前副本: {src}")
        return True, p.read_bytes()
    except OSError as e:
        raise OpsxError(f"回滚前读取当前文件失败 {src}: {e}") from e


def rollback_plan(snapshot_id: str, read_state=None) -> dict:
    """回滚预览：实际目标、将覆盖的文件、当前内容与快照内容的差异。

    read_state(src) -> (exists, bytes)：远程快照由 remote.rollback_plan 注入 SSH 读取。
    """
    d, meta = load_snapshot(snapshot_id)
    read = read_state or _local_read_state
    plan = {"snapshot_id": snapshot_id, "target": meta.get("target"),
            "host": (meta.get("env") or {}).get("host"), "files": [], "commands": []}
    for item in meta["items"]:
        if item["type"] == "file":
            try:
                archived = (d / item["dest"]).read_bytes()
            except OSError as e:
                raise OpsxError(f"回滚预览读取快照失败 {item['src']}: {e}") from e
            try:
                exists, current = read(item["src"])
            except (OpsxError, OSError) as e:
                raise OpsxError(f"回滚预览读取当前文件失败 {item['src']}: {e}") from e
            plan["files"].append({
                "src": item["src"], "exists": exists, "mode": item.get("mode"),
                "diff": _diff_text(current, archived, item["src"], snapshot_id),
            })
        else:
            out = (d / item["output"]).read_text(encoding="utf-8", errors="replace")
            plan["commands"].append({"name": item.get("name") or item["cmd"],
                                     "output": redact(out)[:DIFF_LIMIT]})
    return plan


def format_rollback_plan(plan: dict) -> str:
    where = f"目标 {plan['target']}" if plan.get("target") else "本机"
    if plan.get("target") and plan.get("host"):
        where += f"（{plan['host']}）"
    lines = [f"回滚计划：快照 {plan['snapshot_id']}（{where}）"]
    if plan["files"]:
        lines.append(f"将恢复 {len(plan['files'])} 个文件（执行前自动保存回滚前副本）：")
        for i, f in enumerate(plan["files"], 1):
            if not f["exists"]:
                state = "当前不存在，回滚将新建"
            elif f["mode"]:
                state = f"当前存在，权限 {f['mode']:04o}"
            else:
                state = "当前存在"
            lines.append(f"{i}. {f['src']}（{state}）")
            lines.extend("   " + line for line in f["diff"].splitlines())
    if plan["commands"]:
        lines.append("捕获状态（只读展示）：")
        lines += [f"[{c['name']}]\n{c['output']}" for c in plan["commands"]]
    return "\n".join(lines)


def _rollback_backup(original_sid: str, target: str | None, file_items: list,
                     read_state, mode_of=None, meta_extra: dict | None = None,
                     resolved_of=None) -> str | None:
    """回滚前副本：把即将被覆盖的当前内容另存为快照，后续修改不会静默丢失。

    没有任何文件被覆盖（当前都不存在）时返回 None，不创建空快照。
    """
    sid, d = begin_snapshot()
    items: list = []
    try:
        for item in file_items:
            exists, data = read_state(item["src"])
            if not exists:
                continue  # 当前不存在：回滚是新建，没有可覆盖的内容
            dest = d / "files" / str(item["src"]).lstrip("/")
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            arch = {"type": "file", "src": item["src"],
                    "dest": str(dest.relative_to(d))}
            if mode_of is not None:
                arch["mode"] = mode_of(item["src"])
            if resolved_of is not None:
                arch["resolved_path"] = resolved_of(item["src"])
            items.append(arch)
        if not items:
            shutil.rmtree(d, ignore_errors=True)
            return None
        _write_meta(d, sid, items, rollback_of=original_sid, target=target,
                    **(meta_extra or {}))
    except OSError as e:
        shutil.rmtree(d, ignore_errors=True)
        raise OpsxError(f"回滚前副本保存失败: {e}") from e
    except BaseException:  # 含 Ctrl-C：清掉半成品目录后原样抛出
        shutil.rmtree(d, ignore_errors=True)
        raise
    _safe_audit("rollback-backup", id=sid, rollback_of=original_sid, target=target,
          files=len(items))
    return sid


def rollback(snapshot_id: str, confirm: bool = False) -> str:
    """恢复本机快照。confirm=False 时只做只读的事（拒绝文件写入，返回捕获状态除外）。

    回滚本身是写操作：入口（CLI/agent/MCP）展示 rollback_plan 并由人确认后再传 confirm。
    回滚也走目标锁与执行记录：并发回滚会互相覆盖，失败/中断必须留下"恢复了几个文件"。
    """
    import execution
    d, meta = load_snapshot(snapshot_id)
    if meta.get("target"):
        raise OpsxError("远程快照须通过 remote.rollback 恢复")
    file_items = [item for item in meta["items"] if item["type"] == "file"]
    if file_items and not confirm:
        raise OpsxError("回滚会覆盖当前文件，属于写操作：请先预览并由人确认"
                        "（CLI: opsx rollback <id>；agent: ops_rollback 会展示差异并确认）")
    if file_items:
        code, message = _check_pending_unknown(f"rollback {snapshot_id}", None)
        if code:
            raise OpsxError(message)
    rec = execution.begin("rollback", f"rollback {snapshot_id}", None,
                          local_env(), snapshot_id=snapshot_id, phase="lock")
    try:
        with target_lock(None, actor="rollback", execution_id=rec["id"]):
            if file_items:
                code, message = _check_pending_unknown(f"rollback {snapshot_id}", None)
                if code:
                    execution.finish(rec["id"], "aborted", error=message, phase="lock")
                    raise OpsxError(message)
            execution.update(rec["id"], phase="backup")
            backup_sid = None
            report = []
            restored = 0
            restoring = False
            try:
                if file_items:
                    backup_sid = _rollback_backup(
                        snapshot_id, None, file_items, _local_read_state,
                        lambda src: stat.S_IMODE(Path(src).stat().st_mode))
                for item in meta["items"]:
                    if item["type"] == "file":
                        staged = None
                        try:
                            _local_restore_path(item["src"])
                            try:
                                current_stat = Path(item["src"]).stat()
                            except FileNotFoundError:
                                current_stat = None
                            with tempfile.NamedTemporaryFile(dir=Path(item["src"]).parent,
                                                             delete=False) as f:
                                staged = Path(f.name)
                            shutil.copy2(d / item["dest"], staged)
                            if current_stat is not None:
                                staged_stat = staged.stat()
                                if (staged_stat.st_uid, staged_stat.st_gid) != (
                                        current_stat.st_uid, current_stat.st_gid):
                                    # 原子 rename 会换 inode；须先还原已有文件的属主/组，
                                    # 不能把服务账户的配置静默变成执行 opsx 的账户所有。
                                    os.chown(staged, current_stat.st_uid, current_stat.st_gid)
                            mode = item.get("mode")
                            if mode is None:
                                mode = (stat.S_IMODE(current_stat.st_mode)
                                        if current_stat is not None else 0o600)
                            os.chmod(staged, mode)
                            execution.update(rec["id"], phase="restore")
                            restoring = True
                            os.replace(staged, item["src"])
                        except OSError as e:
                            raise OpsxError(f"文件回滚失败 {item['src']}: {e}") from e
                        finally:
                            if staged is not None:
                                staged.unlink(missing_ok=True)
                        report.append(f"已恢复文件: {item['src']}")
                        restored += 1
                    else:
                        out = (d / item["output"]).read_text(encoding="utf-8", errors="replace")
                        report.append(f"捕获状态 [{item.get('name') or item['cmd']}]:\n{out}")
            except OpsxError as e:
                _safe_audit("rollback-failed", snapshot_id=snapshot_id,
                      backup_snapshot_id=backup_sid, error=str(e), execution_id=rec["id"])
                # 部分恢复必须说清楚：只说"失败"会让人以为文件没动
                error = f"{e}（已恢复 {restored}/{len(file_items)} 个文件）"
                execution.finish(rec["id"], "failed" if restoring else "aborted", error=error)
                if backup_sid:
                    raise OpsxError(f"{error}（回滚前副本: {backup_sid}）") from e
                raise
            except BaseException:
                execution.finish(
                    rec["id"], "unknown" if restoring else "aborted",
                    error=f"回滚被中断，已恢复 {restored}/{len(file_items)} 个文件"
                          + ("，需核实" if restoring else "，命令未执行"))
                raise
            if backup_sid:
                report.append(f"回滚前副本: {backup_sid}"
                              f"（如需撤销本次回滚: opsx rollback {backup_sid}）")
            execution.finish(rec["id"], "succeeded", output="\n".join(report))
    except TargetBusy as e:
        execution.finish(rec["id"], "aborted", error=str(e), phase="lock")
        raise
    _safe_audit("rollback", snapshot_id=snapshot_id, backup_snapshot_id=backup_sid,
          execution_id=rec["id"], files=[item["src"] for item in file_items])
    execution.prune()
    return "\n".join(report)


def prune_snapshots(keep: int = 200) -> None:
    if type(keep) is not int or keep < 0:
        raise OpsxError("快照保留数须为非负整数")
    d = STATE_DIR / "snapshots"
    if not d.exists():
        return
    import execution
    protected = set()
    for path in (STATE_DIR / "executions").glob("*.json"):
        rec = execution._read(path)
        if rec is None:
            return  # 损坏的执行记录可能引用唯一恢复证据，先人工核实再清理。
        if rec["status"] == "running" or (rec["status"] == "unknown" and not rec.get("resolved")):
            if isinstance(rec.get("snapshot_id"), str):
                protected.add(rec["snapshot_id"])
    try:
        dirs = sorted(p for p in d.iterdir() if p.is_dir() and not p.is_symlink())
    except OSError as e:
        _safe_audit("snapshot-prune-failed", error=str(e))
        return
    ids = []
    backups = {}
    for path in dirs:
        try:
            meta = json.loads((path / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # 自动清理只处理已发布快照，缺少元数据的目录可能仍在写入。
            if keep == 0:
                ids.append(path)
            continue
        ids.append(path)
        if isinstance(meta, dict) and isinstance(meta.get("rollback_of"), str):
            backups[path.name] = meta["rollback_of"]
    while True:
        linked = {sid for sid, original in backups.items() if original in protected} - protected
        if not linked:
            break
        protected.update(linked)
    for p in ids[:-keep] if keep else ids:
        if p.name in protected:
            continue
        try:
            shutil.rmtree(p)
        except FileNotFoundError:
            continue  # 可能已被另一个进程清理。
        except OSError as e:
            _safe_audit("snapshot-prune-failed", snapshot_id=p.name, error=str(e))
            continue
        _safe_audit("prune", snapshot_id=p.name)


EXEC_TIMEOUT = 3600          # 变更命令默认最长 1 小时
EXEC_AUDIT_OUTPUT = 2000     # 审计里保留的输出字符数
# 退出码：0 成功 / 1 执行失败 / 2 无授权或守门拒绝 / 3 快照失败 /
# 4 超时（本机已终止；远程是否仍在跑见执行记录）/ 120 有未核实的 unknown 挡着 /
# 121 目标正被另一次变更占用。120/121 只描述"本次没执行"，不描述结果。
# 不使用 5/6：命令自身的退出码也可能是 5 或 6（rsync/curl/systemctl/自定义脚本都有），
# 那样调用方会把"命令真的失败了"误读成"没执行"。120/121 在运维工具里罕见。
EXEC_ABORT_UNKNOWN = 120
EXEC_ABORT_LOCK = 121


def _check_pending_unknown(cmd: str, target: str | None = None,
                           env: dict | None = None) -> tuple[int, str]:
    """所有写入口共用的防重放门禁；回滚以 snapshot_id 标识恢复动作。"""
    import execution
    blocked = execution.pending_unknown(target, cmd_hash(cmd, target),
                                        env=env or resolve_env(cmd, target), command=cmd)
    if blocked is None:
        return 0, ""
    where = f"目标 {target}" if target else "本机"
    return EXEC_ABORT_UNKNOWN, (
        f"[opsx] 拒绝执行：{where} 上有一条未核实的执行 {blocked['id']}"
        f"（{blocked.get('error') or '无法确认命令是否完成'}）。\n"
        "命令可能已经生效一部分，自动重放会造成重复生效。请先核实实际状态，再决定：\n"
        f"  opsx executions show {blocked['id']}\n"
        f"  opsx executions resolve {blocked['id']} --observed-ok|--observed-failed")


def _prepare_exec(cmd: str, target: str | None = None,
                  env: dict | None = None) -> tuple[int, str]:
    """执行前的统一门禁：守门 + 同目标同命令是否有未核实的 unknown。

    "不自动重放"落在这里：只要上一条执行还是 unknown（可能改了一半），就不放行
    同一条命令再跑一次。核实由人做（opsx executions resolve），不提供自动动作。
    """
    code, msg = check(cmd, target, env)
    if code != 0:
        return code, msg
    return _check_pending_unknown(cmd, target, env)


def exec_change(
    cmd: str,
    snapshot_files: list[str] | None = None,
    snapshot_cmds: list[tuple[str, str]] | None = None,
    timeout: int = EXEC_TIMEOUT,
    actor: str = "cli",
    lock_wait: float = DEFAULT_LOCK_WAIT,
    target: str | None = None,
    transport=None,
) -> tuple[int, str | None, str]:
    """原子执行：守门→锁→重验→快照→消耗审批→执行→记录状态。

    返回 (exit_code, snapshot_id, output)。输出一律 capture（调用方自行展示），
    同时写审计（截断）并落一条 execution 记录（含状态与证据）。

    锁覆盖"快照 + 执行"整段而不是只锁执行：两个会话交错时，后一个的快照可能
    已经包含前一个的改动，"回滚到快照"就回到一个中间态。

    target/transport 供 remote.exec_change 复用同一份骨架（本机/远程曾各维护
    一份 110 行拷贝，守门修复只落一半就是事故）：transport 提供远程差异点
    snap_file_into / snap_cmd_into / write_meta / run_change，缺省用本机实现。
    """
    import execution
    import remote  # 快照异常里要认 RemoteError；与 resolve_env 一样延迟导入避免成环
    snapshot_files = list(snapshot_files or [])
    snapshot_cmds = [(c, name) for c, name in (snapshot_cmds or [])]
    snap_file_into = transport.snap_file_into if transport else _snapshot_file_into
    snap_cmd_into = transport.snap_cmd_into if transport else _snapshot_cmd_into
    write_meta = transport.write_meta if transport else _write_meta
    run_change = transport.run_change if transport else _run_change
    where = f"目标 {target}" if target else "本机"
    code, msg = _prepare_exec(cmd, target)
    if code != 0:
        # 不在这里打印：调用方（CLI / agent 工具 / MCP）都会展示返回的 msg，
        # 再打一遍就等于同一个错误出现两次。
        return code, None, msg
    for c, _ in snapshot_cmds:  # 快照命令本身也过守门：否则可把写操作藏进抓取参数
        code, _ = check_snapshot_cmd(c, target=target)
        if code != 0:
            _safe_audit("exec-abort", cmd=cmd, target=target, reason=f"快照命令未通过守门: {c}")
            output = redact(f"[opsx] 快照命令未通过守门，已中止执行: {c}")
            return 2, None, output
    declared = check_snapshot_declaration(cmd, target, snapshot_files, snapshot_cmds)
    if declared:
        _safe_audit("exec-abort", cmd=cmd, target=target, reason="快照参数与审批声明不一致")
        return 2, None, declared

    _validate_lock_args(target, lock_wait)   # 参数错误要在建记录之前就失败
    rec = execution.begin("exec", cmd, target, resolve_env(cmd, target), phase="lock")
    sid = None
    dispatched = False   # 命令是否真的下发过：决定中断时记 unknown 还是 aborted
    try:
        with target_lock(target, wait=lock_wait, actor=actor, execution_id=rec["id"]):
            env = resolve_env(cmd, target)
            execution.update(rec["id"], env=env, host=env.get("host"))
            code, msg = _prepare_exec(cmd, target, env)
            if code != 0:
                _safe_audit("exec-abort", cmd=cmd, target=target, reason=msg)
                execution.finish(rec["id"], "aborted", error=msg, phase="lock")
                return code, None, msg
            declared = check_snapshot_declaration(cmd, target, snapshot_files, snapshot_cmds)
            if declared:
                execution.finish(rec["id"], "aborted", error=declared, phase="lock")
                return 2, None, declared
            if snapshot_files or snapshot_cmds:
                sid, d = begin_snapshot()
                items: list = []
                try:
                    execution.update(rec["id"], snapshot_id=sid, phase="snapshot")
                    for f in snapshot_files:
                        snap_file_into(d, f, items)
                    for c, name in snapshot_cmds:
                        snap_cmd_into(d, c, name, items)
                    write_meta(d, sid, items)
                except (OpsxError, remote.RemoteError,
                        subprocess.SubprocessError, OSError) as e:
                    shutil.rmtree(d, ignore_errors=True)
                    execution.update(rec["id"], snapshot_id=None)
                    output = redact(f"[opsx] {where}快照失败，已中止执行: {e}")
                    _safe_audit("exec-abort", cmd=cmd, target=target, reason=str(e))
                    execution.finish(rec["id"], "aborted", error=output, phase="snapshot")
                    return 3, None, output
            execution.update(rec["id"], phase="authorize")
            read_only = classify(cmd, target)[0] == "R0"
            if not read_only:
                # 只有需要审批的变更才消耗次数：R0 只读命令没有戳，也不该被要求有。
                # 剩余次数只对审批路径有意义，consume_stamp 的审计里已留痕。
                if consume_stamp(cmd, target, env, snapshot_files=snapshot_files,
                                 snapshot_cmds=snapshot_cmds) is None:
                    # 审批在"确定要执行"的这一刻才消耗；已经失效就不该再跑
                    output = (check_snapshot_declaration(cmd, target, snapshot_files, snapshot_cmds)
                              or "[opsx] 审批戳已失效或已用尽，已中止执行（未做任何变更）")
                    _safe_audit("exec-abort", cmd=cmd, target=target, snapshot_id=sid,
                                reason="审批戳已失效")
                    execution.finish(rec["id"], "aborted", error=output, phase="exec")
                    return 2, sid, output
            execution.update(rec["id"], phase="exec")
            dispatched = True   # 从这一刻起命令可能已经生效
            capture = {"max_output_bytes": READ_OUTPUT_LIMIT if read_only else CHANGE_OUTPUT_LIMIT}
            exit_code, status, output, err = run_change(cmd, timeout, **capture)
            if sid is None and not read_only:
                # 变更没带任何回滚材料：明说，别让人误以为 ops_rollback 能救
                output += ("\n[opsx] 注意：本次变更没有任何快照（未声明 snapshot_files/"
                           "snapshot_cmds），无自动回滚点；如需回滚只能按命令语义人工恢复。")
            execution.finish(rec["id"], status, exit_code=exit_code, error=err,
                             output=output)
    except TargetBusy as e:
        _safe_audit("exec-abort", cmd=cmd, target=target, reason=str(e))
        execution.finish(rec["id"], "aborted", error=str(e), phase="lock")
        return EXEC_ABORT_LOCK, None, str(e)
    except BaseException as e:  # 含 Ctrl-C：命令可能改了一半，不能当成"没执行"
        remote_cmd = "远端命令" if target else "命令"
        reason = (f"{type(e).__name__}: {e}" if not isinstance(e, KeyboardInterrupt)
                  else f"用户中断（Ctrl-C），无法确认{remote_cmd}是否完成")
        _safe_audit("exec-abort", cmd=cmd, target=target, snapshot_id=sid, reason=reason)
        # 命令没下发（还在拿锁/做快照/校验）就是明确的中止；下发过才谈得上"结果未知"
        execution.finish(rec["id"], "unknown" if dispatched else "aborted", error=reason)
        if isinstance(e, (OpsxError, KeyboardInterrupt)):
            raise OpsxError(redact(f"[opsx] 变更未完成：{reason}；"
                                   f"执行记录 {rec['id']} "
                                   + ("需核实" if dispatched else "命令未执行"))) from e
        raise
    _safe_audit("exec", cmd=cmd, target=target, snapshot_id=sid, exit_code=exit_code,
                execution_id=rec["id"], output=output[:EXEC_AUDIT_OUTPUT])
    prune_snapshots()
    execution.prune()
    return exit_code, sid, output


def _run_change(cmd: str, timeout: int, *,
                max_output_bytes: int | None = None) -> tuple[int, str, str, str | None]:
    """执行并归类结果，返回 (exit_code, 状态, 输出, 错误说明)。

    本机超时能 killpg 终止进程组，所以状态是 failed（明确失败）；远程超时不能
    确认远端是否还在跑，由 remote 那条路径判 unknown。
    """
    try:
        r = run_shell(cmd, timeout=timeout, max_output_bytes=max_output_bytes)
        output = redact(r.stdout + (("\n[stderr]\n" + r.stderr) if r.stderr.strip() else ""))
        if r.returncode < 0:
            return (r.returncode, "unknown",
                    output + f"\n[opsx] 执行进程被信号终止（exit {r.returncode}），"
                    "无法确认子进程是否完成，需先核实再决定是否重试",
                    f"执行进程被信号终止（exit {r.returncode}），执行状态未知")
        return r.returncode, "succeeded" if r.returncode == 0 else "failed", output, None
    except subprocess.TimeoutExpired:
        return (4, "failed",
                f"[opsx] 超时：命令超过 {timeout}s 未结束，已终止进程组",
                f"超时 {timeout}s，进程组已终止")
    except OutputLimitExceeded as e:
        # 与超时同类：进程组已被终止，是明确的失败；但已输出的那部分不返回
        return (1, "failed",
                redact(f"[opsx] {e}；进程组已终止，变更可能只完成了一部分，"
                       "请按执行记录核实"), f"{e}，进程组已终止")
    except (OSError, OpsxError) as e:
        return 1, "failed", redact(f"[opsx] 执行失败: {e}"), f"{type(e).__name__}: {e}"
