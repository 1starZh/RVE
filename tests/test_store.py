import pytest


def test_state_and_reject_prefix_escape(project, tmp_path):
    from env_management.errors import Issue
    from env_management.storage import store

    with store.writer(project):
        state = store.state(project)
        state["prefixes"]["a"] = ".rve/prefixes/a/build"
        store.commit_state(project, state)
    assert store.state(project)["generation"] == 1
    (project / ".rve/prefixes").symlink_to(tmp_path)
    with pytest.raises(Issue):
        store.prefix(project, state, "a")
    state["prefixes"]["b"] = "/usr/bin"
    with pytest.raises(Issue):
        store.prefix(project, state, "b")


def test_writer_rejects_untrusted_link(project, tmp_path):
    from env_management.errors import Issue
    from env_management.storage import store

    (project / ".rve/locks").symlink_to(tmp_path)
    with pytest.raises(Issue), store.writer(project):
        pytest.fail("linked lock directory accepted")
