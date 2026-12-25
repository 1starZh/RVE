import errno
import json
import os
import pty
import pwd
import re
import select
import shlex
import signal
import socket
import sys
import termios
import time
import venv

import pytest
from test_session import workspace as workspace  # noqa: PLC0414 - pytest fixture discovery
from test_session import write_config

from env_management.backends import conda
from env_management.storage import store


class Bash:
    def __init__(self, root):
        self.pid, self.fd = pty.fork()
        if self.pid == 0:
            os.chdir(root)
            os.environ["PS1"] = "parent$ "
            os.environ["TERM"] = "xterm-256color"
            os.environ.pop("NO_COLOR", None)
            os.execv("/bin/bash", ["bash", "--noprofile", "--norc", "-i"])
        termios.tcsetwinsize(self.fd, (24, 220))
        self.buffer = b""
        self.prompt = "(main) "

    def send(self, command):
        os.write(self.fd, (command + "\n").encode())

    def wait(self, token, *, raw=False):
        token = token.encode()
        deadline = time.monotonic() + 10
        while token not in self.buffer:
            timeout = deadline - time.monotonic()
            if timeout <= 0 or not select.select([self.fd], [], [], timeout)[0]:
                pytest.fail(f"terminal did not produce {token!r}: {self.buffer!r}")
            try:
                chunk = os.read(self.fd, 65536)
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
                chunk = b""
            if not chunk:
                pytest.fail(f"terminal closed waiting for {token!r}: {self.buffer!r}")
            self.buffer += chunk
        before, self.buffer = self.buffer.split(token, 1)
        output = before.decode(errors="replace").replace("\r", "")
        if raw:
            return output
        return re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", output)

    def command(self, command, prompt=None):
        self.send(command)
        return self.wait(prompt or self.prompt)

    def activate(self, name):
        self.prompt = f"({name}) "
        return self.command(f"rve activate {name}")

    def close(self):
        os.close(self.fd)
        try:
            os.kill(self.pid, signal.SIGHUP)
        except ProcessLookupError:
            pass
        os.waitpid(self.pid, 0)


@pytest.fixture
def terminals(workspace):
    opened = []

    def enter():
        terminal = Bash(workspace)
        opened.append(terminal)
        terminal.wait("parent$")
        return terminal

    yield enter
    for terminal in opened:
        terminal.close()


@pytest.mark.parametrize("mode", ["color", "dumb", "no_color"])
def test_prompt_shows_one_environment_and_live_bash_path(workspace, terminals, mode):
    shell = terminals()
    if mode == "dumb":
        shell.command("export TERM=dumb", "parent$")
    elif mode == "no_color":
        shell.command("export NO_COLOR=1", "parent$")
    user = pwd.getpwuid(os.getuid()).pw_name
    host = socket.gethostname().split(".")[0]
    suffix = "# " if os.geteuid() == 0 else "$ "
    shell.send("rve activate main")
    for path in (str(workspace), "~"):
        prompt = shell.wait(suffix, raw=True)
        if mode == "color":
            expected = f"(main) \x1b[01;32m{user}@{host}\x1b[00m:\x1b[01;34m{path}\x1b[00m"
        else:
            expected = f"(main) {user}@{host}:{path}"
        assert prompt.count("(main) ") == 1
        assert prompt.endswith(expected)
        if path != "~":
            shell.send("cd ~")
    shell.command("rve deactivate", "parent$")


def test_activation_keeps_parent_state_and_routes_nested_python(workspace, terminals):
    shell = terminals()
    state = 'printf "state=%s:%s:%s\\n" "$PWD" "$PATH" "${CONDA_PREFIX-}"'
    shell.command("export CONDA_PREFIX=/fake-prior-conda", "parent$")
    before = shell.command(state, "parent$").split("state=")[-1].strip()
    assert "(main) " not in before
    shell.command("rve activate main")
    assert "\nmain-v1\n" in shell.command("python main.py")
    assert "\nvision-v1\n" in shell.command("python3 perception/check.py")

    (workspace / "nested.py").write_text(
        "import os, subprocess, sys, sample\n"
        "print('import=' + sample.VERSION, flush=True)\n"
        "subprocess.run(['python', 'perception/check.py'], check=True)\n"
        "subprocess.run([sys.executable, 'perception/check.py'], check=True)\n"
        "assert 'CONDA_PREFIX' not in os.environ\n"
    )
    nested = shell.command("python nested.py")
    assert "\nimport=main-v1\nvision-v1\nmain-v1\n" in nested
    bypassed = shell.command("rve run main -- python nested.py")
    assert "\nimport=main-v1\nmain-v1\nmain-v1\n" in bypassed
    assert "missing" in shell.command("pip install --env missing anything")
    assert "status=13" in shell.command("python -c 'raise SystemExit(13)'; echo status=$?")
    shell.command("cd perception")
    shell.command("rve deactivate", "parent$")
    assert shell.command(state, "parent$").split("state=")[-1].strip() == before


