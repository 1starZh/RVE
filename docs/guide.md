# RVE user guide

[Project home](../README.md) · [简体中文](guide.zh-CN.md)

RVE manages a set of Python environments for one project. Declare shared dependencies and entry points in `rve.toml`. Each environment gets its own interpreter prefix and independently resolved packages. You can run a simulator, a detector and a controller from one Bash session.

## Install and verify

RVE supports Linux x86_64 with glibc and Bash. From a trusted source checkout, run these commands in Bash.

```bash
source ./install.sh
rve --version
```

The installer uses `curl` to download and verify its own Python and tools. You need network access for a source installation. For an offline installation, verify and unpack the complete release bundle and run the same commands there. Project interpreters and packages are separate downloads.

The installer places `rve` in `~/.local/bin` and adds PATH and completion settings to `~/.bashrc`. To manage your own shell configuration, use `bash install.sh --no-modify-path` and invoke `~/.local/bin/rve` directly or add its directory to PATH. To enable completion in the current Bash after adding it to PATH, run `eval "$(rve completion bash)"`.

If installation reports a command conflict, check `type -a rve`. If the repository's development virtual environment is active, run `deactivate` and retry. The installer leaves third-party commands in place.

## Verify routing with the sample project

Start at the repository root. The [quickstart configuration](../examples/quickstart/rve.toml) uses Python 3.12 and has no third-party project dependencies.

```bash
cd examples/quickstart
rve sync
rve tree
rve activate robot
```

The first activation opens a Bash subshell. Run the following commands at the new prompt.

```bash
python main.py
python simulation/run.py
python perception/detect.py
rve which -- python perception/detect.py
python import_demo.py
rve deactivate
```

| Command | Expected result |
| --- | --- |
| `python main.py` | The prefix contains `prefixes/robot/`, the active environment. |
| `python simulation/run.py` | The `simulate` target selects `prefixes/sim/`. |
| `python perception/detect.py` | The directory binding selects `prefixes/vision/`. |
| `rve which -- python perception/detect.py` | RVE explains the selection without running the script. |
| `python import_demo.py` | The caller runs in `robot`. The detector reports `vision` and frame numbers 1 and 2. |

Use `rve activate vision` inside an active session to switch environments in the same shell. `rve deactivate` returns to the original shell. For noninteractive jobs, skip activation and use one of these commands from the sample directory.

```bash
rve python main.py
rve target simulate -- --seed 17
rve run vision -- python -V
```

## Set up your own project

Start in a project directory without an existing `rve.toml`. These commands use PyPI by default.

```bash
rve init --main robot --python 3.12
rve add robot 'numpy==1.26.4'
rve create sim --extends robot
rve add sim 'mujoco==3.3.7'
rve create vision --extends robot --python 3.11
rve override vision 'numpy==2.2.6'
```

A child inherits the Python version, direct dependency declarations and exclusions. It can change Python, add dependencies, override inherited constraints or exclude packages. Each environment has at most one parent. You can have multiple roots and multiple levels of children.

Append the following tables to `rve.toml`, adapting the paths and module names to your project. Paths are relative to the project root.

```toml
[target.detect]
module = "perception.detect"
env = "vision"

[target.calibrate]
script = "perception/calibrate.py"
env = "robot"

[bindings.directories]
simulation = "sim"
perception = "vision"
```

```bash
rve tree
rve why vision numpy
rve sync
rve list
rve activate robot
```

### How RVE chooses an interpreter

1. An explicit environment in `rve run` or a named `rve target` takes priority.
2. An exact script or `python -m` target wins over directory rules.
3. For a script, the longest matching directory wins.
4. Unmatched commands in a session use the active environment. An unmatched child script launched by a routed process stays in the caller's environment. Outside a session, `rve python` uses the project main environment as the fallback. For non-script invocations it can match the current directory first.

Here, `python perception/calibrate.py` runs in `robot`, while `python perception/detect.py` runs in `vision`. Neither command changes the active shell or its pip destination. A match to an unavailable environment raises an error.

In an activated shell, `python` and `python3` participate in routing. Interactive Python, `python -c`, `python -` and unmatched `python -m` use the active environment. An absolute interpreter path or `sys.executable` keeps that interpreter.

### Choose a local Python or package source

RVE checks explicit local paths, matching interpreters on PATH and uv-managed installations. If necessary, `init`, `create`, ordinary `sync` and package installation can download a missing Python through uv. Queries, execution and `sync --locked` never download Python. An invalid explicit path causes an error.

Put machine-specific settings in `.rve/local.toml`. Replace the example paths and omit any sections you do not need. Without a source section, RVE uses PyPI.

```toml
[python]
"3.11" = "/path/to/python3.11"
"3.12" = "/path/to/python3.12"

[source]
id = "lab"
kind = "wheelhouse"
location = "wheelhouse"
```

## Manage dependencies

