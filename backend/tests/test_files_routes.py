import sys
import os
from types import SimpleNamespace

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

import backend.api.routes.files as files_routes
from backend.api.errors import install_error_handlers


def _client() -> TestClient:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(files_routes.router, prefix="/api/v1")
    return TestClient(app)


def _project_client(project_roots):
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(files_routes.router, prefix="/api/v1")
    config_manager = SimpleNamespace(data={"projects": {root: {} for root in project_roots}})

    async def override_get_config_manager():
        return config_manager

    app.dependency_overrides[files_routes.get_config_manager] = override_get_config_manager
    return TestClient(app)


def _make_file(tmp_path, name: str):
    target = tmp_path / name
    target.write_text("hello", encoding="utf-8")
    return target


def test_open_file_uses_startfile_on_windows(monkeypatch, tmp_path):
    target = _make_file(tmp_path, "notes.md")
    opened: list[str] = []

    def fake_startfile(path: str) -> None:
        opened.append(path)

    monkeypatch.setattr(files_routes.sys, "platform", "win32")
    monkeypatch.setattr(files_routes.os, "startfile", fake_startfile)

    response = _client().post("/api/v1/files/open", json={"path": str(target)})

    assert response.status_code == 200
    assert response.json() == {"path": str(target.resolve())}
    assert opened == [str(target.resolve())]


def test_open_file_uses_open_command_on_macos(monkeypatch, tmp_path):
    target = _make_file(tmp_path, "notes.md")
    calls: list[list[str]] = []

    def fake_popen(args):
        calls.append(args)
        return SimpleNamespace()

    monkeypatch.setattr(files_routes.sys, "platform", "darwin")
    monkeypatch.setattr(files_routes.subprocess, "Popen", fake_popen)

    response = _client().post("/api/v1/files/open", json={"path": str(target)})

    assert response.status_code == 200
    assert response.json() == {"path": str(target.resolve())}
    assert calls == [["open", str(target.resolve())]]


def test_open_file_resolves_relative_path_against_cwd(monkeypatch, tmp_path):
    target = tmp_path / "sub" / "notes.md"
    target.parent.mkdir()
    target.write_text("hello", encoding="utf-8")
    opened: list[str] = []

    def fake_startfile(path: str) -> None:
        opened.append(path)

    monkeypatch.setattr(files_routes.sys, "platform", "win32")
    monkeypatch.setattr(files_routes.os, "startfile", fake_startfile)
    monkeypatch.chdir(tmp_path)

    response = _client().post("/api/v1/files/open", json={"path": "sub/notes.md"})

    assert response.status_code == 200
    assert response.json() == {"path": str(target.resolve())}
    assert opened == [str(target.resolve())]


def test_open_file_rejects_non_path_text():
    response = _client().post("/api/v1/files/open", json={"path": "plain text"})

    assert response.status_code == 400


def test_open_file_rejects_empty_path():
    response = _client().post("/api/v1/files/open", json={"path": ""})

    assert response.status_code == 422


def test_open_file_returns_not_found_for_missing_path(tmp_path):
    missing = tmp_path / "missing.py"

    response = _client().post("/api/v1/files/open", json={"path": str(missing)})

    assert response.status_code == 404


def test_open_file_reports_open_failure(monkeypatch, tmp_path):
    target = _make_file(tmp_path, "notes.md")

    def fail_startfile(path: str) -> None:
        raise OSError("no association")

    monkeypatch.setattr(files_routes.sys, "platform", "win32")
    monkeypatch.setattr(files_routes.os, "startfile", fail_startfile)

    response = _client().post("/api/v1/files/open", json={"path": str(target)})

    assert response.status_code == 500


def test_list_directory_lists_only_project_workspace(tmp_path):
    root = tmp_path / "proj"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.py").write_text("x = 1", encoding="utf-8")
    (root / ".hidden").mkdir()
    (root / ".git").mkdir()
    (root / "readme.md").write_text("hi", encoding="utf-8")

    response = _project_client([str(root)]).get("/api/v1/files/list", params={"path": str(root)})

    assert response.status_code == 200
    names = [entry["name"] for entry in response.json()["entries"]]
    assert names == ["src", "readme.md"]


