"""Offline snapshots using the D1/R2 rehearsal's public review and file format."""

import base64
import ctypes
import hashlib
import json
import os
import re
import shutil
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NoReturn

from .store import SAFE_NAME, parse, write_files

REVIEW_ID = re.compile(r"[A-Za-z0-9]{8}|[0-9a-f]{16}")
MAX_NUMBER = 2**53 - 1  # Both Python and the Worker must represent the counter exactly.
DISK_RESERVE = 2 * 1024**3


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def read_json(data):
    result = json.loads(data, object_pairs_hook=unique_object)
    # Reject NaN and infinities, including exponents which overflow on decode.
    json.dumps(result, allow_nan=False)
    return result


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def file_entry(data):
    return {"base64": base64.b64encode(data).decode("ascii"), "sha256": sha256(data)}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def valid_number(number, minimum=1):
    return type(number) is int and minimum <= number <= MAX_NUMBER


def timestamp(value):
    return isinstance(value, str) and parse(value).utcoffset() is not None


def mini_waiters(waiters):
    require(isinstance(waiters, list), "invalid review waiters")
    result = {}
    for waiter in waiters:
        require(
            isinstance(waiter, dict)
            and type(waiter.get("pid")) is int
            and isinstance(waiter.get("host"), str)
            and timestamp(waiter.get("seen")),
            "invalid review waiter",
        )
        key = str(waiter["pid"])
        require(key not in result, "mini cannot restore multiple waiters with the same PID")
        result[key] = waiter
    return result


def validate_state(state, last_number):
    require(isinstance(state, dict), "invalid review state")
    rid = state.get("id")
    require(isinstance(rid, str) and REVIEW_ID.fullmatch(rid), "invalid review ID")
    require(
        valid_number(state.get("number")) and state["number"] <= last_number,
        f"invalid or missing number for review {rid}",
    )
    require(
        state.get("status") in ("open", "done", "closed")
        and isinstance(state.get("title"), str)
        and "task" in state
        and isinstance(state.get("answers"), dict)
        and all(isinstance(answer, dict) for answer in state["answers"].values())
        and isinstance(state.get("comments"), list)
        and all(isinstance(comment, dict) for comment in state["comments"])
        and isinstance(state.get("general"), str)
        and timestamp(state.get("created"))
        and timestamp(state.get("updated"))
        and all(
            key in state and (state[key] is None or timestamp(state[key]))
            for key in ("done_at", "closed_at")
        )
        and valid_number(state.get("version"))
        and valid_number(state.get("revision", 1)),
        f"invalid state for review {rid}",
    )
    mini_waiters(state.get("waiters"))


def decode_files(files):
    require(isinstance(files, dict) and "index.html" in files, "index.html is required")
    decoded = {}
    paths = set()
    for name, entry in files.items():
        parts = name.split("/")
        require(
            SAFE_NAME.fullmatch(name) and not {"", ".", ".."}.intersection(parts),
            "invalid attachment path",
        )
        portable = name.lower()
        require(portable not in paths, "case-insensitive attachment conflict")
        paths.add(portable)
        require(
            isinstance(entry, dict) and isinstance(entry.get("base64"), str),
            "invalid attachment entry",
        )
        data = base64.b64decode(entry["base64"], validate=True)
        require(sha256(data) == entry.get("sha256"), "attachment SHA-256 mismatch")
        require(
            set(entry) == {"base64", "sha256"}
            and base64.b64encode(data).decode() == entry["base64"],
            "invalid attachment encoding",
        )
        decoded[name] = data
    for path in paths:
        require(
            all(parent.as_posix() not in paths for parent in Path(path).parents),
            "attachment path is also a directory",
        )
    return decoded


def validate(snapshot):
    require(
        isinstance(snapshot, dict) and set(snapshot) == {"lastNumber", "reviews"},
        "invalid snapshot",
    )
    last_number = snapshot.get("lastNumber")
    require(valid_number(last_number, 0), "invalid number high-water mark")
    reviews = snapshot.get("reviews")
    require(isinstance(reviews, list), "invalid snapshot reviews")
    ids, numbers = set(), set()
    for review in reviews:
        require(
            isinstance(review, dict) and set(review) == {"state", "files"}, "invalid review entry"
        )
        state = review.get("state")
        validate_state(state, last_number)
        rid, number = state["id"], state["number"]
        require(rid.lower() not in ids and number not in numbers, "conflicting review ID or number")
        ids.add(rid.lower())
        numbers.add(number)
        decode_files(review.get("files"))
    return snapshot


def require_path(path, kind):
    require(not path.is_symlink() and kind(path), f"unexpected store path: {path}")


def raise_walk_error(error: OSError) -> NoReturn:
    raise error


def read_files(root):
    result = {}
    for folder, _, files in root.walk(on_error=raise_walk_error):
        for name in sorted(files):
            path = folder / name
            require_path(path, Path.is_file)
            result[path.relative_to(root).as_posix()] = file_entry(path.read_bytes())
    return result


