from __future__ import annotations

import os
import threading
from pathlib import Path

import pytest
from conftest import SEED, commit_count, git

from edit_my_persona.store import (
    CHANGELOG,
    EMPTY_VERSION,
    HISTORY_DIR,
    ConfigError,
    PersonaError,
    PersonaStore,
    StoreConfig,
    content_version,
)

NEW = "# 大肥鱼\n\n你是大肥鱼。\n说话直接，也会开玩笑。\n"


def test_init_creates_repo_and_records_existing_persona(repo: Path, store: PersonaStore) -> None:
    assert (repo / ".git").is_dir()
    assert commit_count(repo) == 1
    assert "外部改动" in git(repo, "log", "-1", "--format=%s")
    got = store.get()
    assert got["ok"] and got["exists"]
    assert got["content"] == SEED
    assert got["version"] == content_version(SEED.encode())
    assert got["commit"]


def test_edit_commits_persona_snapshot_and_changelog(repo: Path, store: PersonaStore) -> None:
    base = store.get()["version"]
    res = store.edit(NEW, "  加一点\n幽默感  ", base)

    assert res["ok"] and res["changed"]
    assert res["previous_version"] == base
    assert res["version"] == content_version(NEW.encode())
    assert (repo / "SOUL.md").read_text(encoding="utf-8") == NEW
    assert commit_count(repo) == 2

    # one commit with exactly the three paths
    files = set(git(repo, "show", "--name-only", "--format=", "HEAD").split())
    snapshot = res["snapshot"]
    assert files == {"SOUL.md", CHANGELOG, snapshot}
    assert snapshot.startswith(f"{HISTORY_DIR}/20261203-13")
    assert snapshot.endswith(f"-{res['version']}.md")
    assert (repo / snapshot).read_text(encoding="utf-8") == NEW

    log = (repo / CHANGELOG).read_text(encoding="utf-8")
    assert log.startswith("# 人设变更记录")
    assert "+0800" in log  # Asia/Shanghai
    assert "原因：加一点 幽默感" in log  # whitespace normalised
    assert f"原版本：{base}" in log
    assert "改动：+1 / -1 行" in log
    assert (res["lines_added"], res["lines_removed"]) == (1, 1)

    subject = git(repo, "log", "-1", "--format=%s%n%an <%ae>")
    assert "persona: 加一点 幽默感" in subject
    assert "大肥鱼 <persona-bot@localhost>" in subject
    assert store.get()["commit"] == res["commit"]


def test_changelog_appends(store: PersonaStore, repo: Path) -> None:
    v1 = store.edit(NEW, "第一次", store.get()["version"])["version"]
    store.edit(NEW + "爱吃鱼。\n", "第二次", v1)
    log = (repo / CHANGELOG).read_text(encoding="utf-8")
    assert log.count("\n## ") == 2
    assert log.index("第一次") < log.index("第二次")
    assert len(list((repo / HISTORY_DIR).iterdir())) == 2


def test_version_conflict_returns_current_version(store: PersonaStore, repo: Path) -> None:
    base = store.get()["version"]
    store.edit(NEW, "先改一次", base)
    with pytest.raises(PersonaError) as ei:
        store.edit(NEW + "再改\n", "用旧版本改", base)
    err = ei.value.to_dict()
    assert err["ok"] is False and err["error"] == "version_conflict"
    assert err["current_version"] == content_version(NEW.encode())
    assert (repo / "SOUL.md").read_text(encoding="utf-8") == NEW
    assert commit_count(repo) == 2


@pytest.mark.parametrize(
    "persona,reason,base,code",
    [
        ("", "r", "x", "empty_persona"),
        ("   \n\t", "r", "x", "empty_persona"),
        ("a\x00b", "r", "x", "invalid_persona"),
        ("ok", "", "x", "empty_reason"),
        ("ok", "   ", "x", "empty_reason"),
        ("ok", "r" * 501, "x", "reason_too_long"),
        ("ok", "r", "", "missing_base_version"),
    ],
)
def test_rejects_invalid_input(store: PersonaStore, repo: Path, persona, reason, base, code) -> None:
    with pytest.raises(PersonaError) as ei:
        store.edit(persona, reason, base)
    assert ei.value.code == code
    assert commit_count(repo) == 1


def test_rejects_oversize(make_store, repo: Path) -> None:
    store = make_store(max_bytes=32)
    base = store.get()["version"]
    with pytest.raises(PersonaError) as ei:
        store.edit("鱼" * 11, "太长", base)  # 33 bytes in UTF-8
    assert ei.value.code == "persona_too_large"
    assert ei.value.extra == {"size": 33, "max_bytes": 32}
    assert (repo / "SOUL.md").read_text(encoding="utf-8") == SEED


