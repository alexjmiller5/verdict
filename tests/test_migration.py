import base64
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from verdict.main import cli
from verdict.store import Store


def tree(root):
    return {
        path.relative_to(root).as_posix(): (
            path.stat().st_mtime_ns,
            path.read_bytes() if path.is_file() else None,
        )
        for path in root.rglob("*")
    }


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "fenced-source"
    store = Store(root)
    for status in ("open", "done", "closed"):
        rid = store.create(
            f"Synthetic {status}", None, {"index.html": b"fixture", "nested/data.bin": b"\0\xff"}
        )
        store.update(
            rid,
            {
                "status": status,
                "answers": {"q": {"choice": "Fixture", "text": "line\n☃", "defaulted": False}},
                "comments": [{"item": "q", "selector": "#q", "text": "Fixture note"}],
                "general": "Fixture",
            },
        )
        if status == "closed":
            store.close(rid)
            # Hosted IDs are valid in the same mini store after a reverse restore.
            path = store.reviews_dir / rid / "state.json"
            state = json.loads(path.read_bytes())
            state["id"] = "aa0099bb887766cc"
            path.write_text(json.dumps(state))
            path.parent.rename(path.parent.with_name(state["id"]))
        if status == "open":
            store.waiter(rid, 123, "synthetic")
    store.delete(store.create("Deleted tail", None, {"index.html": b"fixture"}))
    store.delete(store.create("Deleted tail", None, {"index.html": b"fixture"}))
    return root


def test_offline_cli_round_trip(tmp_path, source, monkeypatch, capsys):
    artifact, destination = tmp_path / "snapshot.json", tmp_path / "fresh"
    original = tree(source)
    monkeypatch.setenv("VERDICT_URL", "invalid")
    with monkeypatch.context() as patch:
        patch.setattr(Store, "__init__", lambda *_: pytest.fail("opened a writable Store"))
        assert cli(["export", str(source), str(artifact), "--fenced"]) == 0
        expected_sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
        summary = json.loads(capsys.readouterr().out)
        assert summary == {"reviews": 3, "lastNumber": 5, "sha256": expected_sha}
        assert cli(["verify", str(artifact), "--sha256", expected_sha]) == 0
        assert cli(["restore", str(artifact), str(destination), "--inactive"]) == 0
    assert tree(source) == original
    snapshot = json.loads(artifact.read_bytes())
    assert [entry["state"]["number"] for entry in snapshot["reviews"]] == [1, 2, 3]
    assert snapshot["lastNumber"] == 5
    restored = Store(destination)
    for entry in snapshot["reviews"]:
        state = entry["state"]
        rid = state["id"]
        assert restored.get(rid) == Store(source).get(rid) == state
        for name, file in entry["files"].items():
            actual = restored.file_path(rid, name).read_bytes()
            assert actual == base64.b64decode(file["base64"])
            assert hashlib.sha256(actual).hexdigest() == file["sha256"]
    new = restored.create("Next fixture", None, {"index.html": b"fixture"})
    assert restored.get(new)["number"] == 6


def test_refuses_unconfirmed_paths_and_existing_destinations(tmp_path, source):
    artifact = tmp_path / "snapshot.json"
    assert cli(["export", str(source), str(artifact)]) != 0
    assert not artifact.exists()
    assert cli(["export", str(source), str(source / "bad"), "--fenced"]) != 0
    assert not (source / "bad").exists()
    assert cli(["export", str(source), str(artifact), "--fenced"]) == 0
    previous = artifact.read_bytes()
    assert cli(["export", str(source), str(artifact), "--fenced"]) != 0
    assert artifact.read_bytes() == previous
    dest = tmp_path / "fresh"
    assert cli(["restore", str(artifact), str(dest)]) != 0
    assert not dest.exists()
    dest.mkdir()
    assert cli(["restore", str(artifact), str(dest), "--inactive"]) != 0
    assert not list(dest.iterdir())


@pytest.mark.parametrize("defect", ["checksum", "path", "duplicate", "counter", "state", "prefix"])
def test_invalid_snapshots_never_publish(tmp_path, source, defect):
    artifact, dest = tmp_path / "snapshot.json", tmp_path / "fresh"
    assert cli(["export", str(source), str(artifact), "--fenced"]) == 0
    snapshot = json.loads(artifact.read_bytes())
    review = snapshot["reviews"][0]
    if defect == "checksum":
        review["files"]["nested/data.bin"]["sha256"] = "0" * 64
    elif defect == "path":
        review["files"]["nested/../unsafe"] = review["files"]["index.html"]
    elif defect == "duplicate":
        snapshot["reviews"].append(review)
    elif defect == "counter":
        snapshot["lastNumber"] = 2
    elif defect == "state":
        review["state"]["answers"] = []
    else:
        review["files"]["nested"] = review["files"]["index.html"]
    artifact.write_text(json.dumps(snapshot))
    assert cli(["verify", str(artifact)]) != 0
    assert cli(["restore", str(artifact), str(dest), "--inactive"]) != 0
    assert not dest.exists()