def read_store(root):
    require_path(root, Path.is_dir)
    reviews_dir, counter = root / "reviews", root / "last-number"
    require_path(reviews_dir, Path.is_dir)
    folders = sorted(reviews_dir.iterdir())
    require(not os.path.lexists(root / "last-number.tmp"), "unfinished counter write")
    last_number = 0
    if folders or os.path.lexists(counter):
        require_path(counter, Path.is_file)
        last_number = int(counter.read_text(encoding="ascii"))
    reviews = []
    for folder in folders:
        require_path(folder, Path.is_dir)
        require(
            {entry.name for entry in folder.iterdir()} == {"state.json", "files"},
            f"incomplete review directory: {folder}",
        )
        state_file, files_dir = folder / "state.json", folder / "files"
        require_path(state_file, Path.is_file)
        require_path(files_dir, Path.is_dir)
        state = read_json(state_file.read_bytes())
        require(isinstance(state, dict) and state.get("id") == folder.name, "review ID mismatch")
        waiters = state.get("waiters")
        require(isinstance(waiters, dict), "invalid mini waiters")
        state["waiters"] = list(waiters.values())
        require(mini_waiters(state["waiters"]) == waiters, "invalid mini waiter keys")
        reviews.append({"state": state, "files": read_files(files_dir)})
    snapshot = validate({"lastNumber": last_number, "reviews": reviews})
    reviews.sort(key=lambda review: review["state"]["number"])
    return snapshot


def read_snapshot(path, expected=None):
    require_path(path, Path.is_file)
    data = path.read_bytes()
    digest = sha256(data)
    require(expected is None or expected.lower() == digest, "snapshot SHA-256 mismatch")
    return validate(read_json(data)), digest


def require_fresh(destination):
    require(destination.name and not os.path.lexists(destination), "destination already exists")
    require(destination.parent.is_dir(), "destination parent must exist")


def reserve_space(parent, size):
    require(shutil.disk_usage(parent).free - size >= DISK_RESERVE, "need 2 GiB free after staging")


def publish_directory(stage, destination):
    # Exclusive rename prevents even a concurrently created empty directory from being replaced.
    libc = ctypes.CDLL(None, use_errno=True)
    source, target = os.fsencode(stage), os.fsencode(destination)
    if sys.platform == "darwin":
        result = libc.renamex_np(source, target, ctypes.c_uint(4))  # RENAME_EXCL
    elif sys.platform == "linux":
        result = libc.renameat2(-100, source, -100, target, ctypes.c_uint(1))  # AT_FDCWD, NOREPLACE
    else:
        raise ValueError("exclusive directory publication requires macOS or Linux")
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


def export_store(source, destination):
    require_fresh(destination)
    require_path(source, Path.is_dir)
    parent = destination.parent.resolve()
    require(
        not any(path.samefile(source) for path in (parent, *parent.parents)),
        "write the snapshot outside the source store",
    )
    snapshot = read_store(source)
    return snapshot, write_snapshot(snapshot, destination)


def write_snapshot(snapshot, destination):
    require_fresh(destination)
    data = json.dumps(snapshot, allow_nan=False).encode("utf-8")
    digest = sha256(data)
    reserve_space(destination.parent, len(data) + 65536)
    with TemporaryDirectory(prefix=".verdict-export-", dir=destination.parent) as staging:
        stage = Path(staging) / "snapshot"
        stage.touch(mode=0o600)
        stage.write_bytes(data)
        read_snapshot(stage, digest)
        os.link(stage, destination)
    return digest


def restore_store(snapshot, destination):
    require_fresh(destination)
    reviews = sorted(snapshot["reviews"], key=lambda review: review["state"]["number"])
    size = sum(
        len(json.dumps(review["state"]))
        + 65536
        + sum(len(file["base64"]) + 65536 for file in review["files"].values())
        for review in reviews
    )
    reserve_space(destination.parent, size + 65536)
    with TemporaryDirectory(prefix=".verdict-restore-", dir=destination.parent) as staging:
        stage = Path(staging)
        reviews_dir = stage / "reviews"
        reviews_dir.mkdir()
        (stage / "last-number").write_text(str(snapshot["lastNumber"]))
        for review in reviews:
            state = review["state"] | {"waiters": mini_waiters(review["state"]["waiters"])}
            folder = reviews_dir / state["id"]
            write_files(folder / "files", decode_files(review["files"]))
            (folder / "state.json").write_text(json.dumps(state, allow_nan=False), encoding="utf-8")
        # Re-encoding the staged files compares their exact bytes and hashes.
        require(read_store(stage) == (snapshot | {"reviews": reviews}), "staged store differs")
        publish_directory(stage, destination)


def run(args):
    try:
        if args.command == "export":
            require(args.fenced, "confirm the source is stopped and fenced with --fenced")
            snapshot, digest = export_store(args.store, args.snapshot)
        else:
            if args.command == "restore":
                require(
                    args.inactive, "confirm the destination will remain inactive with --inactive"
                )
            snapshot, digest = read_snapshot(args.snapshot, args.sha256)
            if args.command == "restore":
                restore_store(snapshot, args.store)
    except (OSError, ValueError, RecursionError) as err:
        print(f"verdict {args.command}: {err}", file=sys.stderr)
        return 1
    print(
        json.dumps(
            {
                "reviews": len(snapshot["reviews"]),
                "lastNumber": snapshot["lastNumber"],
                "sha256": digest,
            }
        )
    )
    return 0
