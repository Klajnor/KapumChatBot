"""Автообновление: локальные Git-репозитории и моки вместо сервера/Telegram."""

from __future__ import annotations

import asyncio
import io
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from scripts.update_support import (
    check_error_summary,
    check_mcp,
    check_syntax,
    check_target,
    health_url,
    notify,
    read_config,
    trusted_tree,
)

ROOT = Path(__file__).resolve().parents[1]
BASH = (
    str(Path("C:/Program Files/Git/bin/bash.exe"))
    if os.name == "nt" and Path("C:/Program Files/Git/bin/bash.exe").is_file()
    else shutil.which("bash")
)


def git(root: Path, *args: str) -> str:
    """Выполнить Git только в явно переданном временном клоне."""
    return subprocess.check_output(
        ["git", "-C", str(root), *args], text=True, encoding="utf-8", stderr=subprocess.DEVNULL,
    ).strip()


def make_repo(root: Path) -> str:
    """Создать временный репозиторий с изолированными именем и email."""
    root.mkdir()
    git(root, "init", "-b", "master")
    git(root, "config", "user.name", "Update test")
    git(root, "config", "user.email", "test@example.invalid")
    git(root, "config", "core.autocrlf", "false")
    (root / ".gitignore").write_text(".env\n.venv/\ndata/\n", encoding="utf-8")
    (root / "module.py").write_text("value = 1\n", encoding="utf-8")
    (root / "requirements.txt").write_text("old-package\n", encoding="utf-8")
    git(root, "add", ".")
    git(root, "commit", "-m", "old")
    return git(root, "rev-parse", "HEAD")


def candidate(root: Path, files: dict[str, str]) -> str:
    """Подготовить следующий коммит, оставив master на старом."""
    git(root, "switch", "-c", "candidate")
    for name, text in files.items():
        file = root / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")
        git(root, "add", "-f", "--", name)
    git(root, "commit", "-m", "new")
    result = git(root, "rev-parse", "HEAD")
    git(root, "switch", "master")
    return result


def bash_path(path: Path | str) -> str:
    """Представить путь для Git Bash, не подменяя пути в рабочих файлах."""
    value = Path(path).as_posix()
    if os.name == "nt" and len(value) > 1 and value[1] == ":":
        value = f"/{value[0].lower()}{value[2:]}"
    return shlex.quote(value)


