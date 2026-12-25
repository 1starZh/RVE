"""Exercise transparent imports in real interpreters with conflicting packages."""

import os
import subprocess
import textwrap

import pytest
from test_session import workspace as workspace  # noqa: PLC0414
from test_shell import terminals as terminals  # noqa: PLC0414


@pytest.fixture
def demo(workspace):
    (workspace / "perception/detector.py").write_text(
        """import os, sample
from pathlib import Path

Path('worker.pid').write_text(str(os.getpid()))
VERSION = sample.VERSION

def identify(value):
    print('worker stdout', flush=True)
    return VERSION, value, os.getpid()

class Detector:
    def __init__(self, offset=0):
        self.count = offset
    def detect(self, image):
        self.count += 1
        return {'version': VERSION, 'count': self.count, 'data': image}
    def compare(self, other):
        return self.count == other.count
"""
    )
    return workspace


def run(root, code, *, args=(), check=True):
    (root / "main.py").write_text(textwrap.dedent(code))
    result = subprocess.run(
        ["rve", "python", *args, "main.py"],
        capture_output=True,
        check=False,
        text=True,
        timeout=15,
    )
    if check:
        assert result.returncode == 0, result.stderr
    return result


def test_normal_import_class_state_and_process_lifetime(demo):
    result = run(
        demo,
        """
        import os, sys, sample
        from pathlib import Path
        assert not Path('worker.pid').exists()
        import perception.detector as module
        from perception.detector import Detector, identify
        assert module.VERSION == 'vision-v1' and sample.VERSION == 'main-v1'
        version, payload, pid = identify({'key': (b'abc', None, 0.25)})
        assert version == 'vision-v1' and payload == {'key': (b'abc', None, 0.25)}
        assert pid != os.getpid() and pid == int(Path('worker.pid').read_text())
        item = Detector(offset=3)
        assert item.detect([1, 2]) == {'count': 4, 'version':'vision-v1','data':[1, 2]}
        item.count = 8
        assert item.compare(Detector(8)) and item.detect([])['count'] == 9
        assert module.identify(1)[2] == pid
        assert 'PYTHONPATH' not in os.environ
        assert sys.argv == ['main.py']
        print('done')
    """,
    )
    assert result.stdout.splitlines() == ["worker stdout", "worker stdout", "done"]
    with pytest.raises(ProcessLookupError):
        os.kill(int((demo / "worker.pid").read_text()), 0)


def test_no_import_no_worker_and_unavailable_never_runs_locally(demo):
    from env_management.storage import store

    state = store.state(demo)
    del state["active"]["vision"]
    store.commit_state(demo, state)
    run(demo, "import sample; assert sample.VERSION == 'main-v1'")
    result = run(demo, "import perception.detector", check=False)
    assert result.returncode != 0 and "vision" in result.stderr
    assert not (demo / "worker.pid").exists()


def test_exact_module_overrides_directory_and_session_is_pinned(demo, terminals):
    (demo / "main.py").write_text("from perception.detector import VERSION; print(VERSION)\n")
    shell = terminals()
    shell.command("rve activate main")
    assert not (demo / "worker.pid").exists()
    with (demo / "rve.toml").open("a") as file:
        file.write('\n[bindings.modules]\n"perception.detector" = "main"\n')
    assert "\nvision-v1\n" in shell.command("python main.py")
    shell.command("rve reload")
    assert "\nmain-v1\n" in shell.command("python main.py")
    shell.command("rve deactivate", "parent$")


def test_worker_exception_has_traceback_and_death_does_not_replay(demo):
    (demo / "perception/fail.py").write_text(
        "import os\ndef fail(): raise ValueError('bad frame')\n"
        "def crash():\n    with open('attempts','a') as f: f.write('1')\n    os._exit(8)\n"
    )
    result = run(
        demo,
        """
        from perception.fail import fail, crash
        try:
            fail()
        except ValueError as e:
            assert 'bad frame' in str(e)
            import traceback
            traceback.print_exc()
        for i in range(2):
            try:
                crash()
            except RuntimeError as e:
                print(e)
            else:
                raise AssertionError('missing disconnect')
    """,
    )
    assert "vision" in result.stderr and "perception/fail.py" in result.stderr
    assert result.stdout.count("vision") >= 2
    assert (demo / "attempts").read_text() == "1"