def test_reload_switches_only_this_shell_and_future_processes(workspace, terminals):
    first, other = terminals(), terminals()
    first.command("rve activate main")
    other.command("rve activate main")
    original_state = store.state(workspace)
    waiting = workspace / "wait.py"
    waiting.write_text(
        "from pathlib import Path\n"
        "import subprocess, time\n"
        "Path('started').touch()\n"
        "while not Path('go').exists(): time.sleep(.01)\n"
        "subprocess.run(['python', 'perception/check.py'], check=True)\n"
    )
    first.command("python wait.py > before.out &")
    deadline = time.monotonic() + 5
    while not (workspace / "started").exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert (workspace / "started").exists()

    write_config(workspace, vision="main")
    assert "\nvision-v1\n" in first.command("python perception/check.py")
    first.command("rve reload")
    assert "\nmain-v1\n" in first.command("python perception/check.py")
    assert "\nvision-v1\n" in other.command("python perception/check.py")
    (workspace / "go").touch()
    first.command("wait")
    assert (workspace / "before.out").read_text().strip() == "vision-v1"

    write_config(workspace, main="vision")
    assert "main" in first.command("rve reload")
    assert "\nmain-v1\n" in first.command("python perception/check.py")
    assert store.state(workspace) == original_state


def test_interrupt_reaches_the_selected_process(workspace, terminals):
    shell = terminals()
    shell.command("rve activate main")
    script = workspace / "interrupt.py"
    script.write_text(
        "import signal, time\n"
        "def interrupt(*args):\n"
        "    print('SIGNAL_SEEN', flush=True)\n"
        "    raise SystemExit(23)\n"
        "signal.signal(signal.SIGINT, interrupt)\n"
        "print('WAITING_FOR_SIGNAL', flush=True)\n"
        "time.sleep(30)\n"
    )
    shell.send(f"python {shlex.quote(str(script))}; echo status=$?")
    shell.wait("WAITING_FOR_SIGNAL")
    os.write(shell.fd, b"\x03")
    output = shell.wait("(main) ")
    assert "SIGNAL_SEEN" in output
    assert "status=23" in output


def test_failed_activation_leaves_parent_in_place(workspace, terminals):
    state = store.state(workspace)
    del state["active"]["main"]
    store.commit_state(workspace, state)
    shell = terminals()
    output = shell.command("rve activate main; printf 'status=%s\\n' $?", "parent$")
    assert "status=4" in output
    assert "(main) " not in output
    assert "\nclean\n" in shell.command('test -z "${RVE_SESSION_ID-}" && echo clean', "parent$")
    assert not (workspace / ".rve/sessions").exists()


def test_activation_can_report_an_unbuilt_child_without_using_main_as_fallback(
    workspace, terminals
):
    state = store.state(workspace)
    del state["active"]["vision"]
    store.commit_state(workspace, state)
    shell = terminals()
    assert "尚未就绪：vision" in shell.command("rve activate main")
    assert "status=4" in shell.command("rve activate vision; echo status=$?")
    assert "\nmain-v1\n" in shell.command("python main.py")
    output = shell.command("python perception/check.py; echo status=$?")
    assert "status=4" in output
    assert "-v1" not in output