class UpdateSupportTests(unittest.TestCase):
    def test_service_owned_code_is_rejected_before_git_or_pip(self):
        root = Path("/fake-code")
        root_info = SimpleNamespace(st_uid=0, st_mode=0o40755)
        service_info = SimpleNamespace(st_uid=1000, st_mode=0o100644)

        def info(path):
            return service_info if path.name == "module.py" else root_info

        with (
            patch.object(Path, "stat", return_value=root_info),
            patch.object(Path, "lstat", info),
            patch("os.walk", return_value=[(str(root), ["data"], ["module.py"])]),
            self.assertRaises(ValueError),
        ):
            trusted_tree(root, "brain")

    def test_config_selects_one_platform_file_and_environment_wins(self):
        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {}, clear=True):
            root = Path(tmp)
            (root / ".env").write_text("OWNER_IDS=999\nBOT_TOKEN=wrong\n", encoding="utf-8")
            (root / ".env.linux").write_text('export BOT_TOKEN = "right" # comment\nHEALTH_PORT=8080\n', encoding="utf-8")
            config = read_config(root)
            self.assertEqual(config["BOT_TOKEN"], "right")
            self.assertNotIn("OWNER_IDS", config)
            with patch.dict(os.environ, {"BOT_TOKEN": "environment"}):
                self.assertEqual(read_config(root)["BOT_TOKEN"], "environment")

    def test_health_url_only_uses_loopback(self):
        self.assertEqual(health_url({}), "")
        self.assertEqual(health_url({"HEALTH_PORT": "8080", "HEALTH_HOST": "0.0.0.0"}), "http://127.0.0.1:8080/health")
        self.assertEqual(health_url({"HEALTH_PORT": "8080", "HEALTH_HOST": "::"}), "http://[::1]:8080/health")
        for config in ({"HEALTH_PORT": "65536"}, {"HEALTH_PORT": "8", "HEALTH_HOST": "example.org"}):
            with self.assertRaises(ValueError):
                health_url(config)

    def test_notify_validates_private_owners_and_does_not_print_token(self):
        config = {"BOT_TOKEN": "SECRET", "OWNER_IDS": "-100,invalid,123,123,456"}
        response = unittest.mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"ok":true}'
        opener = unittest.mock.MagicMock()
        opener.open.return_value = response
        with patch("urllib.request.build_opener", return_value=opener) as build:
            self.assertTrue(notify(config, "updated"))
            self.assertEqual(opener.open.call_count, 2)
            self.assertIn(b"chat_id=123", opener.open.call_args_list[0].args[0].data)
            proxy_handler = build.call_args.args[0]
            self.assertIsInstance(proxy_handler, urllib.request.ProxyHandler)
            self.assertEqual(proxy_handler.proxies, {})
        output = io.StringIO()
        with (
            patch("urllib.request.build_opener", return_value=opener),
            patch.object(opener, "open", side_effect=OSError("SECRET")),
            patch("sys.stderr", output),
        ):
            self.assertFalse(notify(config, "failure"))
        self.assertNotIn("SECRET", output.getvalue())
        # Отказ прямой доставки теперь виден, но без токена и текста ошибки.
        self.assertIn("Telegram notify failed", output.getvalue())
        self.assertIn("OSError", output.getvalue())

    def test_syntax_gate_does_not_import_modules_or_write_bytecode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "module.py").write_text('raise RuntimeError("must not execute")\n', encoding="utf-8")
            (root / ".venv").mkdir()
            (root / ".venv/broken.py").write_text("broken = (", encoding="utf-8")
            check_syntax([root])
            self.assertFalse((root / "__pycache__").exists())
            (root / "module.py").write_text("broken = (", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, r"module.py.*line 1"):
                check_syntax([root])

    def test_diagnostics_do_not_include_source_or_arbitrary_exception_text(self):
        self.assertNotIn("SECRET", check_error_summary(RuntimeError("SECRET")))
        self.assertNotIn("SECRET", check_error_summary(PermissionError(13, "SECRET", "/opt/brain/.env")))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "broken.py").write_text("SECRET = (\n", encoding="utf-8")
            with self.assertRaises(ValueError) as error:
                check_syntax([root])
            self.assertIn("broken.py", str(error.exception))
            self.assertNotIn("SECRET", str(error.exception))

    def test_target_preserves_ignored_files_and_protected_paths(self):
        for name in (".env", "data/brain.db", ".venv/new.py", ".mcp.json", "local.py"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp) / "repo"
                old = make_repo(root)
                new = candidate(root, {name: "remote"})
                if name == "local.py":
                    (root / name).write_text("local", encoding="utf-8")
                with self.assertRaises(ValueError):
                    check_target(root, old, new)
                self.assertEqual(git(root, "rev-parse", "HEAD"), old)

    def test_regular_new_files_are_allowed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            old = make_repo(root)
            new = candidate(root, {"module.py": "value = 2\n", "new.py": "pass\n"})
            check_target(root, old, new)

    def test_real_stdio_handshake_drops_secrets_and_disables_writes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "mcp_server.py").write_text(
                "import json, os, sys\n"
                "assert 'BOT_TOKEN' not in os.environ and 'LLM_API_KEY' not in os.environ\n"
                "assert os.environ['BRAIN_WRITE_ENABLED'] == 'false'\n"
                "for line in sys.stdin:\n"
                "    req = json.loads(line)\n"
                "    if 'id' not in req: continue\n"
                "    result = {} if req['method'] == 'initialize' else {'tools': [{'name': name} for name in "
                "['search_notes', 'get_note', 'get_chunk', 'list_notes']]}\n"
                "    print(json.dumps({'jsonrpc':'2.0','id':req['id'],'result':result}), flush=True)\n",
                encoding="utf-8",
            )
            with patch.dict(os.environ, {"BOT_TOKEN": "SECRET", "LLM_API_KEY": "SECRET", "BRAIN_WRITE_ENABLED": "true"}):
                asyncio.run(check_mcp(Path(sys.executable), root))
            (root / "mcp_server.py").write_text("raise ImportError('missing dependency')\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                asyncio.run(check_mcp(Path(sys.executable), root))

    def test_mcp_failure_reports_missing_module_without_raw_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "mcp_server.py").write_text(
                "import sys\n"
                "sys.stderr.write(\"ModuleNotFoundError: No module named 'Stemmer'\\n\")\n"
                "sys.stderr.write('PRIVATE_NOTE SECRET_TOKEN\\n')\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            with self.assertRaises(ValueError) as error:
                asyncio.run(check_mcp(Path(sys.executable), root))
            detail = str(error.exception)
            self.assertIn("MCP initialize", detail)
            self.assertIn("Stemmer", detail)
            self.assertIn("server exit=1", detail)
            self.assertNotIn("SECRET_TOKEN", detail)
            self.assertNotIn("PRIVATE_NOTE", detail)


@unittest.skipUnless(BASH and shutil.which("git"), "Нужны Bash и Git")
class UpdateShellTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.bot = self.root / "bot"
        self.brain = self.root / "brain"
        self.bot_old = make_repo(self.bot)
        self.brain_old = make_repo(self.brain)
        for repo in (self.bot, self.brain):
            (repo / ".venv").mkdir()
            (repo / ".venv/version").write_text("original", encoding="utf-8")
        (self.bot / "bot").mkdir()
        (self.bot / "scripts").mkdir()
        (self.root / "state").mkdir()
        (self.root / "run").mkdir()
        (self.root / "chatbot").mkdir()
        (self.root / "key").write_text("fake-key", encoding="utf-8")
        source = (ROOT / "scripts/update.sh").read_text(encoding="utf-8")
        # Загружаем те же определения в память, но без root-only _main.
        self.source = source[source.index("set -euo pipefail"):source.rindex('\n_main "$@"')]
        self.preamble = f"""
APP_DIR={bash_path(self.bot)}
BRAIN_DIR={bash_path(self.brain)}
STATE_DIR={bash_path(self.root / 'state')}
RUN_DIR={bash_path(self.root / 'run')}
BACKUP_DIR={bash_path(self.root / 'backups')}
REQUEST_FILE={bash_path(self.root / 'chatbot/update-request')}
STATUS_FILE={bash_path(self.root / 'chatbot/update-status')}
LOCK_FILE={bash_path(self.root / 'run/lock')}
mkdir -p "$RUN_DIR" "$BACKUP_DIR"
SUPPORT={bash_path(ROOT / 'scripts/update_support.py')}
BOT_PY={bash_path(sys.executable)}
BRAIN_PY="$BOT_PY"
KEY={bash_path(self.root / 'key')}
BOT_KEY="$KEY"
BRAIN_KEY="$KEY"
CALLS={bash_path(self.root / 'calls')}
_system_support() {{
    if [ "$1" = trusted ]; then return 0; fi
    "$BOT_PY" -I "$SUPPORT" "$@"
}}
_notify() {{ printf '%s\\n' "$1" >> "$CALLS"; }}
_fetch() {{ return 0; }}
systemctl() {{ printf '%s\\n' "$*" >> "$CALLS"; }}
"""

    def run_bash(self, code: str, expected: int = 0) -> subprocess.CompletedProcess:
        result = subprocess.run(
            [BASH, "--noprofile", "--norc", "-s"], input=self.source + self.preamble + code,
            text=True, encoding="utf-8", errors="replace", capture_output=True, check=False, cwd=self.root, timeout=30,
        )
        self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        return result

    def prepare_remote(self, repo: Path, new: str):
        name = "KapumChatBot" if repo == self.bot else "ObsidianBrain"
        git(repo, "remote", "add", "origin", f"git@github.com:Klajnor/{name}.git")
        git(repo, "update-ref", "refs/remotes/origin/master", new)

    def make_link(self, target: Path, link: Path) -> bool:
        """Создать настоящий симлинк; False — среда (Windows/Git Bash) не умеет."""
        for env in ("", "MSYS=winsymlinks:nativestrict "):
            code = f"rm -f -- {bash_path(link)}; {env}ln -s {bash_path(target)} {bash_path(link)}; [ -L {bash_path(link)} ]"
            if subprocess.run(
                [BASH, "--noprofile", "--norc", "-c", code], capture_output=True, timeout=20, check=False,
            ).returncode == 0:
                return True
        subprocess.run(
            [BASH, "--noprofile", "--norc", "-c", f"rm -f -- {bash_path(link)}"],
            capture_output=True, timeout=20, check=False,
        )
        return False

    def make_fifo(self, path: Path) -> bool:
        """Создать FIFO; False — среда (Windows/Git Bash) не умеет."""
        code = f"mkfifo -- {bash_path(path)}; [ -p {bash_path(path)} ]"
        return subprocess.run(
            [BASH, "--noprofile", "--norc", "-c", code], capture_output=True, timeout=20, check=False,
        ).returncode == 0

    def status(self) -> dict[str, list[str]]:
        """Разобрать update-status: имя поля -> поля после имени."""
        lines = {}
        text = (self.root / "chatbot/update-status").read_text(encoding="utf-8")
        for line in text.splitlines():
            fields = line.split("\t")
            self.assertIn(fields[0], {"checked_at", "mode", "bot", "brain"}, line)
            lines[fields[0]] = fields[1:]
        return lines

    def test_no_changes_does_not_stop_service(self):
        self.prepare_remote(self.bot, self.bot_old)
        self.run_bash('''
_check_repo bot "$APP_DIR" "$KEY" "$BOT_PY" Klajnor/KapumChatBot.git
test "$REPO_UPD" = 0
test "$(_state bot)" = ok
test ! -f "$CALLS"
''')

    def test_dirty_repo_is_skipped_but_other_repo_can_update(self):
        bot_new = candidate(self.bot, {"module.py": "value = 2\n"})
        brain_new = candidate(self.brain, {"module.py": "value = 2\n"})
        self.prepare_remote(self.bot, bot_new)
        self.prepare_remote(self.brain, brain_new)
        (self.bot / "module.py").write_text("local user work\n", encoding="utf-8")
        self.run_bash('''
_check_repo bot "$APP_DIR" "$KEY" "$BOT_PY" Klajnor/KapumChatBot.git
test "$REPO_UPD" = 0
_check_repo brain "$BRAIN_DIR" "$KEY" "$BRAIN_PY" Klajnor/ObsidianBrain.git
test "$REPO_UPD" = 1
test "$BLOCKED" = 1
''')
        self.assertEqual((self.bot / "module.py").read_text(encoding="utf-8"), "local user work\n")

    def test_local_commits_are_never_discarded(self):
        new = candidate(self.bot, {"module.py": "value = 2\n"})
        self.prepare_remote(self.bot, new)
        (self.bot / "local.py").write_text("pass\n", encoding="utf-8")
        git(self.bot, "add", "local.py")
        git(self.bot, "commit", "-m", "local")
        head = git(self.bot, "rev-parse", "HEAD")
        self.run_bash('''
_check_repo bot "$APP_DIR" "$KEY" "$BOT_PY" Klajnor/KapumChatBot.git
test "$REPO_UPD" = 0
test "$BLOCKED" = 1
''')
        self.assertEqual(git(self.bot, "rev-parse", "HEAD"), head)

    def test_failed_commit_is_not_retried(self):
        new = candidate(self.bot, {"module.py": "value = 2\n"})
        self.prepare_remote(self.bot, new)
        (self.root / "state/bot.state").write_text(f"failed:{new}\n", encoding="utf-8")
        self.run_bash('''
_check_repo bot "$APP_DIR" "$KEY" "$BOT_PY" Klajnor/KapumChatBot.git
test "$REPO_UPD" = 0
test ! -f "$CALLS"
''')

    def test_fetch_failure_is_non_destructive_and_notifies_once(self):
        self.prepare_remote(self.bot, self.bot_old)
        self.run_bash('''
_fetch() { return 1; }
_check_repo bot "$APP_DIR" "$KEY" "$BOT_PY" Klajnor/KapumChatBot.git
_check_repo bot "$APP_DIR" "$KEY" "$BOT_PY" Klajnor/KapumChatBot.git
test "$REPO_UPD" = 0
test "$BLOCKED" = 1
''')
        self.assertEqual(git(self.bot, "rev-parse", "HEAD"), self.bot_old)
        calls = (self.root / "calls").read_text(encoding="utf-8")
        self.assertEqual(calls.count("git fetch failed"), 1)

    def test_syntax_failure_restores_brain_without_touching_data(self):
        new = candidate(self.brain, {"module.py": "value = (\n"})
        (self.brain / "data").mkdir()
        (self.brain / "data/brain.db").write_bytes(b"unchanged database")
        self.run_bash(f'''
UPD_BRAIN=1 BRAIN_OLD={self.brain_old} BRAIN_NEW={new}
_restart_services() {{ echo restart >> "$CALLS"; }}
if _apply_update; then exit 9; fi
_failed_update
''')
        self.assertEqual(git(self.brain, "rev-parse", "HEAD"), self.brain_old)
        self.assertEqual((self.brain / "data/brain.db").read_bytes(), b"unchanged database")

    def test_concurrent_local_commit_is_not_reset_by_rollback(self):
        new = candidate(self.brain, {"module.py": "value = 2\n"})
        (self.brain / "local.py").write_text("pass\n", encoding="utf-8")
        git(self.brain, "add", "local.py")
        git(self.brain, "commit", "-m", "concurrent administrator work")
        local_head = git(self.brain, "rev-parse", "HEAD")
        self.run_bash(f'''
UPD_BRAIN=1 BRAIN_OLD={self.brain_old} BRAIN_NEW={new}
_restart_services() {{ return 0; }}
if _apply_update; then exit 9; fi
test "$BRAIN_TOUCHED" = 0
_failed_update
''')
        self.assertEqual(git(self.brain, "rev-parse", "HEAD"), local_head)

    def test_both_repos_rollback_with_exact_venv_after_pip_failure(self):
        bot_new = candidate(self.bot, {"module.py": "value = 2\n", "requirements.txt": "new-package\n"})
        brain_new = candidate(self.brain, {"module.py": "value = 2\n", "requirements.txt": "new-package\n"})
        self.run_bash(f'''
UPD_BOT=1 UPD_BRAIN=1 BOT_REQ=1 BRAIN_REQ=1
BOT_OLD={self.bot_old} BOT_NEW={bot_new}
BRAIN_OLD={self.brain_old} BRAIN_NEW={brain_new}
_install_deps() {{
    echo modified > "$APP_DIR/.venv/version"
    echo added > "$APP_DIR/.venv/new-package"
    return 1
}}
_restart_services() {{ echo restart >> "$CALLS"; }}
if _apply_update; then exit 9; fi
_failed_update
test "$TRANSACTION" = 0
test "$(_state bot)" = failed:{bot_new}
test "$(_state brain)" = failed:{brain_new}
_notify_result
''')
        for repo, old in ((self.bot, self.bot_old), (self.brain, self.brain_old)):
            self.assertEqual(git(repo, "rev-parse", "HEAD"), old)
            self.assertEqual((repo / ".venv/version").read_text(encoding="utf-8"), "original")
            self.assertFalse((repo / ".venv/new-package").exists())
        calls = (self.root / "calls").read_text(encoding="utf-8")
        self.assertIn("Previous code and environments restored", calls)

    def test_brain_only_change_stops_bot_before_updating_and_keeps_bot_head(self):
        new = candidate(self.brain, {"module.py": "value = 2\n"})
        self.run_bash(f'''
UPD_BRAIN=1 BRAIN_OLD={self.brain_old} BRAIN_NEW={new}
_restart_services() {{ echo restarted >> "$CALLS"; }}
_apply_update
test "$BRAIN_TOUCHED" = 1
test "$BOT_TOUCHED" = 0
''')
        self.assertEqual(git(self.bot, "rev-parse", "HEAD"), self.bot_old)
        self.assertEqual(git(self.brain, "rev-parse", "HEAD"), new)
        self.assertTrue((self.root / "calls").read_text(encoding="utf-8").startswith("stop chat_bot.service\n"))

    def test_mcp_startup_failure_rolls_back_even_when_bot_is_healthy(self):
        new = candidate(self.brain, {"module.py": "value = 2\n"})
        (self.bot / "restart.sh").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
        self.run_bash(f'''
UPD_BRAIN=1 BRAIN_OLD={self.brain_old} BRAIN_NEW={new}
_wait_healthy() {{ return 0; }}
timeout() {{ [ "$(_git "$BRAIN_DIR" rev-parse HEAD)" = "$BRAIN_OLD" ]; }}
if _apply_update; then exit 9; fi
_failed_update
test "$KEEP_BACKUP" = 0
_notify_result
''')
        self.assertEqual(git(self.brain, "rev-parse", "HEAD"), self.brain_old)
        self.assertIn("Previous code and environments restored", (self.root / "calls").read_text(encoding="utf-8"))

    def test_git_update_never_runs_repository_hooks(self):
        new = candidate(self.brain, {"module.py": "value = 2\n"})
        hook = self.brain / ".git/hooks/post-merge"
        sentinel = self.root / "hook-ran"
        hook.write_text(f"#!/bin/sh\ntouch {bash_path(sentinel)}\n", encoding="utf-8")
        hook.chmod(0o755)
        self.run_bash(f'_git "$BRAIN_DIR" merge --ff-only --no-edit {new}\n')
        self.assertFalse(sentinel.exists())

    def test_health_wait_is_relative_even_after_long_fetch(self):
        self.run_bash('''
SECONDS=100
_active() { return 0; }
_unit_fingerprint() { echo steady; }
_support() { return 0; }
sleep() { SECONDS=$((SECONDS + $1)); }
before=$SECONDS
_wait_healthy
test "$((SECONDS - before))" -ge 20
''')

    def test_crash_loop_never_counts_as_healthy(self):
        self.run_bash('''
SECONDS=100
_active() { return 0; }
_unit_fingerprint() { if [ "$SECONDS" -gt 100 ]; then echo restarted; else echo initial; fi; }
_support() { return 0; }
sleep() { SECONDS=$((SECONDS + $1)); }
if _wait_healthy; then exit 9; fi
''')

    def test_running_pull_is_deferred_without_killing_indexer(self):
        self.run_bash('''
UPD_BRAIN=1 UPD_BOT=1
_active() { [ "$1" = "$PULL_TIMER" ]; }
systemctl() {
    if [ "$1" = show ]; then echo activating; else echo "$*" >> "$CALLS"; fi
}
_pause_indexer
test "$UPD_BRAIN" = 0
test "$UPD_BOT" = 1
test -z "$FAILURE_STAGE"
_resume_timer
''')
        self.assertFalse((self.root / "calls").exists())
        self.assertFalse((self.root / "state/brain.state").exists())

    def test_incomplete_rollback_is_reported_and_backups_retained(self):
        self.run_bash('''
UPD_BRAIN=1 BRAIN_TOUCHED=1 BRAIN_NEW=new BRAIN_OLD=old
FAILURE_STAGE=brain.mcp FAILURE_CODE=124 FAILURE_DETAIL=timeout
_git() { return 1; }
_restore_venv() { return 0; }
_restart_services() { return 0; }
_failed_update
test "$KEEP_BACKUP" = 1
_notify_result
''')
        detail = (self.root / "calls").read_text(encoding="utf-8")
        self.assertIn("rollback is incomplete", detail)
        self.assertIn("brain.mcp (exit 124)", detail)
        self.assertIn("rollback.brain.checkout (exit 1)", detail)

    def test_exit_always_restores_timer_after_success_failure_or_incomplete_rollback(self):
        for outcome, keep, status in (("success", 0, 0), ("failed", 0, 1), ("failed", 1, 1)):
            with self.subTest(outcome=outcome, keep_backup=keep):
                self.run_bash(f'''
: > "$CALLS"
echo snapshot > "$BACKUP_DIR/snapshot"
OUTCOME={outcome} KEEP_BACKUP={keep} TIMER_WAS_ACTIVE=1
ROLLBACK_REPORT="complete"
timer_on=0
_active() {{ [ "$timer_on" = 1 ]; }}
systemctl() {{
    if [ "$1" = start ]; then
        timer_on=1
        echo "$*" >> "$CALLS"
    else
        echo "ActiveState=active"
    fi
}}
set +e
(exit {status})
_on_exit
''', expected=status)
                detail = (self.root / "calls").read_text(encoding="utf-8")
                self.assertIn("start brain-pull.timer", detail)
                self.assertIn("active (schedule restored)", detail)
                self.assertEqual((self.root / "backups/snapshot").exists(), bool(keep))

    def test_interrupt_rolls_back_and_restores_timer_preserving_exit_status(self):
        self.run_bash('''
TRANSACTION=1 TIMER_WAS_ACTIVE=1 UPD_BRAIN=1 BRAIN_NEW=new
CURRENT_STAGE=brain.dependencies
timer_on=0
_rollback() { echo rollback >> "$CALLS"; return 0; }
_active() { [ "$timer_on" = 1 ]; }
systemctl() {
    if [ "$1" = start ]; then timer_on=1; echo "$*" >> "$CALLS"; fi
}
set +e
(exit 143)
_on_exit
''', expected=143)
        detail = (self.root / "calls").read_text(encoding="utf-8")
        self.assertIn("rollback\nstart brain-pull.timer", detail)
        self.assertIn("brain.dependencies (exit 143)", detail)
        self.assertIn("interrupted", detail)

    def test_timer_restore_failure_has_diagnostics_and_nonzero_exit(self):
        self.run_bash('''
OUTCOME=success TIMER_WAS_ACTIVE=1
ROLLBACK_REPORT="not needed (new code and service checks OK)"
_active() { return 1; }
systemctl() {
    if [ "$1" = start ]; then return 5; fi
    echo "LoadState=masked ActiveState=inactive"
}
_on_exit
''', expected=1)
        detail = (self.root / "calls").read_text(encoding="utf-8")
        self.assertIn("timer.resume (exit 5)", detail)
        self.assertIn("FAILED to resume", detail)
        self.assertIn("LoadState=masked", detail)
        self.assertIn("journalctl -u kapum-update", detail)

    def test_enabled_inactive_timer_is_recovered_but_disabled_timer_stays_off(self):
        for enabled in (True, False):
            with self.subTest(enabled=enabled):
                self.run_bash(f'''
: > "$CALLS"
timer_on=0
_active() {{ [ "$timer_on" = 1 ]; }}
systemctl() {{
    if [ "$1" = is-enabled ]; then
        echo {"enabled" if enabled else "disabled"}
    elif [ "$1" = start ]; then
        timer_on=1
        echo "$*" >> "$CALLS"
    fi
}}
_remember_timer
_on_exit
''')
                detail = (self.root / "calls").read_text(encoding="utf-8")
                self.assertEqual("start brain-pull.timer" in detail, enabled)
                self.assertNotIn("enable brain-pull.timer", detail)

    def test_pull_starting_during_timer_pause_is_deferred_and_schedule_restored(self):
        self.run_bash('''
UPD_BRAIN=1
timer_on=1
_active() { [ "$timer_on" = 1 ]; }
systemctl() {
    if [ "$1" = show ]; then
        if [ -f "$STATE_DIR/pull-checked" ]; then
            echo activating
        else
            touch "$STATE_DIR/pull-checked"
            echo inactive
        fi
    elif [ "$1" = stop ]; then
        timer_on=0
        echo "$*" >> "$CALLS"
    elif [ "$1" = start ]; then
        timer_on=1
        echo "$*" >> "$CALLS"
    fi
}
_pause_indexer
test "$UPD_BRAIN" = 0
_on_exit
''')
        self.assertEqual((self.root / "calls").read_text(encoding="utf-8"), "stop brain-pull.timer\nstart brain-pull.timer\n")
        self.assertFalse((self.root / "state/brain.state").exists())

    def test_raw_command_output_is_not_sent_in_failure_notification(self):
        self.run_bash('''
if _step brain.mcp _checked_command bash -c 'echo PRIVATE_NOTE_SECRET >&2; exit 13'; then exit 9; fi
OUTCOME=failed
_notify_result
''')
        detail = (self.root / "calls").read_text(encoding="utf-8")
        self.assertIn("brain.mcp (exit 13)", detail)
        self.assertNotIn("PRIVATE_NOTE_SECRET", detail)

    def test_manual_check_reports_status_without_touching_code_or_services(self):
        new = candidate(self.bot, {"module.py": "value = 2\n"})
        self.prepare_remote(self.bot, new)
        self.prepare_remote(self.brain, self.brain_old)
        (self.root / "chatbot/update-request").write_text("check\n", encoding="utf-8")
        self.run_bash('''
flock() { return 0; }
exec 9>"$LOCK_FILE"
_read_request
test "$MODE" = check
_lock
test ! -f "$REQUEST_FILE"
_check_all
test "$UPD_BOT" = 1
_write_status
''')
        # Код не изменился, сервисы не трогались, снимков окружений нет.
        self.assertEqual(git(self.bot, "rev-parse", "HEAD"), self.bot_old)
        self.assertFalse((self.root / "calls").exists())
        self.assertEqual(list((self.root / "backups").iterdir()), [])
        self.assertFalse((self.root / "chatbot/update-request").exists())
        status = self.status()
        self.assertTrue(status["checked_at"][0].endswith("Z"))
        self.assertEqual(status["mode"], ["check"])
        self.assertEqual(status["bot"][:3], ["update-available", self.bot_old[:7], new[:7]])
        self.assertEqual(status["brain"][:3], ["up-to-date", self.brain_old[:7], self.brain_old[:7]])

    def test_manual_update_retries_a_rolled_back_commit(self):
        new = candidate(self.bot, {"module.py": "value = 2\n"})
        self.prepare_remote(self.bot, new)
        self.prepare_remote(self.brain, self.brain_old)
        (self.root / "state/bot.state").write_text(f"failed:{new}\n", encoding="utf-8")
        # Таймер коммит после отката не повторяет.
        self.run_bash('''
_check_all
test "$UPD_BOT" = 0
test "$BOT_RESULT" = update-available
''')
        self.assertEqual(git(self.bot, "rev-parse", "HEAD"), self.bot_old)
        # Ручная заявка update его применяет.
        (self.root / "chatbot/update-request").write_text(" update \n", encoding="utf-8")
        self.run_bash(f'''
flock() {{ return 0; }}
exec 9>"$LOCK_FILE"
_read_request
test "$MODE" = update
test "$FORCE" = 1
_lock
test ! -f "$REQUEST_FILE"
_check_all
test "$UPD_BOT" = 1
test "$BOT_NEW" = {new}
_restart_services() {{ echo restart >> "$CALLS"; }}
_apply_update
_updated
''')
        self.assertEqual(git(self.bot, "rev-parse", "HEAD"), new)
        self.assertIn("restart", (self.root / "calls").read_text(encoding="utf-8"))
        status = self.status()
        self.assertEqual(status["mode"], ["update"])
        self.assertEqual(status["bot"][:3], ["updated", self.bot_old[:7], new[:7]])
        self.assertEqual(status["brain"][0], "up-to-date")

    def test_busy_lock_leaves_the_request_for_the_next_run(self):
        (self.root / "chatbot/update-request").write_text("update\n", encoding="utf-8")
        self.run_bash('''
flock() { return 1; }
_read_request
if _lock; then exit 9; fi
test "$MODE" = update
''')
        self.assertTrue((self.root / "chatbot/update-request").exists())

    def test_broken_or_absent_request_keeps_auto_mode(self):
        self.run_bash('''
_read_request
test "$MODE" = auto
test "$MANUAL" = 0
''')
        for content in ("", "\n", "check\nupdate\n", "pause\n"):
            with self.subTest(content=content):
                (self.root / "chatbot/update-request").write_text(content, encoding="utf-8")
                self.run_bash('''
flock() { return 0; }
exec 9>"$LOCK_FILE"
_read_request
test "$MODE" = auto
test "$MANUAL" = 1
test "$FORCE" = 0
_lock
test ! -f "$REQUEST_FILE"
''')

    def test_status_detail_is_one_short_line_and_missing_file_is_harmless(self):
        self.run_bash('''
test ! -f "$STATUS_FILE"
BOT_RESULT=failed
BOT_DETAIL=$'stage\\twith\\ttabs\\nsecond line '$(printf 'x%.0s' {1..400})
_write_status
test -f "$STATUS_FILE"
''')
        status = self.status()
        self.assertEqual(status["mode"], ["auto"])
        self.assertEqual(status["bot"][0], "failed")
        detail = status["bot"][3]
        self.assertIn("stage with tabs second line", detail)
        self.assertLessEqual(len(detail), 300)
        self.assertNotIn("brain", status)

    def test_check_mode_skips_timer_memory_and_backup_dir(self):
        self.run_bash('''
MODE=check
BACKUP_DIR=""
_remember_timer() { echo remember >> "$CALLS"; }
if _should_apply; then exit 9; fi
# Те же guard-и, что в _main: таймер не вспоминается, BACKUP_DIR не создаётся.
if _should_apply; then _remember_timer; fi
if _should_apply; then BACKUP_DIR=$(mktemp -d "$STATE_DIR/backup.XXXXXXXX"); fi
test -z "$BACKUP_DIR"
''')
        self.assertFalse((self.root / "calls").exists())
        self.assertEqual(list((self.root / "state").iterdir()), [])
        # Обычный прогон по-прежнему применяет обновление.
        self.run_bash('MODE=auto\n_should_apply\n')

    def test_request_directory_is_removed_and_update_still_applies(self):
        new = candidate(self.bot, {"module.py": "value = 2\n"})
        self.prepare_remote(self.bot, new)
        self.prepare_remote(self.brain, self.brain_old)
        (self.root / "chatbot/update-request").mkdir()
        (self.root / "chatbot/update-request/junk").write_text("x", encoding="utf-8")
        self.run_bash('''
flock() { return 0; }
exec 9>"$LOCK_FILE"
_read_request
test "$MODE" = auto
test "$MANUAL" = 1
_lock
test ! -e "$REQUEST_FILE"
_check_all
test "$UPD_BOT" = 1
_restart_services() { echo restart >> "$CALLS"; }
_apply_update
_updated
''')
        self.assertFalse((self.root / "chatbot/update-request").exists())
        self.assertEqual(git(self.bot, "rev-parse", "HEAD"), new)
        self.assertEqual(self.status()["bot"][:2], ["updated", self.bot_old[:7]])

    def test_fifo_request_is_removed_without_blocking_the_run(self):
        if not self.make_fifo(self.root / "chatbot/update-request"):
            self.skipTest("FIFO недоступен в этой среде")
        self.run_bash('''
flock() { return 0; }
exec 9>"$LOCK_FILE"
_read_request
test "$MODE" = auto
test "$MANUAL" = 1
_lock
test ! -e "$REQUEST_FILE"
''')

    def test_preexisting_status_tmp_is_replaced_not_appended(self):
        (self.root / "chatbot/update-status.tmp").write_text("stale junk\n" * 200, encoding="utf-8")
        self.run_bash('''
MODE=check
_write_status
test -f "$STATUS_FILE"
test ! -e "$STATUS_FILE.tmp"
''')
        text = (self.root / "chatbot/update-status").read_text(encoding="utf-8")
        self.assertNotIn("stale junk", text)
        self.assertEqual(self.status()["mode"], ["check"])

    def test_status_tmp_symlink_is_not_followed(self):
        victim = self.root / "victim"
        victim.write_text("safe", encoding="utf-8")
        if not self.make_link(victim, self.root / "chatbot/update-status.tmp"):
            self.skipTest("симлинки недоступны в этой среде")
        self.run_bash('''
test -L "$STATUS_FILE.tmp"
_write_status
test -f "$STATUS_FILE"
test ! -L "$STATUS_FILE.tmp"
''')
        self.assertEqual(victim.read_text(encoding="utf-8"), "safe")
        self.assertFalse((self.root / "chatbot/update-status.tmp").exists())

    def test_failed_run_before_rollback_is_not_reported_as_update_available(self):
        self.run_bash('''
MODE=update MANUAL=1 OUTCOME=failed
UPD_BOT=1 UPD_BRAIN=1 BOT_RESULT=update-available BRAIN_RESULT=update-available
BOT_OLD=1111111 BOT_NEW=2222222 BRAIN_OLD=3333333 BRAIN_NEW=4444444
FAILURE_STAGE=bot.backup FAILURE_CODE=1 FAILURE_DETAIL="Cannot copy .venv."
set +e
(exit 1)
_on_exit
''', expected=1)
        status = self.status()
        self.assertEqual(status["bot"][:3], ["failed", "1111111", "2222222"])
        self.assertIn("bot.backup (exit 1)", status["bot"][3])
        self.assertEqual(status["brain"][:3], ["failed", "3333333", "4444444"])
        # Коммит не откатывался, поэтому состояние для повтора не меняется.
        self.assertFalse((self.root / "state/bot.state").exists())


if __name__ == "__main__":
    unittest.main()