In an active shell, `pip`, `pip3` and `python -m pip` support `install`, `uninstall`, `list`, `show`, `freeze` and `check`. They use the active environment even after you change directories. Use `--env` to select a different environment for one command. Outside an active shell, `rve pip` defaults to `workspace.main`. Attached Conda environments and fixed revisions support queries only.

### Preview an installation

```bash
rve pip install --env vision --dry-run 'numpy==2.2.6'
rve pip install --dry-run -r requirements.txt --json
```

Review affected descendants, version changes and automatic overrides. For a `BLOCKED` entry, run `rve why NAME PACKAGE` on the affected environment. Remove `--dry-run` to resolve again and install.

Preview may query the index and update the uv cache. It leaves declarations, installed prefixes, project locks and session bindings unchanged and skips Python downloads. Local wheels work in previews. Git and editable inputs require running build code and are rejected during preview.

### Try a child override

This optional exercise changes the quickstart project and downloads wheels from PyPI. Start outside an active session in `examples/quickstart`.

```bash
rve activate robot
pip install colorama==0.4.5
pip install --env vision colorama==0.4.6
pip show colorama                 # 0.4.5 in robot
rve activate vision
pip show colorama                 # 0.4.6 in vision
rve why vision colorama
rve deactivate
```

RVE records the parent requirement in `add` and the child's difference in `override`. Matching the parent's declaration again removes a redundant override. A bare package name preserves an existing constraint.

RVE uses uv to resolve dependencies and pip to download missing wheels and install verified artifacts into a fresh prefix. It can adjust conflicting inherited constraints in the target while preserving local constraints and third-party requirements. Parent changes also check children that follow the parent. Branches pinned to a revision stay fixed. A failed resolution leaves the previous configuration and active revision usable.

After a successful installation, start a new process in the current terminal. Run `rve reload` in other active terminals to pick up the change. Run `rve sync` before sharing a project lock.

### Common pip operations

These are independent examples for an activated managed environment. Use `rve pip install --help` for the supported options.

| Task | Example |
| --- | --- |
| Install multiple packages | `pip install numpy pillow` |
| Read one requirement per line, with optional extras and constraints | `pip install -r requirements.txt` |
| Replace a previous constraint while keeping an upper bound | `pip install -U 'numpy<3'` |
| Choose an index for this command | `pip install -i https://pypi.org/simple pillow` |
| Install a local wheel | `pip install ./dist/camera_sdk-1.0-py3-none-any.whl` |
| Install editable source with extras | `pip install -e '.[dev]'` |
| Build from a local Git repository | `pip install "git+file://$PWD"` |
| Uninstall without prompting | `pip uninstall -y numpy` |

Uninstalling an inherited dependency writes an `exclude` entry even if you previously overrode it. RVE stops if another package still requires it. To resume inheritance in `vision`, run `rve unset vision numpy`, then `rve sync` and `rve reload` in your active session.

Index packages require compatible wheels. Local wheel and Git installs record the wheel filename and SHA-256 under `env.NAME.direct`. Git accepts `git+https://` and `git+file://` with an optional `@COMMIT`. Reinstall the Git URL to fetch changed source. Share the exported wheels with other machines.

Only build trusted sources. Editable installs require a PEP 660 backend. New processes see source edits. Reinstall after moving the workspace or changing dependencies or build settings. Historical revisions do not preserve editable source, and editable projects cannot be exported as standalone offline bundles.

## Import project code across environments

The [quickstart caller](../examples/quickstart/import_demo.py) imports a detector through the `perception` directory binding.

```python
from perception.detector import Detector

detector = Detector()
result = detector.detect([1, 3, 5])
```

To bind just one import, add an exact module rule. This takes precedence over directory bindings for imports. Script and `python -m` launches still follow entry-point rules.

```toml
[bindings.modules]
"perception.detector" = "vision"
```

Only discoverable pure Python project modules participate. The first cross-environment import starts a worker. Modules in the same target environment share one worker per calling process. Functions, constructors, ordinary methods and attribute access run there. Normal process exit stops the worker. Communication failures are not retried.

- Basic values, bytes, lists, tuples, dictionaries and numeric or Boolean NumPy arrays and scalars are copied across processes. NumPy must be available on both sides for array transfers. Each message is limited to 64 MiB.
- Custom objects stay in their owning process. Arbitrary special methods, callbacks, generators, shared GPU tensors and cross-environment import cycles are unsupported.
- Python flags `-I`, `-E` and `-S` disable the import hook. For single-environment execution, use `rve run NAME -- python ...`.

With RVE and Python 3 on PATH, run `python3 examples/robot_lab/demo.py` from the repository root. The [robot lab demo](../examples/robot_lab/README.md) runs two incompatible simulator versions from one controller and checks an offline rebuild using temporary local packages.

## Manage revisions and share a project