def test_external_target_activates_only_its_child_and_requires_refresh(
    workspace, terminals, monkeypatch
):
    prefix = workspace.parent / "fake Conda prefix"
    venv.EnvBuilder(symlinks=True).create(prefix)
    records = prefix / "conda-meta"
    records.mkdir()
    meta = records / "python.json"

    def version(build):
        meta.write_text(
            json.dumps(
                {
                    "name": "python",
                    "version": ".".join(map(str, sys.version_info[:3])),
                    "build": build,
                    "files": [],
                }
            )
        )

    version("test-0")
    conda.attach(workspace, "external", prefix)
    config = workspace / "rve.toml"
    config.write_text(
        config.read_text()
        .replace('perception = "vision"', 'perception = "external"')
        .replace('env = "vision"', 'env = "external"')
    )

    fake = workspace.parent / "fake-conda"
    fake.write_text(
        '#!/bin/sh\n[ "$1 $2 $3" = "run --no-capture-output -p" ] || exit 31\n'
        'export CONDA_PREFIX="$4" PATH="$4/bin:$PATH" LD_LIBRARY_PATH=/fake-runtime-library\n'
        'shift 4\nexec "$@"\n'
    )
    fake.chmod(0o755)
    previous = workspace.parent / "prior Conda"
    (previous / "bin").mkdir(parents=True)
    monkeypatch.setenv("PATH", f"{previous / 'bin'}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("CONDA_PREFIX", str(previous))
    monkeypatch.setenv("CONDA_EXE", str(fake))
    monkeypatch.setenv("PROJECT_VALUE", "carried")
    (workspace / "perception/check.py").write_text(
        "import os, subprocess\n"
        "print('external=' + os.environ['CONDA_PREFIX'], flush=True)\n"
        "assert os.environ['LD_LIBRARY_PATH'] == '/fake-runtime-library'\n"
        "subprocess.run(['python', 'main.py'], check=True)\n"
    )
    (workspace / "main.py").write_text(
        "import os, sample\n"
        "assert 'CONDA_PREFIX' not in os.environ\n"
        "assert 'LD_LIBRARY_PATH' not in os.environ\n"
        f"assert {str(previous / 'bin')!r} not in os.environ['PATH'].split(os.pathsep)\n"
        "print(sample.VERSION + ':' + os.environ['PROJECT_VALUE'])\n"
    )
    (workspace / "invoke.py").write_text(
        "import subprocess\nsubprocess.run(['python3', 'perception/check.py'], check=True)\n"
    )

    shell = terminals()
    shell.command("rve activate main")
    assert "main-v1:carried" in shell.command("python invoke.py")
    assert f"external={prefix}" in shell.command("python perception/check.py")
    assert f"shell={previous}" in shell.command('printf "shell=%s\\n" "$CONDA_PREFIX"')

    version("test-1")
    output = shell.command("python perception/check.py; echo status=$?")
    assert "status=5" in output
    assert "rve refresh external" in output
    parent = terminals()
    direct = parent.command("rve python perception/check.py; echo status=$?", "parent$")
    assert "status=5" in direct
    assert "rve refresh external" in direct
    assert "status=5" in shell.command("rve reload; echo status=$?")
    shell.command("rve refresh external")
    assert "status=5" in shell.command("python perception/check.py; echo status=$?")
    shell.command("rve reload")
    assert "main-v1:carried" in shell.command("python perception/check.py")
    write_config(workspace)
    assert f"external={prefix}" in shell.command("python perception/check.py")


def test_switch_changes_default_python_in_place_and_preserves_entry_bindings(workspace, terminals):
    (workspace / "plain.py").write_text("import sample; print(sample.VERSION)\n")
    shell = terminals()
    shell.activate("main")
    shell.command("saved_pid=$$; saved_session=$RVE_SESSION_ID")
    shell.command("cd perception")
    assert "\nmain-v1\n" in shell.command("python -c 'import sample; print(sample.VERSION)'")
    assert "\nvision-v1\n" in shell.command("python check.py")
    shell.activate("vision")
    assert "same-shell" in shell.command(
        'test "$saved_pid" = "$$" && test "$saved_session" = "$RVE_SESSION_ID" && printf "same-%s\\n" shell'
    )
    shell.command("cd ..")
    assert "\nvision-v1\n" in shell.command("python plain.py")
    assert "\nmain-v1\n" in shell.command("python main.py")
    assert "status=2" in shell.command("rve activate missing; echo status=$?")
    assert "\nvision-v1\n" in shell.command("python -c 'import sample; print(sample.VERSION)'")
    shell.activate("main")
    assert "\nmain-v1\n" in shell.command("python plain.py")
    shell.command("rve deactivate", "parent$")


def test_direct_child_activation_survives_reload_and_is_terminal_local(workspace, terminals):
    one, two = terminals(), terminals()
    one.activate("vision")
    two.activate("main")
    assert "status=0" in one.command("rve reload; echo status=$?")
    command = "python -c 'import sample; print(sample.VERSION)'"
    assert "\nvision-v1\n" in one.command(command)
    assert "\nmain-v1\n" in two.command(command)
    one.command("rve deactivate", "parent$")
    two.command("rve deactivate", "parent$")
