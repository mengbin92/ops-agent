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


# --------------------------------------------------------------- P1
# _SECRET_KV 键名无界 → 平方级回溯：4.5 万字符 8 秒，32 万字符要数小时。

class RedactPerformanceTests(unittest.TestCase):
    LONG = "Zm9vYmFy-" * 5000          # 45000 字符 URL-safe base64

    def test_long_token_free_input_is_redacted_quickly(self):
        start = time.monotonic()
        out = core.redact(self.LONG)
        self.assertEqual(out, self.LONG)   # 不含凭据：原样保留
        self.assertLess(time.monotonic() - start, 2.0)

    def test_scaling_is_linear_not_quadratic(self):
        dense = ("A" * 63 + "-" * 8 + "B" * 63 + "." * 8) * 300   # 连字符/点密集
        samples = {}
        for factor in (1, 2):
            text = dense * factor
            start = time.monotonic()
            core.redact(text)
            samples[factor] = time.monotonic() - start
        # 平方级会给出 ~4×；给线性实现留 3× 的抖动余量
        self.assertLess(samples[2], samples[1] * 3 + 0.05, samples)

    def test_semantics_preserved_on_realistic_keys(self):
        cases = {
            "password=hunter2": "password=" + core.REDACTED,
            "export DB_PASSWORD='p@ss w0rd'": "export DB_PASSWORD=" + core.REDACTED,
            "api-key: abc123def456": "api-key: " + core.REDACTED,
            "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI": "AWS_SECRET_ACCESS_KEY=" + core.REDACTED,
            "PRIVATE_KEY=\"-----BEGIN RSA PRIVATE KEY-----\"":
                "PRIVATE_KEY=" + core.REDACTED,
            "\"token\": \"eyJhbGciOiJIUzI1NiJ9.payload.sig\"":
                "\"token\": " + core.REDACTED,
            "x-auth-token=abc": "x-auth-token=" + core.REDACTED,
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(core.redact(text), want)
        # Authorization 头两条规则都会命中（先 Bearer 值、再整段）：只要值不残留即可
        out = core.redact("Authorization: Bearer eyJhbGciOiJIUzI1NiJ9")
        self.assertNotIn("eyJhbGciOiJIUzI1NiJ9", out)
        self.assertIn(core.REDACTED, out)
        self.assertEqual(core.redact(out), out, "脱敏须幂等")

    def test_tokens_and_pem_blocks_are_still_redacted(self):
        pem = ("-----BEGIN PRIVATE KEY-----\nMIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7\n"
               "-----END PRIVATE KEY-----")
        self.assertEqual(core.redact(pem), core.REDACTED + " 私钥")
        sk = "sk-" + "A1b2C3d4E5f6G7h8" * 2
        self.assertEqual(core.redact("key " + sk), "key " + core.REDACTED)
        self.assertEqual(core.redact("token=abc"), "token=" + core.REDACTED)

    def test_plain_text_is_untouched(self):
        for text in ("", "reload nginx; status: 200", "token bucket filled, 5 tokens",
                     "NODE_ENV=production", "stdout: something happened"):
            with self.subTest(text=text):
                self.assertEqual(core.redact(text), text)


# --------------------------------------------------------------- P2
# 变更命令输出无内存上限；快照/diff/回滚把整份文件读进内存且 diff 近似 O(n·m)。

class OutputLimitTests(_StateMixin, unittest.TestCase):
    def test_capture_raises_dedicated_exception(self):
        with self.assertRaises(core.OutputLimitExceeded):
            core.capture_read_output(
                [sys.executable, "-c", "import sys; sys.stdout.write('x' * 100000)"], 10, 1000)

    def test_change_output_limit_is_applied_through_exec_change(self):
        cmd = f"{shlex.quote(sys.executable)} -c \"import sys; sys.stdout.write('y' * 200000)\""
        self.assertNotEqual(core.classify(cmd)[0], "R0")
        with patch.dict(os.environ, SECRET_ENV), \
                patch.object(core, "CHANGE_OUTPUT_LIMIT", 4096):
            core.approve(cmd, ttl_seconds=60)
            code, _, output = core.exec_change(cmd, timeout=30, actor="review")
        self.assertEqual(code, 1)
        self.assertIn("进程组已终止", output)
        rec = execution.find_latest(cmd)
        self.assertIsNotNone(rec)
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(_sentinels(output), [])

    def test_local_output_limit_is_a_clear_failure(self):
        err = core.OutputLimitExceeded("采集输出超过 1 字节上限")
        with patch.object(core, "run_shell", side_effect=err):
            self.assertEqual(core._run_change("true", 10, max_output_bytes=1),
                             (1, "failed", core.redact("[opsx] 采集输出超过 1 字节上限；进程组已终止，"
                                                        "变更可能只完成了一部分，请按执行记录核实"),
                              "采集输出超过 1 字节上限，进程组已终止"))

    def test_local_timeout_stays_failed(self):
        with patch.object(core, "run_shell", side_effect=subprocess.TimeoutExpired("sh", 5)):
            code, status, out, _ = core._run_change("sleep 60", 5)
        self.assertEqual((code, status), (4, "failed"))
        self.assertIn("超时", out)

    def test_other_errors_are_not_misreported_as_unknown(self):
        with patch.object(core, "run_shell", side_effect=core.OpsxError("boom")):
            self.assertEqual(core._run_change("true", 10)[:2], (1, "failed"))

    def test_remote_output_limit_is_unknown_not_failed(self):
        self.assertNotEqual(core.classify("systemctl restart app", "web1")[0], "R0")
        with patch.object(remote, "_ssh", side_effect=core.OutputLimitExceeded("采集输出超过 10 字节上限")):
            result = remote._run_remote_change("web1", "systemctl restart app", 30,
                                                max_output_bytes=10)
        self.assertEqual(result[:2], (1, "unknown"))
        self.assertIn("远端命令可能仍在执行", result[2])

    def test_remote_readonly_output_limit_stays_failed(self):
        """只读命令没有副作用：超限就是明确失败，不能记成需要人工核实的 unknown。"""
        self.assertEqual(core.classify("cat /etc/hosts", "web1")[0], "R0")
        with patch.object(remote, "_ssh", side_effect=core.OutputLimitExceeded("采集输出超过 10 字节上限")):
            result = remote._run_remote_change("web1", "cat /etc/hosts", 30, max_output_bytes=10)
        self.assertEqual(result[:2], (1, "failed"))
        self.assertIn("上限", result[2])

    def test_remote_timeout_stays_unknown(self):
        with patch.object(remote, "_ssh", side_effect=subprocess.TimeoutExpired("ssh", 30)):
            self.assertEqual(remote._run_remote_change("web1", "true", 30)[:2], (4, "unknown"))

    def test_remote_plain_error_is_still_failed(self):
        with patch.object(remote, "_ssh", side_effect=remote.RemoteError("connection refused")):
            self.assertEqual(remote._run_remote_change("web1", "true", 30)[:2], (1, "failed"))

    def test_remote_read_passes_limit_to_ssh_and_converts_error(self):
        seen = {}

        def fake_ssh(name, cmd, stdin=None, timeout=120, **kwargs):
            seen.update(kwargs)
            raise core.OutputLimitExceeded("采集输出超过 1048576 字节上限")

        with patch.object(remote, "_ssh", fake_ssh):
            with self.assertRaises(remote.RemoteError) as ctx:
                remote._remote_read("web1", "/etc/app.conf", max_bytes=1024 * 1024)
        self.assertEqual(seen, {"max_output_bytes": 1024 * 1024 + 4096})
        self.assertIn("上限", str(ctx.exception))

    def test_remote_read_default_limit_is_snapshot_limit(self):
        seen = {}

        def fake_ssh(name, cmd, stdin=None, timeout=120, **kwargs):
            seen.update(kwargs)
            raise remote.RemoteError("stop after recording")

        with patch.object(remote, "_ssh", fake_ssh):
            with self.assertRaises(remote.RemoteError):
                remote._remote_read("web1", "/etc/app.conf")
        self.assertEqual(seen, {"max_output_bytes": core.SNAPSHOT_FILE_LIMIT + 4096})


class SnapshotSizeLimitTests(_StateMixin, unittest.TestCase):
    def test_oversized_source_is_refused_before_copy(self):
        src = self.root / "big.conf"
        src.write_bytes(b"x" * 64)
        with patch.object(core, "SNAPSHOT_FILE_LIMIT", 32):
            with self.assertRaises(core.OpsxError) as ctx:
                core.snapshot_file(str(src))
        self.assertIn("上限", str(ctx.exception))
        snaps = core.STATE_DIR / "snapshots"
        self.assertFalse(snaps.exists() and any(snaps.iterdir()), "不得留下半截快照")

    def test_file_at_limit_is_accepted(self):
        src = self.root / "ok.conf"
        src.write_bytes(b"x" * 32)
        with patch.object(core, "SNAPSHOT_FILE_LIMIT", 32):
            self.assertTrue(core.snapshot_file(str(src)))

    def test_rollback_preview_refuses_oversized_current_file(self):
        src = self.root / "app.conf"
        src.write_bytes(b"version=1\n")
        sid = core.snapshot_file(str(src))
        src.write_bytes(b"version=2\n" + b"#" * 64)
        with patch.object(core, "SNAPSHOT_FILE_LIMIT", 40):
            with self.assertRaises(core.OpsxError) as ctx:
                core.rollback_plan(sid)
        self.assertIn("上限", str(ctx.exception))

    def test_local_read_state_enforces_limit(self):
        src = self.root / "state.conf"
        src.write_bytes(b"x" * 100)
        with patch.object(core, "SNAPSHOT_FILE_LIMIT", 99):
            with self.assertRaises(core.OpsxError):
                core._local_read_state(str(src))


class DiffPreviewTests(unittest.TestCase):
    PEM = ("-----BEGIN PRIVATE KEY-----\n"
           "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7fixturebodyline\n"
           "-----END PRIVATE KEY-----\n")

    def test_private_key_body_never_leaks_into_preview(self):
        current = ("server {\n" + self.PEM + "}\n").encode()
        archived = b"server {\n}\n"
        out = core._diff_text(current, archived, "/etc/app.conf", "snap-1")
        self.assertNotIn("MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7fixturebodyline", out)
        self.assertNotIn("-----BEGIN", out)
        self.assertIn(core.REDACTED, out)

    def test_large_file_is_compared_by_head_lines_only(self):
        base = [f"line {i:05d} value=a" for i in range(8000)]
        cur = list(base)
        old = list(base)
        cur[10] = "line 00010 value=b"            # 前部改动：必须出现在预览里
        old[7000] = "line 07000 value=old"        # 尾部改动：超出比对范围
        start = time.monotonic()
        out = core._diff_text("\n".join(cur).encode(), "\n".join(old).encode(), "f", "s")
        elapsed = time.monotonic() - start
        self.assertLess(elapsed, 2.0, f"diff 预览耗时 {elapsed:.2f}s")
        self.assertIn("value=b", out)
        self.assertIn("只比对前", out)

    def test_change_only_beyond_head_still_reports_change(self):
        cur = [f"line {i}" for i in range(2500)] + ["tail=new"]
        old = [f"line {i}" for i in range(2500)] + ["tail=old"]
        out = core._diff_text("\n".join(cur).encode(), "\n".join(old).encode(), "f", "s")
        # 看不出差异时必须说清是"只比了开头"，不能让人以为是脱敏盖住了变化
        self.assertIn("只比对前", out)
        self.assertIn("前 2000 行的脱敏文本预览无差异", out)
        self.assertNotIn("内容与快照一致", out)

    def test_identical_large_file_does_not_warn(self):
        data = ("\n".join(f"line {i}" for i in range(9000)) + "\n").encode()
        self.assertEqual(core._diff_text(data, data, "f", "s"), "（内容与快照一致）")

    def test_clipping_notice_survives_diff_limit_truncation(self):
        cur = ("\n".join(f"line {i} new" for i in range(9000)) + "\n").encode()
        old = ("\n".join(f"line {i} old" for i in range(9000)) + "\n").encode()
        out = core._diff_text(cur, old, "f", "s")
        self.assertIn("差异已截断", out)
        self.assertTrue(out.startswith("...[文件超过前"), out[:80])

    def test_change_on_last_kept_line_is_not_masked_by_clipping(self):
        """第 2000 行恰在截断边界上：改动不能因为截行而看起来"一致"。"""
        cur = [f"line {i}" for i in range(1999)] + ["edge=new"] + ["pad"] * 50
        old = [f"line {i}" for i in range(1999)] + ["edge=old"] + ["pad"] * 50
        out = core._diff_text("\n".join(cur).encode(), "\n".join(old).encode(), "f", "s")
        self.assertIn("edge=new", out)

    def test_identical_small_file_reports_consistent(self):
        data = b"a\nb\nc\n"
        self.assertEqual(core._diff_text(data, data, "f", "s"), "（内容与快照一致）")
        # 仅脱敏导致文本相同（未截行）：沿用原文案
        cur = b"password=aaa\n"
        old = b"password=bbb\n"
        self.assertEqual(core._diff_text(cur, old, "f", "s"), "（内容有变化，脱敏后的文本预览无差异）")

    def test_binary_is_skipped_and_diff_is_capped(self):
        self.assertEqual(core._diff_text(b"a\x00b", b"a", "f", "s"), "（二进制文件，差异从略）")
        self.assertEqual(core._diff_text(b"\xff\xfe", b"a", "f", "s"), "（二进制文件，差异从略）")
        cur = "\n".join(f"line {i} new" for i in range(2000)).encode()
        old = "\n".join(f"line {i} old" for i in range(2000)).encode()
        out = core._diff_text(cur, old, "f", "s")
        self.assertLessEqual(len(out), core.DIFF_LIMIT + 40)
        self.assertIn("差异已截断", out)

    def test_head_lines_reports_clipping(self):
        data = b"a\nb\nc"
        self.assertEqual(core._head_lines(data), (["a", "b", "c"], False))
        with patch.object(core, "DIFF_MAX_LINES", 2):
            self.assertEqual(core._head_lines(data), (["a", "b"], True))
            # 末尾换行符之后没有内容：不算"还有第 3 行"
            self.assertEqual(core._head_lines(b"a\nb\n"), (["a", "b"], False))
            self.assertEqual(core._head_lines(b"a\nb\n\n"), (["a", "b"], True))
            self.assertEqual(core._head_lines(b"a\nb"), (["a", "b"], False))


if __name__ == "__main__":
    unittest.main()