| Task | Command |
| --- | --- |
| Compare two environments | `rve diff robot vision` |
| Tag the current revision | `rve snapshot vision baseline` |
| Preview an upgrade across a branch | `rve plan robot --tree --upgrade numpy` |
| Apply the reviewed plan using its ID | `rve apply PLAN_ID` |
| Inspect local history | `rve history vision` |
| Rebuild a missing or damaged prefix | `rve restore vision@baseline` |
| Switch the local environment back | `rve rollback vision@baseline` |
| Refresh an existing shell session | `rve reload` |

`plan --upgrade` respects declared constraints. Change an exact pin first if you need a different version. If a batch fails to build or pass import checks, the previous combination remains available. Applying a partial update or rolling back locally leaves the team lock unchanged. The [grasp example](../examples/grasp/README.md) demonstrates a dependency conflict and a pinned parent using local wheels.

### Reproduce a locked installation

Maintainers run `rve sync` and commit `rve.toml` and `rve-locks/`. Keep `.rve/` local. On a matching platform with matching Python builds, run the following in the receiving checkout.

```bash
rve doctor
rve sync --locked
rve activate robot
```

A locked sync can still download locked artifacts. For an offline transfer, the maintainer runs `rve cache export --locked DIR` and sends the entire exported directory with the project files. The recipient runs `rve sync --locked --offline --wheelhouse DIR` using the received directory. Missing artifacts, hash mismatches or an incompatible platform prevent the switch.

### Rename a managed environment

```bash
rve rename vision perception
rve tree
rve sync
```

Rename updates the main environment, floating parent references, targets and bindings in `rve.toml`. Scripts, directories and module names stay in place. Pinned references such as `vision@baseline` and the old history retain the original name.

Review the sync preview because unpinned packages may resolve again. Existing shells keep their snapshots. If you renamed the main or active environment, deactivate and activate again using the new name. Preview obsolete installations with `rve clean`.

## Inspect storage and reclaim space

```bash
rve storage
rve tree --links
rve cache info
rve clean
rve clean --keep 1
rve clean --keep 1 --cache
```

All cleanup commands above are previews. `--keep 1` retains one additional recent historical installation per environment. After reviewing the list, append `--yes` to the chosen command. RVE recalculates the selection before deleting files. Both `storage` and `clean` support `--json`.

- Current and pending revisions, snapshots, team locks, pinned references, required parent revisions and prefixes held by sessions are protected. Cleanup preserves the manifest, lock files and history. Use `rve restore NAME@REVISION` to rebuild a removed prefix.
- Cleanup pauses while RVE-launched programs are running. Close old sessions to release their prefixes. Stop programs launched directly by absolute interpreter path before cleanup because RVE may not detect them.
- By default, downloads are retained. `--cache` also clears the project's uv cache and releases unused wheel references. Wheels needed by other projects, artifacts with uncertain ownership and directly locked local, Git or editable artifacts remain protected. Export required artifacts before going offline.
- RVE reuses wheels by SHA-256. Installed prefixes remain independent and may share identical data blocks on supported filesystems. Storage totals count allocated blocks, deduplicate hard links and skip symlink targets. Shared blocks may be counted more than once, so reclaimed space is an estimate.

## Attach existing Conda environments

Start in a separate empty project and replace both paths with actual Conda prefixes.

```bash
rve init --empty
rve attach robot --conda /path/to/robot --main
rve attach vision --conda /path/to/vision
rve inspect vision
```

Add `perception = "vision"` under `[bindings.directories]` in `rve.toml`, then run `rve activate robot`. RVE treats attached prefixes as read-only. Programs you launch still have their normal permissions. Attach the local prefixes again on another machine.

After external changes, review `rve inspect vision`, accept the new inventory with `rve refresh vision` and run `rve reload` in the active session.

To derive a managed child, use `rve create trial --extends vision --select PACKAGE`. Only pip distributions with verifiable provenance, unambiguous ownership and matching wheels qualify. Prepare native Conda packages, drivers, models and datasets separately.

## Troubleshooting

| Symptom | First checks |
| --- | --- |
| Unexpected interpreter | Run `rve which -- python path/to/script.py` and inspect the matched target or directory. |
| A shell still sees old packages or bindings | Run `rve status`, then `rve reload`. Restart any long-running Python process that needs the changes. |
| A dependency is missing or conflicts | Run `rve status vision` for direct declarations, `rve why vision PACKAGE` for the source of a constraint and `rve check vision` for installed packages and imports. |
| A locked rebuild fails | Run `rve doctor` and `rve cache verify`. Check the interpreter build and platform, then supply any missing exact wheels. |
| A cleanup preview retains an old prefix | Check open sessions, snapshots, pinned parents and the team lock. Older sessions without liveness information may still protect prefixes. |

Use `rve status --json` for scripts. Status compares local records and interpreter availability with the project lock. Use `rve check NAME` when you need to verify the installation itself.
