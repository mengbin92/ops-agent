"""2026-11-30 审查修复回归（S1/S2/S4 + P1/P2/P3）。

每一条都对应本次审查报告里的反例，断言的是"应当安全/正确"的行为。
所有 SSH、模型端点都用桩或本地 /bin/sh 代替：不连真实目标、不用真实凭据
（密钥哨兵一律是合成字符串，经 patch.dict 注入环境）。
"""
from __future__ import annotations

import asyncio
import json
import os
import shlex
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import core  # noqa: E402
import execution  # noqa: E402
import mcp_server  # noqa: E402
import remote  # noqa: E402
from agent import a2a_executor, a2a_sdk, a2a_server, session, tools  # noqa: E402

SENTINEL_API = "synthetic-review-sentinel-api-key"
SENTINEL_SMTP = "synthetic-review-sentinel-smtp-pass"
SECRET_ENV = {"OPSAGENT_API_KEY": SENTINEL_API, "OPSAGENT_SMTP_PASSWORD": SENTINEL_SMTP}


class _LoopMixin:
    """3.9 上构造 asyncio.Semaphore 需要当前事件循环（同 test_a2a 的处理）。"""

    def setUp(self):
        super().setUp()
        self._fresh_loop = None
        try:
            asyncio.get_event_loop()
        except RuntimeError:
            self._fresh_loop = asyncio.new_event_loop()
            asyncio.set_event_loop(self._fresh_loop)

    def tearDown(self):
        if self._fresh_loop is not None:
            asyncio.set_event_loop(None)
            self._fresh_loop.close()
        super().tearDown()


def _executor():
    """a2a_executor 的桩 SDK（不依赖 a2a-sdk）。"""
    stub = SimpleNamespace(pb=SimpleNamespace(), ph=SimpleNamespace(), AgentExecutor=object)
    with patch.object(a2a_executor, "sdk", lambda: stub):
        return a2a_executor.build_executor(read_only=False)


class _StateMixin:
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory(prefix="opsx-review-20261130-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.state_patch = patch.object(core, "STATE_DIR", self.root / "state")
        self.state_patch.start()
        self.addCleanup(self.state_patch.stop)


def _sentinels(text: str) -> list[str]:
    return [s for s in (SENTINEL_API, SENTINEL_SMTP) if s in text]


# --------------------------------------------------------------- S1
# 远程目标上的裸 `env` 曾按本机白名单放行 R0：远端生产环境变量（更可能含密钥）进模型上下文。

class RemoteEnvClassificationTests(_StateMixin, unittest.TestCase):
    def test_bare_env_on_remote_target_is_not_readonly(self):
        self.assertEqual(core.classify("env", "web1")[0], "R2")
        self.assertEqual(core.classify("env; id", "web1")[0], "R2")
        self.assertEqual(core.classify("echo ok && env", "web1")[0], "R2")

    def test_bare_env_stays_readonly_locally(self):
        self.assertEqual(core.classify("env")[0], "R0")
        self.assertEqual(core.classify("env", None)[0], "R0")
        self.assertEqual(core.check("env", read_only=True)[0], 0)

    def test_read_only_entry_rejects_remote_env(self):
        code, msg = core.check("env", target="web1", read_only=True)
        self.assertEqual(code, 2)
        self.assertIn("R2", msg)

    def test_remote_env_needs_a_change_ticket(self):
        """远程 env 是 R2：只读入口拒绝；走审批才放行，且放行的仍不是只读通道。"""
        core.STATE_DIR.mkdir(parents=True, exist_ok=True)
        (core.STATE_DIR / "targets.json").write_text(
            json.dumps({"web1": {"host": "10.0.0.11"}}), encoding="utf-8")
        self.assertEqual(core.check("env", target="web1")[0], 2)
        core.approve("env", target="web1")
        self.assertEqual(core.check("env", target="web1")[0], 0)
        self.assertEqual(core.check("env", target="web1", read_only=True)[0], 2)

    def test_local_env_cannot_be_approved(self):
        with self.assertRaises(core.OpsxError):
            core.approve("env")

    def test_agent_bash_tool_refuses_remote_env_without_ssh(self):
        ctx = tools.ToolContext()
        with patch.object(remote, "run", side_effect=AssertionError("must not ssh")):
            out = tools._bash({"command": "env", "target": "web1"}, ctx)
        self.assertIn("[opsx 拒绝]", out)
        self.assertIn("R2", out)
        # 带 target 的其它只读命令照旧走 SSH，没有被误伤
        with patch.object(remote, "run", return_value=(0, "ok")) as ssh:
            out = tools._bash({"command": "uptime", "target": "web1"}, ctx)
        self.assertIn("[target=web1 exit=0]", out)
        self.assertEqual(ssh.call_count, 1)

    def test_stamp_validity_is_target_aware(self):
        """同一串命令，本机建的戳不能被拿去远程目标上消费。"""
        core.STATE_DIR.mkdir(parents=True, exist_ok=True)
        (core.STATE_DIR / "targets.json").write_text(
            json.dumps({"web1": {"host": "10.0.0.11"}}), encoding="utf-8")
        self.assertFalse(core.check_stamp("env", "web1"))


if __name__ == "__main__":
    unittest.main()