@pytest.mark.parametrize("defect", ["symlink", "interrupted", "legacy", "missing-counter"])
def test_invalid_source_never_publishes(tmp_path, source, defect):
    state = next(source.glob("reviews/*/state.json"))
    if defect == "symlink":
        (state.parent / "files" / "external").symlink_to(state)
    elif defect == "interrupted":
        (state.parent / "files.old").mkdir()
    elif defect == "legacy":
        data = json.loads(state.read_bytes())
        del data["number"]
        state.write_text(json.dumps(data))
    else:
        (source / "last-number").unlink()
    artifact = tmp_path / "snapshot.json"
    assert cli(["export", str(source), str(artifact), "--fenced"]) != 0
    assert not artifact.exists()


def test_interrupted_stage_is_unpublished_and_retries(tmp_path, source, monkeypatch):
    from verdict import migration

    artifact, dest = tmp_path / "snapshot.json", tmp_path / "fresh"
    assert cli(["export", str(source), str(artifact), "--fenced"]) == 0
    write_files = migration.write_files

    def interrupt(folder, files):
        write_files(folder, files)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(migration, "write_files", interrupt)
        with pytest.raises(KeyboardInterrupt):
            cli(["restore", str(artifact), str(dest), "--inactive"])
    assert not dest.exists()
    assert set(tmp_path.iterdir()) == {artifact, source}
    assert cli(["restore", str(artifact), str(dest), "--inactive"]) == 0


def test_destination_created_during_restore_is_preserved(tmp_path, source, monkeypatch):
    from verdict import migration

    artifact, dest = tmp_path / "snapshot.json", tmp_path / "fresh"
    assert cli(["export", str(source), str(artifact), "--fenced"]) == 0
    publish = migration.publish_directory

    def race(stage, target):
        target.mkdir()
        publish(stage, target)

    monkeypatch.setattr(migration, "publish_directory", race)
    assert cli(["restore", str(artifact), str(dest), "--inactive"]) != 0
    assert list(dest.iterdir()) == []


def test_empty_source_retains_deleted_high_water_mark(tmp_path):
    store = Store(tmp_path / "empty")
    store.delete(store.create("Deleted", None, {"index.html": b"fixture"}))
    artifact, dest = tmp_path / "snapshot.json", tmp_path / "fresh"
    assert cli(["export", str(store.root), str(artifact), "--fenced"]) == 0
    assert cli(["restore", str(artifact), str(dest), "--inactive"]) == 0
    restored = Store(dest)
    assert restored.list() == []
    assert restored.last_number == 1


def test_expected_digest_covers_state_and_low_disk_leaves_no_destination(
    tmp_path, source, monkeypatch
):
    from verdict import migration

    artifact, dest = tmp_path / "snapshot.json", tmp_path / "fresh"
    assert cli(["export", str(source), str(artifact), "--fenced"]) == 0
    sha = hashlib.sha256(artifact.read_bytes()).hexdigest()
    artifact.write_bytes(
        artifact.read_bytes().replace(b'"general": "Fixture"', b'"general": "Other"')
    )
    assert cli(["verify", str(artifact), "--sha256", sha]) != 0
    monkeypatch.setattr(migration.shutil, "disk_usage", lambda _: type("Disk", (), {"free": 1})())
    assert cli(["restore", str(artifact), str(dest), "--inactive"]) != 0
    assert not dest.exists()


def test_killed_restore_can_retry_with_private_staging_left_behind(tmp_path, source):
    artifact, dest = tmp_path / "snapshot.json", tmp_path / "fresh"
    assert cli(["export", str(source), str(artifact), "--fenced"]) == 0
    interrupted = subprocess.run(
        [
            sys.executable,
            "-c",
            """
import os
import sys
from verdict import migration
from verdict.main import cli

write = migration.write_files
def kill_after_write(folder, files):
    write(folder, files)
    os._exit(75)

migration.write_files = kill_after_write
sys.exit(cli(sys.argv[1:]))
""",
            "restore",
            str(artifact),
            str(dest),
            "--inactive",
        ],
        check=False,
        timeout=10,
    )
    assert interrupted.returncode == 75
    assert not dest.exists()
    [stage] = tmp_path.glob(".verdict-restore-*")
    assert stage.stat().st_mode & 0o777 == 0o700
    assert list(stage.glob("reviews/*/files/index.html"))
    assert cli(["restore", str(artifact), str(dest), "--inactive"]) == 0
    assert Store(dest).last_number == 5


def test_unreadable_asset_directory_refuses_export(tmp_path, source, monkeypatch):
    scandir = os.scandir

    def refuse_nested(path):
        if not isinstance(path, int) and Path(path).name == "nested":
            raise PermissionError("synthetic directory refused access")
        return scandir(path)

    monkeypatch.setattr(os, "scandir", refuse_nested)
    artifact = tmp_path / "snapshot.json"
    assert cli(["export", str(source), str(artifact), "--fenced"]) != 0
    assert not artifact.exists()


def test_staged_attachment_mismatch_refuses_publish(tmp_path, source, monkeypatch):
    from verdict import migration

    artifact, dest = tmp_path / "snapshot.json", tmp_path / "fresh"
    assert cli(["export", str(source), str(artifact), "--fenced"]) == 0
    write_files = migration.write_files

    def corrupt_write(folder, files):
        write_files(folder, files)
        (folder / "index.html").write_bytes(b"Corrupted after staging")

    monkeypatch.setattr(migration, "write_files", corrupt_write)
    assert cli(["restore", str(artifact), str(dest), "--inactive"]) != 0
    assert not dest.exists()