def test_unchanged_is_noop(store: PersonaStore, repo: Path) -> None:
    res = store.edit(SEED, "没变", store.get()["version"])
    assert res["ok"] and res["changed"] is False
    assert commit_count(repo) == 1
    assert not (repo / CHANGELOG).exists()


def test_external_change_is_committed_and_invalidates_base(store: PersonaStore, repo: Path) -> None:
    base = store.get()["version"]
    (repo / "SOUL.md").write_text("有人手改了\n", encoding="utf-8")
    with pytest.raises(PersonaError) as ei:
        store.edit(NEW, "并发", base)
    assert ei.value.code == "version_conflict"
    assert ei.value.extra["current_version"] == content_version("有人手改了\n".encode())
    assert commit_count(repo) == 2
    assert "外部改动" in git(repo, "log", "-1", "--format=%s")


def test_missing_persona_can_be_created(tmp_path: Path) -> None:
    store = PersonaStore(StoreConfig(repo_dir=tmp_path / "fresh", persona_file="workspace/SOUL.md"))
    got = store.get()
    assert got["exists"] is False and got["version"] == EMPTY_VERSION and got["commit"] is None
    res = store.edit(NEW, "初始人设", EMPTY_VERSION)
    assert res["changed"]
    assert (tmp_path / "fresh" / "workspace" / "SOUL.md").read_text(encoding="utf-8") == NEW


@pytest.mark.parametrize("bad", ["../outside.md", "/etc/passwd", ".git/config", CHANGELOG, f"{HISTORY_DIR}/x.md", "", "."])
def test_config_rejects_paths_outside_the_persona_file(repo: Path, bad: str) -> None:
    with pytest.raises(ConfigError):
        PersonaStore(StoreConfig(repo_dir=repo, persona_file=bad))


def test_config_rejects_symlink_escaping_repo(repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("x", encoding="utf-8")
    (repo / "LINK.md").symlink_to(outside)
    with pytest.raises(ConfigError):
        PersonaStore(StoreConfig(repo_dir=repo, persona_file="LINK.md"))


def test_refuses_symlink_swapped_in_later(store: PersonaStore, repo: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    os.unlink(repo / "SOUL.md")
    (repo / "SOUL.md").symlink_to(outside)
    with pytest.raises(PersonaError) as ei:
        store.get()
    assert ei.value.code == "unsafe_path"
    assert commit_count(repo) == 1
    assert outside.read_text(encoding="utf-8") == "secret"


def test_concurrent_edits_only_one_wins(store: PersonaStore, repo: Path) -> None:
    base = store.get()["version"]
    barrier = threading.Barrier(4)
    results: list[object] = []

    def worker(i: int) -> None:
        barrier.wait()
        try:
            results.append(store.edit(f"{NEW}版本 {i}\n", f"并发 {i}", base))
        except PersonaError as exc:
            results.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    ok = [r for r in results if isinstance(r, dict)]
    conflicts = [r for r in results if isinstance(r, PersonaError)]
    assert len(ok) == 1 and len(conflicts) == 3
    assert all(c.code == "version_conflict" for c in conflicts)
    assert commit_count(repo) == 2


def test_two_stores_on_same_repo_are_serialised(make_store, repo: Path) -> None:
    a, b = make_store(), make_store()
    base = a.get()["version"]
    a.edit(NEW, "A", base)
    with pytest.raises(PersonaError) as ei:
        b.edit(NEW + "B\n", "B", base)
    assert ei.value.code == "version_conflict"


def test_failed_commit_rolls_back(store: PersonaStore, repo: Path, monkeypatch) -> None:
    real_git = store._git

    def failing_git(*args, **kwargs):
        if args and args[0] == "commit":
            raise RuntimeError("boom")
        return real_git(*args, **kwargs)

    monkeypatch.setattr(store, "_git", failing_git)
    with pytest.raises(RuntimeError):
        store.edit(NEW, "会失败", store.get()["version"])
    monkeypatch.undo()

    assert (repo / "SOUL.md").read_text(encoding="utf-8") == SEED
    assert not (repo / CHANGELOG).exists()
    assert not any((repo / HISTORY_DIR).glob("*.md")) if (repo / HISTORY_DIR).exists() else True
    assert git(repo, "status", "--porcelain").strip() == ""
    assert commit_count(repo) == 1


def test_history_lists_persona_commits(store: PersonaStore) -> None:
    v1 = store.edit(NEW, "第一次", store.get()["version"])["version"]
    store.edit(NEW + "x\n", "第二次", v1)
    hist = store.history(limit=2)
    assert [e["subject"] for e in hist["entries"]] == ["persona: 第二次", "persona: 第一次"]
    assert all(e["commit"] and e["time"] for e in hist["entries"])