def test_list_directory_rejects_path_outside_workspace(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    outside = tmp_path / "other"
    outside.mkdir()

    response = _project_client([str(root)]).get("/api/v1/files/list", params={"path": str(outside)})

    assert response.status_code == 403


def test_read_file_content_within_workspace(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    target = root / "app.py"
    target.write_text("print('hi')", encoding="utf-8")

    response = _project_client([str(root)]).get("/api/v1/files/content", params={"path": str(target)})

    assert response.status_code == 200
    body = response.json()
    assert body["binary"] is False
    assert body["content"] == "print('hi')"


def test_link_target_resolves_workspace_files_and_directories(tmp_path):
    root = tmp_path / "project"
    folder = root / "附件"
    folder.mkdir(parents=True)
    file = folder / "说明 1.md"
    file.write_text("内容", encoding="utf-8")
    client = _project_client([str(root)])
    for path, kind in ((folder, "dir"), (file, "file")):
        response = client.get("/api/v1/files/info", params={"path": str(folder / ".." / "附件" / path.relative_to(folder))})
        assert response.json() == {"path": path.as_posix(), "type": kind}
    assert client.get("/api/v1/files/info", params={"path": str(root / "missing")}).status_code == 404
    assert client.get("/api/v1/files/info", params={"path": str(tmp_path)}).status_code == 403


def test_read_binary_file_flags_binary(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    target = root / "data.bin"
    target.write_bytes(b"\x00\x01\x02")

    response = _project_client([str(root)]).get("/api/v1/files/content", params={"path": str(target)})

    assert response.status_code == 200
    assert response.json()["binary"] is True


def test_read_file_rejects_path_outside_workspace(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")

    response = _project_client([str(root)]).get("/api/v1/files/content", params={"path": str(outside)})

    assert response.status_code == 403


@pytest.mark.parametrize("suffix,media_type", files_routes._PREVIEW_MEDIA_TYPES.items())
def test_preview_preserves_full_bytes_and_refreshes_only_modified_files(tmp_path, suffix, media_type):
    target = tmp_path / f"预览 文件{suffix.upper()}"
    content = b"preview\x00" * 40000
    target.write_bytes(content)
    client = _project_client([str(tmp_path)])
    response = client.get("/api/v1/files/preview", params={"path": str(target)})
    assert response.status_code == 200
    assert response.content == content
    assert response.headers["content-type"].split(";")[0] == media_type
    assert response.headers["content-security-policy"] == "sandbox"
    etag = response.headers["etag"]
    unchanged = client.get("/api/v1/files/preview", params={"path": str(target)}, headers={"If-None-Match": etag})
    assert unchanged.status_code == 304 and unchanged.content == b""
    stat = target.stat()
    target.write_bytes(b"updated\x00" * 40000)
    os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1000000))
    changed = client.get("/api/v1/files/preview", params={"path": str(target)}, headers={"If-None-Match": etag})
    assert changed.status_code == 200 and changed.headers["etag"] != etag
    assert changed.content == b"updated\x00" * 40000


def test_preview_enforces_workspace_boundary_and_reports_invalid_files(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    outside = tmp_path / "outside.html"
    outside.write_text("<h1>outside</h1>", encoding="utf-8")
    client = _project_client([str(root)])
    for suffix in [".bin", ".doc", ".ppt"]:
        unsupported = root / f"unsupported{suffix}"
        unsupported.write_bytes(b"\x00")
        assert client.get("/api/v1/files/preview", params={"path": str(unsupported)}).status_code == 415
    for path, status in [(outside, 403), (root / ".." / "outside.html", 403), (root / "missing.pdf", 404), (root, 404)]:
        assert client.get("/api/v1/files/preview", params={"path": str(path)}).status_code == status


def test_rename_file(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    target = root / "old.py"
    target.write_text("x = 1", encoding="utf-8")

    response = _project_client([str(root)]).post(
        "/api/v1/files/rename", json={"path": str(target), "new_name": "new.py"}
    )

    assert response.status_code == 200
    assert response.json()["path"].endswith("new.py")
    assert not target.exists()
    assert (root / "new.py").exists()


def test_rename_rejects_name_with_separator(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    target = root / "old.py"
    target.write_text("x = 1", encoding="utf-8")

    response = _project_client([str(root)]).post(
        "/api/v1/files/rename", json={"path": str(target), "new_name": "a/b"}
    )

    assert response.status_code == 400


def test_rename_rejects_workspace_root(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()

    response = _project_client([str(root)]).post(
        "/api/v1/files/rename", json={"path": str(root), "new_name": "proj2"}
    )

    assert response.status_code == 403


def test_delete_file(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    target = root / "drop.py"
    target.write_text("x = 1", encoding="utf-8")

    response = _project_client([str(root)]).post("/api/v1/files/delete", json={"path": str(target)})

    assert response.status_code == 200
    assert not target.exists()


def test_delete_directory_recursive(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()
    target = root / "pkg"
    (target / "sub").mkdir(parents=True)
    (target / "sub" / "mod.py").write_text("x = 1", encoding="utf-8")

    response = _project_client([str(root)]).post("/api/v1/files/delete", json={"path": str(target)})

    assert response.status_code == 200
    assert not target.exists()


def test_delete_rejects_workspace_root(tmp_path):
    root = tmp_path / "proj"
    root.mkdir()

    response = _project_client([str(root)]).post("/api/v1/files/delete", json={"path": str(root)})

    assert response.status_code == 403
    assert root.exists()


def test_reveal_file(tmp_path, monkeypatch):
    import subprocess as _subprocess

    calls = []
    monkeypatch.setattr(_subprocess, "Popen", lambda cmd, **kw: calls.append(cmd))
    root = tmp_path / "proj"
    root.mkdir()
    target = root / "view.py"
    target.write_text("x = 1", encoding="utf-8")

    response = _project_client([str(root)]).post("/api/v1/files/reveal", json={"path": str(target)})

    assert response.status_code == 200
    assert calls and str(target) in calls[0]



def _git(root, *args):
    import subprocess
    return subprocess.run(["git", "-C", str(root), *args], capture_output=True, check=True)


def test_workspace_diff_includes_staged_unstaged_untracked_and_deleted_files(tmp_path):
    root = tmp_path / "project"
    root.mkdir()
    _git(root, "init", "--quiet")
    _git(root, "config", "core.autocrlf", "false")
    original = "".join(f"context {index}\n" for index in range(100))
    (root / "app.py").write_text(original, encoding="utf-8", newline="\n")
    (root / "deleted.md").write_text("deleted\n", encoding="utf-8", newline="\n")
    _git(root, "add", ".")
    _git(root, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--quiet", "-m", "initial")
    (root / "app.py").write_text(original.replace("context 50\n", "staged\n"), encoding="utf-8", newline="\n")
    _git(root, "add", "app.py")
    (root / "app.py").write_text(original.replace("context 50\n", "final\n\n"), encoding="utf-8", newline="\n")
    (root / "deleted.md").unlink()
    (root / "新文件 空格.md").write_text("created\n", encoding="utf-8", newline="\n")
    (root / "binary.dat").write_bytes(b"\0\1")
    (root / "empty.md").write_text("", encoding="utf-8")

    response = _project_client([str(root)]).get("/api/v1/files/diff", params={"path": str(root)})
    assert response.status_code == 200
    payload = response.json()
    assert payload["is_git_repository"] is True
    patch = payload["patch"]
    assert "-context 50\n+final\n+\n" in patch
    assert "+staged\n" not in patch
    assert "context 1\n" not in patch
    assert "-deleted\n" in patch
    assert "新文件 空格.md" in patch and "+created\n" in patch
    assert "Binary files" in patch and "binary.dat" in patch
    assert "empty.md" in patch
    assert (root / "app.py").read_text(encoding="utf-8") == original.replace("context 50\n", "final\n\n")


def test_workspace_diff_handles_repository_before_first_commit(tmp_path):
    _git(tmp_path, "init", "--quiet")
    (tmp_path / "staged.txt").write_text("staged\n", encoding="utf-8", newline="\n")
    _git(tmp_path, "add", "staged.txt")
    (tmp_path / "new.txt").write_text("new\n", encoding="utf-8", newline="\n")
    response = _project_client([str(tmp_path)]).get("/api/v1/files/diff", params={"path": str(tmp_path)})
    assert response.status_code == 200
    assert "+staged\n" in response.json()["patch"]
    assert "+new\n" in response.json()["patch"]


def test_workspace_diff_limits_git_output_to_configured_root(tmp_path):
    _git(tmp_path, "init", "--quiet")
    root = tmp_path / "allowed"
    root.mkdir()
    (root / "inside.txt").write_text("before\n", encoding="utf-8", newline="\n")
    (tmp_path / "outside.txt").write_text("outside\n", encoding="utf-8", newline="\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "-c", "user.name=Test", "-c", "user.email=test@example.com", "commit", "--quiet", "-m", "initial")
    (root / "inside.txt").write_text("after\n", encoding="utf-8", newline="\n")
    (tmp_path / "outside.txt").write_text("changed\n", encoding="utf-8", newline="\n")
    client = _project_client([str(root)])
    response = client.get("/api/v1/files/diff", params={"path": str(root)})
    assert response.status_code == 200
    assert "inside.txt" in response.json()["patch"]
    assert "outside.txt" not in response.json()["patch"]
    assert client.get("/api/v1/files/diff", params={"path": str(tmp_path)}).status_code == 403


def test_workspace_diff_reports_workspace_without_git(tmp_path):
    response = _project_client([str(tmp_path)]).get("/api/v1/files/diff", params={"path": str(tmp_path)})
    assert response.status_code == 200
    assert response.json()["is_git_repository"] is False
    assert response.json()["patch"] == ""
