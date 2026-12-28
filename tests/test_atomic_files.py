import asyncio
import os
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from app.api import files
from app.models.schemas import FileAppend, FileContent
from app.services import git_manager as git_module
from app.services.file_manager import FileManager, FileConflictError, revision


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_PATH", str(tmp_path))
    monkeypatch.setenv("MAX_BACKUPS", "100")
    monkeypatch.setenv("IGNORE_DIRS", "skip")
    git = git_module.GitManager()
    monkeypatch.setattr(git_module, "git_manager", git)
    manager = FileManager()
    monkeypatch.setattr(files, "file_manager", manager)
    yield manager, git
    git.repo.close()


@pytest.mark.asyncio
async def test_parallel_append_and_validation(store, tmp_path):
    manager, git = store
    git._sync_config_to_shadow = Mock(side_effect=AssertionError("unexpected sync"))
    await asyncio.gather(*(manager.append_file("a.txt", str(i)) for i in range(40)))
    lines = (tmp_path / "a.txt").read_text().splitlines()
    assert sorted(map(int, lines)) == list(range(40))
    data = FileAppend(path="automations.yaml", content="- id: same")
    outcomes = await asyncio.gather(files.append_to_file(data), files.append_to_file(data),
                                    return_exceptions=True)
    assert sorted(getattr(r, "status_code", 200) for r in outcomes) == [200, 400]
    assert (tmp_path / data.path).read_text() == data.content
    git._sync_config_to_shadow.assert_not_called()


@pytest.mark.asyncio
async def test_revision_prevents_lost_update(store, tmp_path):
    manager, _ = store
    await manager.write_file("a.yaml", "a: 1", expected_revision="missing")
    token = (await files.read_file("a.yaml"))["revision"]
    results = await asyncio.gather(*(
        files.write_file(FileContent(path="a.yaml", content=f"a: {i}", expected_revision=token))
        for i in range(2, 10)), return_exceptions=True)
    assert sum(isinstance(r, HTTPException) and r.status_code == 409 for r in results) == 7
    assert sum(getattr(r, "success", False) for r in results) == 1
    with pytest.raises(FileConflictError):
        await manager.write_file("a.yaml", "", expected_revision="missing")
    with pytest.raises(HTTPException):
        await files.write_file(FileContent(path="a.yaml", content="a: ["))
    assert (tmp_path / "a.yaml").read_text().startswith("a: ")


@pytest.mark.asyncio
async def test_failure_preserves_original_and_cleans_temp(store, tmp_path, monkeypatch):
    manager, _ = store
    path = tmp_path / "a.yaml"
    path.write_text("original")
    path.chmod(0o640)
    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", Mock(side_effect=OSError("disk error")))
        with pytest.raises(OSError):
            await manager.write_file("a.yaml", "broken")
    assert path.read_text() == "original"
    assert not list(tmp_path.glob(".ha-write-*"))
    (tmp_path / "alias.yaml").symlink_to(path)
    await manager.write_file("alias.yaml", "updated")
    assert (tmp_path / "alias.yaml").is_symlink()
    assert path.read_text() == "updated"
    assert path.stat().st_mode & 0o777 == 0o640