def test_package_and_same_worker_across_modules(demo):
    (demo / "perception/__init__.py").write_text("from .detector import Detector\n")
    (demo / "perception/other.py").write_text("def read(detector): return detector.count\n")
    run(
        demo,
        """
        from perception import Detector
        from perception.other import read
        d = Detector()
        assert d.detect([])['version'] == 'vision-v1' and read(d) == 1
    """,
    )


def test_module_binding_without_directory(demo):
    path = demo / "rve.toml"
    path.write_text(
        path.read_text().replace(
            '[bindings.directories]\nperception = "vision"',
            '[bindings.modules]\n"perception.detector" = "vision"',
        )
    )
    run(demo, "from perception.detector import VERSION; assert VERSION == 'vision-v1'")


@pytest.mark.parametrize("flag", ["-S", "-Es", "-I"])
def test_flags_disabling_the_hook_never_bypass_bindings(demo, flag):
    result = run(demo, "import perception.detector", args=[flag], check=False)
    assert result.returncode == 2 and "rve run" in result.stderr
    assert not (demo / "worker.pid").exists()


def test_dash_m_uses_selected_interpreter_for_entry(demo):
    result = subprocess.run(
        ["rve", "python", "-m", "perception.check"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "main-v1"


def test_conda_launcher_does_not_consume_the_startup_hook(demo, monkeypatch):
    import json
    import sys
    import venv

    from env_management.backends import conda

    prefix = demo.parent / "external"
    venv.EnvBuilder(symlinks=True).create(prefix)
    (prefix / "conda-meta").mkdir()
    (prefix / "conda-meta/python.json").write_text(
        json.dumps(
            {
                "name": "python",
                "version": ".".join(map(str, sys.version_info[:3])),
                "build": "test",
                "files": [],
            }
        )
    )
    conda.attach(demo, "external", prefix)
    # A Python-based conda launcher processes sitecustomize before running its target.
    launcher = demo.parent / "fake-conda"
    launcher.write_text(f"#!{sys.executable}\nimport os,sys\nos.execvp(sys.argv[5],sys.argv[5:])\n")
    launcher.chmod(0o755)
    monkeypatch.setenv("CONDA_EXE", str(launcher))
    path = demo / "rve.toml"
    path.write_text(path.read_text().replace('env = "main"', 'env = "external"'))
    run(demo, "from perception.detector import VERSION; assert VERSION == 'vision-v1'")


def test_module_state_and_star_imports(demo):
    (demo / "perception/settings.py").write_text("threshold = 3\ndef read(): return threshold\n")
    run(
        demo,
        """
        import perception.settings as settings
        settings.threshold = 42
        assert settings.read() == settings.threshold == 42
        from perception.settings import *
        assert threshold == read() == 42
    """,
    )


def test_remote_package_preserves_imported_module_identity(demo):
    (demo / "perception/__init__.py").write_text("from . import detector\n")
    run(
        demo,
        """
        from perception import detector
        from importlib import import_module
        assert detector is import_module('perception.detector')
        assert detector.VERSION == 'vision-v1'
    """,
    )


def test_worker_is_reaped_if_main_exits_in_middle_of_call(demo):
    import time

    (demo / "perception/blocking.py").write_text(
        "import os, time, signal\n"
        "def block():\n"
        "    os.kill(int(os.environ['PARENT_TEST_PID']), signal.SIGTERM)\n"
        "    time.sleep(12)\n"
    )
    started = time.monotonic()
    result = run(
        demo,
        """
        import os
        os.environ['PARENT_TEST_PID'] = str(os.getpid())
        from perception.blocking import block
        block()
    """,
        check=False,
    )
    assert result.returncode == 143
    assert time.monotonic() - started < 7
