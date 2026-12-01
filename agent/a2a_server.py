"""A2A 服务端：AgentCard 发布 + JSON-RPC 路由 + 本地优先的鉴权。

暴露面就是攻击面：A2A 一旦监听就不是「本机 REPL」，而是网络入口。
因此默认只绑回环，且**非回环地址必须配 token**（fail closed）——没有 token 的公开
ops-agent 等于把审批闸门拆掉扔到网上。

AgentCard（`/.well-known/agent-card.json`）不强制鉴权：它只是能力声明，不含主机名、
凭据或路径；真正的 RPC 端点必须带 Bearer token。这是 A2A 部署的常见口径，也让
标准客户端能先发现能力、再带凭据调用。
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import os
import sys
import threading
from collections import OrderedDict
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import core  # noqa: E402,F401  与 tools.py 同一约定
from .a2a_sdk import A2AUnavailable, sdk  # noqa: E402
from . import skills as skills_mod  # noqa: E402

TOKEN_ENV = "OPSAGENT_A2A_TOKEN"
HOST_DEFAULT = "127.0.0.1"
PORT_DEFAULT = 8080
CARD_PATH = "/.well-known/agent-card.json"
SKILL_LIMIT = 20
MAX_TERMINAL_TASKS = 200   # 任务存储里常驻的终态 task 上限（见 bounded_task_store）

AGENT_NAME = "ops-agent"
AGENT_DESC = ("只读优先的运维智能体：本机/SSH/K8s/Docker 排查、确定性巡检、"
              "受控变更（写操作必须由调用方二次确认）。")


class StartupRefused(RuntimeError):
    """配置不安全或依赖缺失，拒绝启动。"""


def repo_version() -> str:
    try:
        return (Path(__file__).resolve().parent.parent / "VERSION").read_text(
            encoding="utf-8").strip() or "0.0.0"
    except OSError:
        return "0.0.0"


def base_url(host: str, port: int) -> str:
    """IPv6 字面量必须加方括号，否则 AgentCard 里的 URL 客户端无法解析。"""
    return f"http://[{host}]:{port}" if ":" in host else f"http://{host}:{port}"


def is_loopback(host: str) -> bool:
    if host in ("localhost", "127.0.0.1", "::1"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _wildcard_host(host: str) -> bool:
    if host in ("", "*"):
        return True
    try:
        return ipaddress.ip_address(host).is_unspecified
    except ValueError:
        return False


def _parse_public_url(value: str) -> SplitResult:
    error = StartupRefused(
        "--public-url 须为可访问的 HTTP(S) URL，可包含反代路径；"
        "请填写明确主机，不要包含凭据、查询或片段。")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise error from None
    if (parsed.scheme not in ("http", "https") or not parsed.hostname
            or _wildcard_host(parsed.hostname) or parsed.username is not None or port == 0
            or any(ch.isspace() or ord(ch) < 32 or ch in "\\?#\x7f" for ch in value)):
        raise error
    return parsed


def resolve_token(explicit: str | None = None) -> str:
    """token 只从参数或环境变量来。

    优先环境变量：命令行里的 `--token xxx` 会出现在 `ps` 输出与 shell 历史里。
    """
    return (explicit or os.environ.get(TOKEN_ENV) or "").strip()


def require_token(host: str, token: str) -> None:
    """非回环监听强制要求 token；不满足就拒绝启动，而不是打印一句警告继续跑。"""
    if is_loopback(host):
        return
    if not token:
        raise StartupRefused(
            f"拒绝在 {host} 上无鉴权启动：A2A 是网络入口，写操作审批不能裸奔。\n"
            f"请设置环境变量 {TOKEN_ENV}（或 --token），例如：\n"
            f"  export {TOKEN_ENV}=$(python3 -c 'import secrets;print(secrets.token_urlsafe(32))')\n"
            f"或只监听本机：--host {HOST_DEFAULT}")


def build_agent_card(base_url: str, streaming: bool = False):
    """构造 AgentCard。skills 从 skills/ 目录生成，与实际可加载的 playbook 对齐。"""
    s = sdk()
    pb = s.pb
    skills = []
    for item in skills_mod.catalog()[:SKILL_LIMIT]:
        name = str(item.get("name", "")).strip()
        if not name:
            continue
        skills.append(pb.AgentSkill(
            id=name[:64],
            name=name[:64],
            description=core.redact(str(item.get("description") or "").strip() or name)[:512],
            tags=["ops"],
        ))
    modes = ["text/plain"]
    return pb.AgentCard(
        name=AGENT_NAME,
        description=AGENT_DESC,
        version=repo_version(),
        supported_interfaces=[pb.AgentInterface(
            url=base_url.rstrip("/") + "/",
            protocol_binding=s.TransportProtocol.JSONRPC.value,
            protocol_version=s.PROTOCOL_VERSION_1_0,
        )],
        default_input_modes=modes,
        default_output_modes=modes,
        capabilities=pb.AgentCapabilities(streaming=streaming),
        skills=skills,
    )


def _bearer_from_scope(scope) -> bytes:
    for key, value in scope.get("headers") or []:
        if key.lower() == b"authorization":
            raw = value.strip()
            if raw[:7].lower() == b"bearer ":
                return raw[7:].strip()
            return b""
    return b""


class BearerAuthMiddleware:
    """纯 ASGI 中间件（不引 starlette 的 BaseHTTPMiddleware，少一层抽象）。"""

    def __init__(self, app, token: str):
        self.app = app
        self.token = token.encode("utf-8")

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        if scope.get("path") == CARD_PATH:
            return await self.app(scope, receive, send)
        supplied = _bearer_from_scope(scope)
        # 定长比较，避免按字节早退泄露 token 前缀。
        if not supplied or not hmac.compare_digest(supplied, self.token):
            body = json.dumps({"error": "unauthorized",
                               "hint": f"需要 Authorization: Bearer <{TOKEN_ENV}>"},
                              ensure_ascii=False).encode("utf-8")
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json; charset=utf-8"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        return await self.app(scope, receive, send)


def bounded_task_store(s, max_tasks: int = MAX_TERMINAL_TASKS):
    """给 SDK 的内存任务存储加 LRU 上限：只淘汰终态 task。

    `InMemoryTaskStore` 只是一个字典（save / get / delete / list，没有任何淘汰），
    而 a2a_executor 已给会话（MAX_SESSIONS）与待确认单（MAX_PENDING）设了上限并
    注明"不设限就是内存泄漏"——SDK 这一侧同样只增不减：每个 task 的 history 与完整
    artifact（未截断的回复正文）常驻内存，长期运行的服务会被它拖垮。

    只淘汰终态（completed / failed / canceled / rejected）task：INPUT_REQUIRED 仍在
    等人答复、WORKING 仍在执行的 task 永不淘汰。被淘汰的 task 再 GetTask 会得到
    "不存在"；需要长期留存请换数据库后端的 TaskStore。

    按 owner 分桶计数：SDK 1.x 的存储按 owner_resolver(context)（即
    context.user.user_name）分区，delete(task_id, context) 只在当前 owner 的分区内
    生效——全局计数会让"用 A 的上下文去删 B 的 task"静默失败，上限形同虚设。
    """
    terminal = frozenset((s.pb.TASK_STATE_COMPLETED, s.pb.TASK_STATE_FAILED,
                           s.pb.TASK_STATE_CANCELED, s.pb.TASK_STATE_REJECTED))

    class BoundedTaskStore(s.InMemoryTaskStore):
        def __init__(self):
            super().__init__()
            self._finished: "dict[str, OrderedDict]" = {}   # owner → task_id 的 LRU
            self._finished_lock = threading.Lock()
            # owner 解析器没有公开入口，只能从 SDK 的内部对象取；取不到（SDK 结构
            # 变了）时退回单桶 ""：宁可少删，也不误删。
            self._owner_of = getattr(getattr(self, "_impl", None), "owner_resolver", None)

        def _owner(self, context) -> str:
            if self._owner_of is None:
                return ""
            try:
                return str(self._owner_of(context))
            except Exception:  # noqa: BLE001 —— 解析不出 owner 就归单桶
                return ""

        async def save(self, task, context) -> None:
            await super().save(task, context)
            state = getattr(getattr(task, "status", None), "state", None)
            evict = []
            with self._finished_lock:
                bucket = self._finished.setdefault(self._owner(context), OrderedDict())
                if state in terminal:
                    bucket[task.id] = None
                    bucket.move_to_end(task.id)
                    while len(bucket) > max_tasks:
                        victim, _ = bucket.popitem(last=False)
                        evict.append(victim)
                else:
                    bucket.pop(task.id, None)
            for victim in evict:
                try:
                    # victim 与 context 同一 owner 分区：delete 才真的删得掉
                    await super().delete(victim, context)
                except Exception:  # noqa: BLE001 —— 淘汰失败不影响本次保存
                    pass

        async def get(self, task_id, context):
            task = await super().get(task_id, context)
            with self._finished_lock:
                bucket = self._finished.get(self._owner(context))
                if bucket is not None and task_id in bucket:
                    bucket.move_to_end(task_id)
            return task

        async def delete(self, task_id, context) -> None:
            await super().delete(task_id, context)
            with self._finished_lock:
                bucket = self._finished.get(self._owner(context))
                if bucket is not None:
                    bucket.pop(task_id, None)

    return BoundedTaskStore()


def create_app(executor, card, token: str = ""):
    """组装 ASGI app。token 非空时启用 Bearer 校验。"""
    s = sdk()
    handler = s.DefaultRequestHandler(
        agent_executor=executor, task_store=bounded_task_store(s), agent_card=card)
    routes = (s.create_agent_card_routes(card)
              + s.create_jsonrpc_routes(handler, rpc_url="/"))
    app = s.Starlette(routes=routes)
    return BearerAuthMiddleware(app, token) if token else app


def serve(host: str = HOST_DEFAULT, port: int = PORT_DEFAULT, token: str | None = None,
          model: str | None = None, timeout: int = 600, max_concurrent: int = 2,
          read_only: bool = False, public_url: str | None = None) -> int:
    """启动服务。返回进程退出码（0 正常，2 配置不安全/依赖缺失）。

    read_only：按无人值守只读工具集运行（tools.SCHEDULED_TOOLS），写操作与状态修改
    工具在 schema 与 dispatch 两层都不可用——即使目标机上已有合法审批戳也不能执行。
    R0 只读命令与 AgentCard 照常。
    """
    from .a2a_executor import build_executor

    tok = resolve_token(token)
    try:
        if public_url is None and _wildcard_host(host):
            raise StartupRefused(
                f"通配监听地址 {host!r} 无法作为 AgentCard 接口地址。"
                "请用 --public-url 指定客户端实际访问的 URL。")
        published = _parse_public_url(public_url) if public_url is not None else None
        require_token(host, tok)
        if published is not None and not is_loopback(published.hostname) and not tok:
            raise StartupRefused(f"--public-url 发布到非回环地址时须设置 {TOKEN_ENV} 或 --token。")
    except StartupRefused as e:
        print(f"[a2a] {e}", file=sys.stderr)
        return 2
    if not tok:
        print(f"[a2a] 提示：未设置 {TOKEN_ENV}，仅本机（{host}）可访问，"
              "其它本机进程仍可调用——需要隔离时请配 token。", file=sys.stderr)

    try:
        executor = build_executor(model=model, timeout=timeout,
                                  max_concurrent=max_concurrent,
                                  read_only=read_only)
        url = published.geturl().rstrip("/") if published is not None else base_url(host, port)
        card = build_agent_card(url)
        app = create_app(executor, card, tok)
        import uvicorn
    except A2AUnavailable as e:
        print(f"[a2a] {e}", file=sys.stderr)
        return 2
    except ImportError as e:
        # a2a-sdk 的 http-server extra 不含 uvicorn，只有 requirements-a2a.txt 才带。
        print(f"[a2a] 缺少 ASGI 服务器依赖（uvicorn）：{e}\n"
              "  安装：python3 -m pip install -r requirements-a2a.txt", file=sys.stderr)
        return 2

    print(f"[a2a] AgentCard: {url}{CARD_PATH}", file=sys.stderr)
    print(f"[a2a] JSON-RPC : {url}/  (auth={'bearer' if tok else 'none, loopback only'})",
          file=sys.stderr)
    print(f"[a2a] 模型={model or os.environ.get('OPSAGENT_MODEL') or '默认'} "
          f"超时={timeout}s 并发={max_concurrent}"
          f"{' 只读=开（无人值守只读工具集）' if read_only else ''}", file=sys.stderr)
    try:
        uvicorn.run(app, host=host, port=port, log_level="info")
    except OSError as e:
        # 端口占用/权限不足：给一句人话，不要把 uvicorn 的栈甩给用户
        print(f"[a2a] 启动失败（{host}:{port}）：{e}\n"
              "  端口被占用请换 --port，低端口需要特权。", file=sys.stderr)
        return 2
    return 0


def card_json(host: str = HOST_DEFAULT, port: int = PORT_DEFAULT) -> str:
    """打印 AgentCard JSON（不起服务，便于对接方先看能力声明）。"""
    from google.protobuf.json_format import MessageToDict
    card = build_agent_card(base_url(host, port))
    return json.dumps(MessageToDict(card), ensure_ascii=False, indent=2)