@pytest.mark.asyncio
async def test_incremental_commit_and_delete(store, tmp_path):
    manager, git = store
    git.git_versioning_auto = True
    git._sync_config_to_shadow = Mock(wraps=git._sync_config_to_shadow)
    path = tmp_path / "a[1].yaml"
    path.write_text("old")
    other = tmp_path / "other.yaml"
    other.write_text("original")
    result = await manager.write_file(path.name, "one")
    assert result["backup"] and result["commit"], result
    assert git._sync_config_to_shadow.call_count == 1
    assert git.repo.git.show("HEAD~1:" + path.name) == "old"
    other.write_text("external")
    path.write_text("user edit")
    result = await manager.write_file(path.name, "two")
    assert result["backup"] and result["commit"], result
    assert git.repo.git.show("HEAD~1:" + path.name) == "user edit"
    assert git.repo.git.show("HEAD:other.yaml") == "original"
    assert (await manager.write_file(path.name, "two"))["commit"] is None
    assert (await manager.append_file(path.name, "more"))["commit"]
    assert git.repo.git.show("HEAD:" + path.name) == "two\nmore"
    for name in ["skip/file.yaml", ".storage/test", "www/a.txt", "node_modules/test"]:
        assert (await manager.write_file(name, "ignored"))["commit"] is None
    assert (await manager.delete_file(path.name))["commit"]
    assert path.name not in git.repo.git.ls_files()
    assert git._sync_config_to_shadow.call_count == 1
    await git.commit_changes("snapshot", force=True)
    assert git.repo.git.show("HEAD:other.yaml") == "external"


@pytest.mark.asyncio
async def test_checkpoint_and_pending_changes(store, tmp_path):
    manager, git = store
    git.git_versioning_auto = True
    (tmp_path / "base.yaml").write_text("base")
    await git.create_checkpoint("test")
    (tmp_path / "unrelated.yaml").write_text("pending")
    await git.get_pending_changes()
    result = await manager.write_file("nested/new.yaml", "created")
    assert result["commit"] and not result["backup"]
    assert "unrelated.yaml" not in git.repo.git.ls_files()
    await git.end_checkpoint()
    assert git.repo.git.show("HEAD:unrelated.yaml") == "pending"


@pytest.mark.asyncio
async def test_parallel_helpers_and_single_include(store, tmp_path, monkeypatch):
    from app.api import helpers
    from app.models.schemas import HelperCreate
    from unittest.mock import AsyncMock
    import yaml

    manager, _ = store
    monkeypatch.setattr(helpers, "file_manager", manager)
    monkeypatch.setattr(helpers, "get_ws_client", AsyncMock(return_value=AsyncMock()))
    config = tmp_path / "configuration.yaml"
    config.write_text("default_config:\n")
    await asyncio.gather(*(helpers.create_helper(HelperCreate(
        type="input_boolean", config={"name": "Night"})) for _ in range(5)))
    assert len(yaml.safe_load((tmp_path / "input_boolean.yaml").read_text())) == 5
    assert config.read_text().count("input_boolean: !include input_boolean.yaml") == 1


@pytest.mark.asyncio
async def test_export_preserves_config_and_excludes_other_changes(store, tmp_path):
    _, git = store
    git.git_versioning_auto = True
    (tmp_path / "configuration.yaml").write_text("test")
    directory = git.shadow_root / "export" / "scripts"
    target = directory / "a.yaml"
    await git.save_export(directory, {target: "a: 1"}, "initial export")
    assert git.repo.git.show("HEAD:configuration.yaml") == "test"
    (git.shadow_root / "unrelated").write_text("other")
    await git.save_export(directory, {target: "a: 2"}, "second export")
    assert git.repo.git.show("HEAD:export/scripts/a.yaml") == "a: 2"
    assert "unrelated" not in git.repo.git.ls_files()


@pytest.mark.asyncio
async def test_concurrent_writes_without_revision_do_not_clobber(store, tmp_path):
    manager, _ = store
    outcomes = await asyncio.gather(*(manager.write_file("a.yaml", f"a: {i}")
                                      for i in range(5)), return_exceptions=True)
    assert sum(isinstance(r, FileConflictError) for r in outcomes) == 4
    assert sum(isinstance(r, dict) for r in outcomes) == 1


def test_conditional_route_requires_revision(store):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    app = FastAPI()
    app.include_router(files.router)
    body = {"path": "a.yaml", "content": "ok: true"}
    with TestClient(app) as client:
        assert client.post("/write_if_current", json=body).status_code == 422
        body["expected_revision"] = "missing"
        assert client.post("/write_if_current", json=body).status_code == 200
        assert client.post("/write_if_current", json=body).status_code == 409
        assert client.get("/read?path=a.yaml").json()["revision"] == revision(body["content"])


