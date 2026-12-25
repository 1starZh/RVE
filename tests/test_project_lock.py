import json

import pytest


@pytest.mark.parametrize("commit", [True, False])
def test_recover_interrupted_publish(project, commit, monkeypatch):
    from env_management.resolution import project_lock
    from env_management.storage import store

    old = {"active": {}, "generation": 1}
    path = project / "rve-locks/workspace.json"
    store.write_json(path, old)
    new = {"active": {"sim": "new"}, "generation": 2}
    state = store.state(project)
    state["active"]["sim"] = "new"
    original = store.commit_state

    def interrupt(root, state):
        if commit:
            original(root, state)
        raise SystemExit(1)

    monkeypatch.setattr(store, "commit_state", interrupt)
    with pytest.raises(SystemExit):
        project_lock.commit(project, state, new)
    with store.writer(project):
        assert json.loads(path.read_text()) == (new if commit else old)
        assert store.state(project)["active"] == (new if commit else old)["active"]
    assert not (project / ".rve/transaction.json").exists()


def test_fixed_module_bindings_participate_in_lock_references(project):
    from env_management.resolution import project_lock
    from env_management.workspace import manifest

    (project / "rve.toml").write_text(
        'schema=1\n[workspace]\nmain="main"\n[env.main]\npython="3.12"\n'
        '[bindings.modules]\n"pkg.detector"="legacy@v1"\n"pkg.helper"="legacy@v1"\nlocal="main"\n'
    )
    assert project_lock.references(manifest.load(project)) == ["legacy@v1"]


@pytest.mark.parametrize("activated", [True, False])
def test_recover_interrupted_pip_install(project, monkeypatch, activated):
    from env_management.resolution import project_lock
    from env_management.storage import store

    old = "schema = 1\r\n# comment\r\n"
    path = project / "rve.toml"
    path.write_bytes(old.encode())
    state = store.state(project)
    state["active"]["vision"] = "new"
    original = store.commit_state

    def interrupt(root, state):
        if activated:
            original(root, state)
        raise SystemExit(1)

    monkeypatch.setattr(store, "commit_state", interrupt)
    with pytest.raises(SystemExit):
        project_lock.commit_manifest(project, state, "schema = 1\n")
    with store.writer(project):
        assert path.read_bytes() == (b"schema = 1\n" if activated else old.encode())
        assert ("vision" in store.state(project)["active"]) == activated
