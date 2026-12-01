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


# --------------------------------------------------------------- S2
# 审批后的变更命令子进程曾继承 OPSAGENT_API_KEY / SMTP 密码明文。

class ChildEnvironmentTests(_StateMixin, unittest.TestCase):
    def test_run_shell_drops_agent_secrets_in_shell_wrappers(self):
        with patch.dict(os.environ, SECRET_ENV):
            for cmd in ("env", "sh -c 'env'", "env | sort", "/bin/sh -c 'env'"):
                with self.subTest(cmd=cmd):
                    r = core.run_shell(cmd, 10)
                    self.assertEqual(r.returncode, 0, r.stderr)
                    self.assertEqual(_sentinels(r.stdout + r.stderr), [])
                    self.assertNotIn("OPSAGENT_API_KEY=", r.stdout)
                    self.assertNotIn("OPSAGENT_SMTP_PASSWORD=", r.stdout)

    def test_printenv_confirms_variables_are_absent(self):
        """不是"值被脱敏"，而是子进程环境里根本没有这两个变量。"""
        with patch.dict(os.environ, SECRET_ENV):
            self.assertTrue(all(os.environ.get(k) for k in SECRET_ENV), "前提：父进程环境里有哨兵")
            r = core.run_shell(
                "printenv OPSAGENT_API_KEY OPSAGENT_SMTP_PASSWORD; echo rc=$?", 10)
        self.assertEqual(r.stdout.strip(), "rc=1")

    def test_run_shell_keeps_ordinary_environment(self):
        with patch.dict(os.environ, {"REVIEW_FIXTURE_VAR": "kept"}):
            r = core.run_shell("printf '%s' \"$REVIEW_FIXTURE_VAR\"", 10)
        self.assertEqual(r.stdout, "kept")

    def test_run_shell_with_explicit_env_also_drops_secrets(self):
        with patch.dict(os.environ, SECRET_ENV):
            r = core.run_shell("env", 10, env=dict(os.environ))
        self.assertEqual(_sentinels(r.stdout), [])
        self.assertNotIn("OPSAGENT_API_KEY", r.stdout)

    def test_approved_change_command_never_sees_agent_secrets(self):
        """走真实审批 + exec_change 全链路：被批准的脚本拿到的是干净的子进程环境。"""
        cmd = "sh -c 'printenv OPSAGENT_API_KEY OPSAGENT_SMTP_PASSWORD; echo rc=$?'"
        self.assertNotEqual(core.classify(cmd)[0], "R0")
        with patch.dict(os.environ, SECRET_ENV):
            core.approve(cmd, ttl_seconds=60)
            code, _, output = core.exec_change(cmd, timeout=20, actor="review")
        self.assertEqual(code, 0, output)
        self.assertIn("rc=1", output, "printenv 找不到这两个变量")
        self.assertEqual(_sentinels(output), [])
        self.assertNotIn("OPSAGENT_API_KEY", output)


# --------------------------------------------------------------- S4
# ops_audit 的 tail 无上限：整份审计日志（最多 10 MiB）可被一次拉进模型上下文。

class AuditTailBoundTests(_StateMixin, unittest.TestCase):
    def _seed(self, count):
        core.STATE_DIR.mkdir(parents=True, exist_ok=True)
        lines = [{"ts": "2026-11-30T00:00:00+08:00", "action": "check",
                  "cmd": f"review fixture {i}"} for i in range(count)]
        (core.STATE_DIR / "audit.jsonl").write_text(
            "\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")

    @staticmethod
    def _tail(count, args=None):
        call = {"tail": count} if args is None else args
        payload = json.loads(mcp_server.call_tool("ops_audit", call)["content"][0]["text"])
        return payload["events"]

    def test_tail_over_200_is_rejected(self):
        self._seed(5)
        for bad in (201, 100000, -1, "50", True, 1.5):
            with self.subTest(tail=bad), self.assertRaises(core.OpsxError):
                mcp_server.call_tool("ops_audit", {"tail": bad})

    def test_tail_bound_is_not_silently_clamped(self):
        self._seed(5)
        with self.assertRaises(core.OpsxError):
            mcp_server.call_tool("ops_audit", {"tail": 999999})
        self.assertEqual(len(self._tail(5)), 5)

    def test_tail_zero_returns_no_rows(self):
        self._seed(5)
        self.assertEqual(self._tail(0), [])

    def test_tail_200_and_default_work(self):
        self._seed(5)
        self.assertEqual(len(self._tail(200)), 5)
        self.assertEqual(len(self._tail(None, {})), 5, "缺省 tail=20")
        self.assertEqual(len(self._tail(2)), 2)
        self.assertIn("review fixture 4", json.dumps(self._tail(1), ensure_ascii=False))


if __name__ == "__main__":
    unittest.main()
