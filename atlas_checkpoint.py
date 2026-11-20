"""Whole-cycle PAPER checkpoints, with isolated attempts and guarded recovery.

CURRENT.json selects a complete immutable bundle. Legacy paths are mirrors;
only a successful mirror synchronization lets workflow publication proceed.
No strategy, valuation, execution or risk logic is implemented here.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import importlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

from atlas_storage import atomic_write_bytes

STORE = ".atlas_checkpoints"
VERSION = 1
EXACT = {
    "state.json", "events_strategies.jsonl", "failures.jsonl", "STATUS_STRATEGIES.md",
    "dashboard/strategies.json", "dashboard/sp500.json", "dashboard/equity_history.json",
    "dashboard/notifications.json", "sp500_demo/state.json",
    "bluechip_demo/state.json", "dashboard/bluechip.json",
}
DIRECTORIES = ("strategy_states", "pilot_archive")


class CheckpointError(RuntimeError):
    pass


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encode(value):
    return (json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")


def json_value(data):
    return json.loads(data.decode("utf-8"), parse_constant=lambda value: (_ for _ in ()).throw(CheckpointError("Non-finite JSON value")))


def safe_path(root, relative):
    parts = PurePosixPath(relative).parts
    if not parts or PurePosixPath(relative).is_absolute() or ".." in parts or "\\" in relative:
        raise CheckpointError("Unsafe checkpoint path")
    path = root.joinpath(*parts)
    if path.is_symlink() or not path.resolve().is_relative_to(root):
        raise CheckpointError("Checkpoint path escapes its workspace")
    return path


def runtime_path(relative):
    if relative in EXACT:
        return True
    parts = PurePosixPath(relative).parts
    return len(parts) == 2 and parts[0] in DIRECTORIES and parts[1].endswith(".json")


def collect(root):
    paths = {name for name in EXACT if safe_path(root, name).is_file()}
    for directory in DIRECTORIES:
        base = safe_path(root, directory)
        if base.exists():
            for path in base.glob("*.json"):
                relative = path.relative_to(root).as_posix()
                safe_path(root, relative)
                paths.add(relative)
    return {name: safe_path(root, name).read_bytes() for name in sorted(paths)}


def hashes(files):
    return {name: digest(data) for name, data in files.items()}


def finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def validate(files):
    """Validate structure and cross-file counts, never recalculate trade prices."""
    for name, data in files.items():
        if not runtime_path(name):
            raise CheckpointError("Unexpected runtime file")
        if name.endswith(".json"):
            json_value(data)
        elif name.endswith(".jsonl"):
            for line in data.splitlines():
                if line.strip():
                    json_value(line)
    if "dashboard/strategies.json" not in files or "state.json" not in files:
        raise CheckpointError("A complete existing paper cohort is required")
    payload = json_value(files["dashboard/strategies.json"])
    summaries = payload.get("strategies")
    if not isinstance(summaries, list) or not summaries or payload.get("paper_only") is not True:
        raise CheckpointError("Invalid PAPER summary")
    cohort = payload.get("test_plan_id")
    if not isinstance(cohort, str) or not cohort:
        raise CheckpointError("Missing cohort identity")
    accounts = {}
    for name, data in files.items():
        if name == "state.json" or name.startswith("strategy_states/"):
            state = json_value(data)
            identifier = state.get("strategy_id")
            if not isinstance(identifier, str) or identifier in accounts:
                raise CheckpointError("Missing or duplicate model identity")
            if state.get("test_plan_id") != cohort:
                raise CheckpointError("Account cohort mismatch")
            if not finite(state.get("cash")) or not finite(state.get("initial_capital")):
                raise CheckpointError("Invalid account balance")
            if not isinstance(state.get("positions"), dict) or not isinstance(state.get("trades"), list):
                raise CheckpointError("Incomplete account state")
            accounts[identifier] = state
    ids = [row.get("id") for row in summaries if isinstance(row, dict)]
    if len(ids) != len(summaries) or len(ids) != len(set(ids)) or set(ids) != set(accounts):
        raise CheckpointError("Summary and account model sets differ")
    if payload.get("strategy_count", len(ids)) != len(ids):
        raise CheckpointError("Summary model count mismatch")
    for row in summaries:
        state = accounts[row["id"]]
        if row.get("cash") != state["cash"] or not finite(row.get("equity")):
            raise CheckpointError("Summary/account balance mismatch")
        if row.get("closed_trades") != len(state["trades"]) or row.get("open_positions") != len(state["positions"]):
            raise CheckpointError("Summary/account trade count mismatch")
        positions = row.get("positions")
        if not isinstance(positions, list) or {p.get("symbol") for p in positions} != set(state["positions"]):
            raise CheckpointError("Summary/account holdings mismatch")
        for position in positions:
            original = state["positions"][position["symbol"]]
            if any(position.get(key) != original.get(key) for key in ("qty", "entry_price", "entry_ts")):
                raise CheckpointError("Summary/account position mismatch")
    sleeve = "sp500_demo/state.json"
    demo_output = "dashboard/sp500.json"
    if (sleeve in files) != (demo_output in files):
        raise CheckpointError("Incomplete ETF demo output pair")
    if sleeve in files:
        state, output = json_value(files[sleeve]), json_value(files[demo_output])
        if output.get("paper_only") is not True or output.get("real_trading_enabled") is not False:
            raise CheckpointError("Invalid ETF paper boundary")
        if output.get("cash") != state.get("cash") or output.get("position") != state.get("position"):
            raise CheckpointError("ETF state/summary mismatch")
        if output.get("trades") != state.get("trades", [])[-10:][::-1]:
            raise CheckpointError("ETF trade history mismatch")
    sleeve = "bluechip_demo/state.json"
    demo_output = "dashboard/bluechip.json"
    if (sleeve in files) != (demo_output in files):
        raise CheckpointError("Incomplete blue-chip demo output pair")
    if sleeve in files:
        state, output = json_value(files[sleeve]), json_value(files[demo_output])
        if output.get("paper_only") is not True or output.get("real_trading_enabled") is not False:
            raise CheckpointError("Invalid blue-chip paper boundary")
        if output.get("cash") != state.get("cash") or output.get("positions") != state.get("positions"):
            raise CheckpointError("Blue-chip state/summary mismatch")
        if output.get("trades") != state.get("trades", [])[-10:][::-1]:
            raise CheckpointError("Blue-chip trade history mismatch")
    return cohort


def revision(root):
    try:
        result = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=root,
                                capture_output=True, text=True, timeout=10)
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


@contextmanager
def lock(root):
    path = safe_path(root, STORE + "/lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as stream:
        if os.name == "nt":
            import msvcrt
            if os.fstat(stream.fileno()).st_size == 0:
                stream.write(b"0")
                stream.flush()
            stream.seek(0)
            msvcrt.locking(stream.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def pointer(root):
    path = safe_path(root, STORE + "/CURRENT.json")
    return json_value(path.read_bytes()) if path.exists() else None


def reference(value):
    return {"id": value["id"], "sha256": value["sha256"]} if value else None


def object_path(root, ref):
    if not isinstance(ref, dict) or not re.fullmatch(r"[a-f0-9]{32}", str(ref.get("id", ""))):
        raise CheckpointError("Invalid checkpoint identifier")
    return safe_path(root, STORE + "/objects/" + ref["id"] + ".json")


def load(root, ref):
    data = object_path(root, ref).read_bytes()
    if digest(data) != ref.get("sha256"):
        raise CheckpointError("Checkpoint checksum mismatch")
    value = json_value(data)
    if value.get("version") != VERSION or value.get("id") != ref["id"]:
        raise CheckpointError("Checkpoint version/identity mismatch")
    files, expected = value.get("files"), value.get("hashes")
    if not isinstance(files, dict) or not isinstance(expected, dict) or set(files) != set(expected):
        raise CheckpointError("Invalid checkpoint manifest")
    decoded = {}
    for name, content in files.items():
        if not runtime_path(name):
            raise CheckpointError("Unsupported checkpoint output path")
        safe_path(root, name)
        decoded[name] = base64.b64decode(content, validate=True)
        if digest(decoded[name]) != expected[name]:
            raise CheckpointError("Runtime checksum mismatch")
    if validate(decoded) != value.get("cohort"):
        raise CheckpointError("Checkpoint cohort mismatch")
    if not isinstance(value.get("applied_cycles"), list):
        raise CheckpointError("Invalid applied-cycle ledger")
    value["decoded"] = decoded
    return value


def store(root, files, cycle_id, applied, source):
    cohort = validate(files)
    value = {
        "version": VERSION, "id": uuid.uuid4().hex, "cycle_id": cycle_id,
        "cohort": cohort, "source_revision": source, "applied_cycles": applied,
        "hashes": hashes(files),
        "files": {name: base64.b64encode(data).decode("ascii") for name, data in files.items()},
    }
    data = encode(value)
    ref = {"id": value["id"], "sha256": digest(data)}
    atomic_write_bytes(object_path(root, ref), data)
    return ref


def matches(root, snapshot):
    return hashes(collect(root)) == snapshot["hashes"]


def prune(root, current):
    keep = {current["id"]}
    if current.get("previous"):
        keep.add(current["previous"]["id"])
    directory = safe_path(root, STORE + "/objects")
    for path in directory.glob("*.json"):
        if path.stem not in keep and re.fullmatch(r"[a-f0-9]{32}", path.stem):
            if path.resolve().parent != directory.resolve() or path.is_symlink():
                raise CheckpointError("Unsafe checkpoint cleanup target")
            try:
                path.unlink()
            except OSError:
                # Old snapshots are not authoritative; failed cleanup is harmless.
                pass


def synchronize(root, current, fault=None):
    pending_path = safe_path(root, STORE + "/pending.json")
    snapshot = load(root, current)
    if not pending_path.exists():
        if not matches(root, snapshot):
            raise CheckpointError("Runtime files changed outside the checkpoint; refusing automatic overwrite")
        return snapshot
    pending = json_value(pending_path.read_bytes())
    if pending.get("target") != reference(current):
        if not matches(root, snapshot):
            raise CheckpointError("Unactivated journal conflicts with runtime state")
        pending_path.unlink()
        return snapshot
    actual = hashes(collect(root))
    if actual != snapshot["hashes"]:
        if pending.get("source_revision") != revision(root):
            raise CheckpointError("Source revision changed during incomplete promotion")
        before = pending.get("before")
        if not isinstance(before, dict) or not set(actual).issubset(set(snapshot["hashes"])):
            raise CheckpointError("Unexpected runtime files during recovery")
        # Inspect every target before writing ANY mirror; never overwrite a
        # third value introduced by another actor after the interruption.
        for name, expected in snapshot["hashes"].items():
            if actual.get(name) not in {before.get(name), expected}:
                raise CheckpointError("External runtime edit detected during recovery")
        for name, data in snapshot["decoded"].items():
            if actual.get(name) != snapshot["hashes"][name]:
                atomic_write_bytes(safe_path(root, name), data)
                if fault:
                    fault("mirror:" + name)
        if not matches(root, snapshot):
            raise CheckpointError("Mirror validation failed")
    pending_path.unlink()
    return snapshot


def bootstrap(root):
    current = pointer(root)
    if current is not None:
        synchronize(root, current)
        return current
    objects = safe_path(root, STORE + "/objects")
    orphan_bootstraps = []
    for path in objects.glob("*.json"):
        ref = {"id": path.stem, "sha256": digest(path.read_bytes())}
        saved = load(root, ref)
        if saved.get("cycle_id") != "bootstrap" or saved["applied_cycles"] or not matches(root, saved):
            raise CheckpointError("Current pointer missing after initialization; refusing to adopt or reset state")
        orphan_bootstraps.append(ref)
    if orphan_bootstraps:
        ref = orphan_bootstraps[0]
        atomic_write_bytes(safe_path(root, STORE + "/CURRENT.json"), encode(ref))
        return ref
    files = collect(root)
    ref = store(root, files, "bootstrap", [], revision(root))
    # Initial activation adopts the existing complete cohort, never a blank state.
    atomic_write_bytes(safe_path(root, STORE + "/CURRENT.json"), encode(ref))
    return ref


def read_checkpoint(root):
    """Return a complete in-memory version pinned under the process lock."""
    root = Path(root).resolve()
    with lock(root):
        current = bootstrap(root)
        snapshot = synchronize(root, current)
        prune(root, current)
        return {"id": current["id"], "cohort": snapshot["cohort"],
                "files": dict(snapshot["decoded"]), "applied_cycles": list(snapshot["applied_cycles"])}


def run_checkpoint(root, cycle_id, operation, *, fault=None):
    root = Path(root).resolve()
    if not isinstance(cycle_id, str) or not cycle_id or len(cycle_id) > 240:
        raise CheckpointError("A stable cycle identifier is required")
    with lock(root):
        current = bootstrap(root)
        previous = synchronize(root, current)
        if cycle_id in previous["applied_cycles"]:
            prune(root, current)
            print("Checkpoint cycle already applied; only mirror recovery was required")
            return {"id": current["id"], "reused": True}
        before = dict(previous["hashes"])
        config_path = safe_path(root, "atlas_control.json")
        config = config_path.read_bytes() if config_path.exists() else None
        source = revision(root)
        stage_parent = safe_path(root, STORE + "/staging")
        stage_parent.mkdir(parents=True, exist_ok=True)
        stage = Path(tempfile.mkdtemp(prefix="run-", dir=stage_parent)).resolve()
        if stage.parent != stage_parent.resolve():
            raise CheckpointError("Unsafe staging workspace")
        try:
            for name, data in previous["decoded"].items():
                target = safe_path(stage, name)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
            if config is not None:
                (stage / "atlas_control.json").write_bytes(config)
            old_directory = Path.cwd()
            try:
                os.chdir(stage)
                operation()
            finally:
                os.chdir(old_directory)
            files = collect(stage)
            if validate(files) != previous["cohort"]:
                raise CheckpointError("A cycle cannot change the active cohort")
            if not set(previous["decoded"]).issubset(files):
                raise CheckpointError("Runtime files cannot disappear within a cycle")
            for name, data in previous["decoded"].items():
                if name.startswith("pilot_archive/") and files[name] != data:
                    raise CheckpointError("Existing pilot archives cannot be rewritten")
            if hashes(collect(root)) != before or revision(root) != source:
                raise CheckpointError("Runtime/source changed while the cycle was isolated")
            if (config_path.read_bytes() if config_path.exists() else None) != config:
                raise CheckpointError("Private controls changed during the cycle")
            ref = store(root, files, cycle_id, previous["applied_cycles"] + [cycle_id], source)
            pending = {"version": VERSION, "target": ref, "before": before, "source_revision": source}
            atomic_write_bytes(safe_path(root, STORE + "/pending.json"), encode(pending))
            if fault:
                fault("before_activate")
            selected = {**ref, "previous": reference(current)}
            atomic_write_bytes(safe_path(root, STORE + "/CURRENT.json"), encode(selected))
            if fault:
                fault("after_activate")
            synchronize(root, selected, fault)
            prune(root, selected)
            print("Whole-cycle checkpoint activated and compatibility outputs synchronized")
            return {"id": selected["id"], "reused": False}
        finally:
            # Only the unique, verified workspace created by this invocation.
            if stage.parent == stage_parent.resolve() and stage.name.startswith("run-") and not stage.is_symlink():
                try:
                    shutil.rmtree(stage)
                except OSError:
                    # Cleanup failure does not undo an already active checkpoint.
                    pass


def cli_main(arguments=None):
    parser = argparse.ArgumentParser(description="Run one isolated PAPER checkpoint phase")
    parser.add_argument("phase", choices=("crypto", "sp500", "bluechip", "verify"))
    parser.add_argument("--cycle-id", help="Stable identifier for local retries")
    args = parser.parse_args(arguments)
    root = Path.cwd().resolve()
    if args.phase == "verify":
        try:
            snapshot = read_checkpoint(root)
            print("Complete checkpoint verified: " + snapshot["id"])
            return 0
        except Exception as error:
            print("Checkpoint verification failed: " + type(error).__name__ + ": " + str(error))
            return 1
    run = os.environ.get("GITHUB_RUN_ID")
    attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    identity = args.cycle_id or ("github:" + run + ":" + attempt if run else "local:" + uuid.uuid4().hex)
    mode = os.environ.get("ATLAS_CYCLE_MODE", "SIGNAL").upper() if args.phase == "crypto" else "DEMO"
    cycle_id = identity + ":" + args.phase + ":" + mode
    def operation():
        name = {"crypto": "atlas_multi_runner", "sp500": "atlas_sp500_runner",
                "bluechip": "atlas_bluechip_runner"}[args.phase]
        importlib.import_module(name).main()
    try:
        result = run_checkpoint(root, cycle_id, operation)
        print("Checkpoint ID: " + result["id"])
        return 0
    except Exception as error:
        print("Checkpoint phase failed safely: " + type(error).__name__ + ": " + str(error))
        return 1


if __name__ == "__main__":
    raise SystemExit(cli_main())