@pytest.mark.asyncio
async def test_commit_failure_reports_applied_append(store, tmp_path, monkeypatch):
    manager, git = store
    git.git_versioning_auto = True
    monkeypatch.setattr(git, "_commit_snapshot", Mock(side_effect=OSError("Git unavailable")))
    result = await manager.append_file("a.yaml", "a: 1")
    assert result["warning"] and result["commit"] is None
    assert (tmp_path / "a.yaml").read_text() == "a: 1"
    with pytest.raises(OSError):
        await manager.write_file("a.yaml", "a: 2")
    assert (tmp_path / "a.yaml").read_text() == "a: 1"


@pytest.mark.asyncio
async def test_rollback_restores_complete_files_and_permissions(store, tmp_path):
    manager, git = store
    git.git_versioning_auto = True
    initial = await manager.write_file("config.yaml", "a: 1\r\n")
    assert revision(await manager.read_file("config.yaml")) == initial["revision"]
    path = tmp_path / "config.yaml"
    path.chmod(0o640)
    await manager.write_file("config.yaml", "a: 2")
    await manager.write_file("new.yaml", "b: 2")
    await git.rollback(initial["commit"])
    assert path.read_bytes() == b"a: 1\r\n"
    assert path.stat().st_mode & 0o777 == 0o640
    assert not (tmp_path / "new.yaml").exists()
    assert not list(tmp_path.glob(".ha-write-*"))


@pytest.mark.asyncio
async def test_baseline_copy_failure_blocks_overwrite(store, tmp_path, monkeypatch):
    manager, git = store
    git.git_versioning_auto = True
    path = tmp_path / "configuration.yaml"
    path.write_text("old")
    monkeypatch.setattr(git_module.shutil, "copy2", Mock(side_effect=OSError("disk full")))
    with pytest.raises(OSError, match="disk full"):
        await manager.write_file(path.name, "new")
    assert path.read_text() == "old"
    assert not git.repo.head.is_valid()


@pytest.mark.asyncio
async def test_commits_after_history_cleanup_keep_local_identity(store, monkeypatch):
    manager, git = store
    git.git_versioning_auto = True
    git.max_backups = 11
    monkeypatch.setattr(git, "_check_git_filter_repo_available", lambda: False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_COUNT", "1")
    monkeypatch.setenv("GIT_CONFIG_KEY_0", "user.useConfigOnly")
    monkeypatch.setenv("GIT_CONFIG_VALUE_0", "true")
    for role in ("AUTHOR", "COMMITTER"):
        for field in ("NAME", "EMAIL"):
            monkeypatch.delenv(f"GIT_{role}_{field}", raising=False)
    with git.repo.config_writer() as config:
        config.set_value("user", "name", "House Backup")
        config.set_value("user", "email", "backup@example.org")
    for i in range(11):
        result = await manager.write_file("configuration.yaml", f"v: {i}")
        assert result["commit"], result
    assert git.repo.git.rev_parse("--is-shallow-repository") == "true"
    assert git.repo.git.rev_list("--count", "HEAD") == "10"
    git.max_backups = 30
    result = await manager.write_file("configuration.yaml", "v: 11")
    assert result["commit"], result
    assert git.repo.git.show("HEAD:configuration.yaml") == "v: 11"
    assert git.repo.head.commit.author.name == "House Backup"
    assert git.repo.head.commit.author.email == "backup@example.org"


def test_reopen_repairs_identity_missing_after_older_cleanup(store):
    _, git = store
    with git.repo.config_writer() as config:
        config.remove_section("user")
    reopened = git_module.GitManager()
    try:
        assert reopened.repo.git.config("--local", "user.name") == "HA Vibecode Agent"
        assert reopened.repo.git.config("--local", "user.email") == "agent@homeassistant.local"
    finally:
        reopened.repo.close()
