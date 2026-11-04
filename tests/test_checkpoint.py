"""Whole-cycle failure tests using disposable accounts, no market requests."""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(MODULE_ROOT))
import atlas_checkpoint as cp
from atlas_storage import atomic_write_bytes


def write(root, name, value):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False) + "\n", encoding="utf-8")


def seed(root):
    summaries = []
    for index in range(7):
        identifier = "baseline_breakout" if index == 0 else "model" + str(index)
        name = "state.json" if index == 0 else "strategy_states/" + identifier + ".json"
        state = {"strategy_id": identifier, "test_plan_id": "frozen-test", "cash": 1000.,
                 "initial_capital": 1000., "positions": {}, "trades": []}
        write(root, name, state)
        summaries.append({"id": identifier, "cash": 1000., "equity": 1000.,
                          "open_positions": 0, "closed_trades": 0, "positions": []})
    write(root, "dashboard/strategies.json", {"paper_only": True, "test_plan_id": "frozen-test",
                                             "strategy_count": 7, "strategies": summaries})
    write(root, "dashboard/notifications.json", [])
    write(root, "dashboard/equity_history.json", {"points": []})
    write(root, "pilot_archive/preserved.json", {"archived": True})
    write(root, "atlas_control.json", {"paper_entries_enabled": True})
    write(root, "sp500_demo/state.json", {"cash": 200., "position": None, "trades": []})
    write(root, "dashboard/sp500.json", {"paper_only": True, "real_trading_enabled": False,
                                        "cash": 200., "position": None, "trades": []})
    (root / "events_strategies.jsonl").write_bytes(b'{"kind":"old"}\n')
    return cp.collect(root)


def advance():
    root = Path.cwd()
    payload = json.loads((root / "dashboard/strategies.json").read_text(encoding="utf-8"))
    for row in payload["strategies"]:
        name = "state.json" if row["id"] == "baseline_breakout" else "strategy_states/" + row["id"] + ".json"
        state = json.loads((root / name).read_text(encoding="utf-8"))
        state["cash"] += 1
        state["trades"].append({"symbol": "BTC", "pnl": 1.})
        write(root, name, state)
        row.update(cash=state["cash"], equity=state["cash"], closed_trades=len(state["trades"]))
    write(root, "dashboard/strategies.json", payload)
    with (root / "events_strategies.jsonl").open("ab") as stream:
        stream.write(b'{"kind":"completed"}\n')
    write(root, "dashboard/equity_history.json", {"points": [{"total": sum(r["equity"] for r in payload["strategies"])}]})


class SimulatedDeath(BaseException):
    pass


class CheckpointTests(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(self.scratch.cleanup)
        self.root = Path(self.scratch.name).resolve()
        self.original = seed(self.root)

    def assert_balances(self, value):
        snapshot = cp.read_checkpoint(self.root)
        accounts = [cp.json_value(data) for name, data in snapshot["files"].items()
                    if name == "state.json" or name.startswith("strategy_states/")]
        self.assertEqual(len(accounts), 7)
        self.assertEqual([s["cash"] for s in accounts], [value] * 7)

    def test_bootstrap_preserves_existing_bytes(self):
        snap = cp.read_checkpoint(self.root)
        self.assertEqual(snap["files"], self.original)
        self.assertEqual(cp.collect(self.root), self.original)
        self.assertEqual(snap["applied_cycles"], [])

    def test_success_is_one_complete_checkpoint(self):
        result = cp.run_checkpoint(self.root, "run:crypto:SIGNAL", advance)
        self.assertFalse(result["reused"])
        self.assert_balances(1001.)
        snapshot = cp.read_checkpoint(self.root)
        self.assertEqual(snapshot["files"], cp.collect(self.root))
        self.assertEqual(snapshot["applied_cycles"], ["run:crypto:SIGNAL"])

    def test_failed_partial_account_update_is_discarded(self):
        def broken():
            write(Path.cwd(), "state.json", {"cash": 0})
            with Path("events_strategies.jsonl").open("ab") as log:
                log.write(b'{"kind":"must-not-commit"}\n')
            raise RuntimeError("market read failed")
        with self.assertRaises(RuntimeError):
            cp.run_checkpoint(self.root, "same-cycle", broken)
        self.assertEqual(cp.collect(self.root), self.original)
        cp.run_checkpoint(self.root, "same-cycle", advance)
        self.assert_balances(1001.)
        self.assertEqual(cp.collect(self.root)["events_strategies.jsonl"].count(b"completed"), 1)

    def test_failure_before_activation_keeps_previous_version(self):
        def fault(phase):
            if phase == "before_activate":
                raise SimulatedDeath()
        with self.assertRaises(SimulatedDeath):
            cp.run_checkpoint(self.root, "cycle", advance, fault=fault)
        self.assertEqual(cp.collect(self.root), self.original)
        self.assert_balances(1000.)
        cp.run_checkpoint(self.root, "cycle", advance)
        self.assert_balances(1001.)

    def test_failure_after_activation_recovers_without_rerunning(self):
        calls = []
        def operation():
            calls.append(True)
            advance()
        def fault(phase):
            if phase == "after_activate":
                raise SimulatedDeath()
        with self.assertRaises(SimulatedDeath):
            cp.run_checkpoint(self.root, "cycle", operation, fault=fault)
        self.assertEqual(cp.collect(self.root), self.original)
        result = cp.run_checkpoint(self.root, "cycle", operation)
        self.assertTrue(result["reused"])
        self.assertEqual(calls, [True])
        self.assert_balances(1001.)

    def test_interrupted_mirror_is_completed_from_selected_bundle(self):
        def fault(phase):
            if phase.startswith("mirror:"):
                raise SimulatedDeath()
        with self.assertRaises(SimulatedDeath):
            cp.run_checkpoint(self.root, "cycle", advance, fault=fault)
        current = cp.pointer(self.root)
        selected = cp.load(self.root, current)
        self.assertNotEqual(cp.hashes(cp.collect(self.root)), selected["hashes"])
        self.assert_balances(1001.)
        self.assertEqual(cp.hashes(cp.collect(self.root)), selected["hashes"])
        result = cp.run_checkpoint(self.root, "cycle", lambda: self.fail("Trade cycle repeated"))
        self.assertTrue(result["reused"])

    def test_newer_external_state_is_not_overwritten_during_recovery(self):
        def fault(phase):
            if phase == "after_activate":
                raise SimulatedDeath()
        with self.assertRaises(SimulatedDeath):
            cp.run_checkpoint(self.root, "cycle", advance, fault=fault)
        state = cp.json_value((self.root / "state.json").read_bytes())
        state["cash"] = 1234.
        write(self.root, "state.json", state)
        before = cp.collect(self.root)
        with self.assertRaises(cp.CheckpointError):
            cp.read_checkpoint(self.root)
        self.assertEqual(cp.collect(self.root), before)

    def test_external_edit_without_journal_is_rejected(self):
        cp.read_checkpoint(self.root)
        state = cp.json_value((self.root / "state.json").read_bytes())
        state["cash"] = 999.
        write(self.root, "state.json", state)
        before = cp.collect(self.root)
        with self.assertRaises(cp.CheckpointError):
            cp.run_checkpoint(self.root, "cycle", advance)
        self.assertEqual(cp.collect(self.root), before)

    def test_unknown_input_change_aborts_activation(self):
        def operation():
            advance()
            write(self.root, "atlas_control.json", {"paper_entries_enabled": False})
        with self.assertRaises(cp.CheckpointError):
            cp.run_checkpoint(self.root, "cycle", operation)
        self.assertEqual(cp.collect(self.root), self.original)
        self.assertFalse(cp.json_value((self.root / "atlas_control.json").read_bytes())["paper_entries_enabled"])

    def test_immutable_archives_are_preserved(self):
        def operation():
            advance()
            write(Path.cwd(), "pilot_archive/preserved.json", {"rewritten": True})
        with self.assertRaises(cp.CheckpointError):
            cp.run_checkpoint(self.root, "cycle", operation)
        self.assertEqual(cp.collect(self.root), self.original)

    def test_corrupt_staged_json_never_becomes_current(self):
        def operation():
            advance()
            Path("state.json").write_bytes(b'{"cash":')
        with self.assertRaises((ValueError, cp.CheckpointError)):
            cp.run_checkpoint(self.root, "cycle", operation)
        self.assertEqual(cp.collect(self.root), self.original)

    def test_missing_account_never_becomes_current(self):
        def operation():
            advance()
            Path("strategy_states/model6.json").unlink()
        with self.assertRaises(cp.CheckpointError):
            cp.run_checkpoint(self.root, "cycle", operation)
        self.assertEqual(cp.collect(self.root), self.original)

    def test_cohort_cannot_be_reset(self):
        def operation():
            advance()
            for path in [Path("state.json"), *Path("strategy_states").glob("*.json"), Path("dashboard/strategies.json")]:
                value = cp.json_value(path.read_bytes())
                value["test_plan_id"] = "different-cohort"
                path.write_bytes(cp.encode(value))
        with self.assertRaises(cp.CheckpointError):
            cp.run_checkpoint(self.root, "cycle", operation)
        self.assertEqual(cp.collect(self.root), self.original)

    def test_old_cycle_retries_do_not_roll_back_newer_successes(self):
        for cycle in ("one", "two", "three"):
            cp.run_checkpoint(self.root, cycle, advance)
        current = cp.pointer(self.root)
        result = cp.run_checkpoint(self.root, "one", lambda: self.fail("Old cycle repeated"))
        self.assertEqual(result["id"], current["id"])
        self.assert_balances(1003.)
        self.assertEqual(len(list((self.root / cp.STORE / "objects").glob("*.json"))), 2)

    def test_selected_object_checksum_failure_does_not_reset_state(self):
        cp.read_checkpoint(self.root)
        cp.object_path(self.root, cp.pointer(self.root)).write_bytes(b"corrupt")
        with self.assertRaises(cp.CheckpointError):
            cp.read_checkpoint(self.root)
        self.assertEqual(cp.collect(self.root), self.original)

    def test_etf_failure_preserves_complete_crypto_checkpoint(self):
        cp.run_checkpoint(self.root, "crypto", advance)
        after_crypto = cp.collect(self.root)
        def failed_sleeve():
            write(Path.cwd(), "sp500_demo/state.json", {"cash": 0})
            raise RuntimeError("ETF feed unavailable")
        with self.assertRaises(RuntimeError):
            cp.run_checkpoint(self.root, "sp500", failed_sleeve)
        self.assertEqual(cp.collect(self.root), after_crypto)
        self.assert_balances(1001.)

    def test_real_process_exit_after_activation_is_recovered(self):
        code = (
            "import os,sys;sys.path.insert(0,sys.argv[1]);"
            "sys.path.insert(0,sys.argv[2]);"
            "import atlas_checkpoint as cp;from test_checkpoint import advance;"
            "cp.run_checkpoint(sys.argv[3], 'child-cycle', advance,"
            "fault=lambda phase:os._exit(23) if phase=='after_activate' else None)"
        )
        child = subprocess.run([sys.executable, "-c", code, str(MODULE_ROOT),
                                str(Path(__file__).resolve().parent), str(self.root)],
                               capture_output=True, timeout=30)
        self.assertEqual(child.returncode, 23, child.stderr)
        self.assertEqual(cp.collect(self.root), self.original)
        result = cp.run_checkpoint(self.root, "child-cycle", lambda: self.fail("Child operation repeated"))
        self.assertTrue(result["reused"])
        self.assert_balances(1001.)

    def test_binary_mirrors_preserve_line_endings(self):
        original = self.original["events_strategies.jsonl"].replace(b"\n", b"\r\n")
        (self.root / "events_strategies.jsonl").write_bytes(original)
        snapshot = cp.read_checkpoint(self.root)
        self.assertEqual(snapshot["files"]["events_strategies.jsonl"], original)
        binary = self.root / "binary-copy"
        atomic_write_bytes(binary, original)
        self.assertEqual(binary.read_bytes(), original)

    def test_missing_current_after_success_does_not_bootstrap_old_mirrors(self):
        cp.run_checkpoint(self.root, "complete", advance)
        (self.root / cp.STORE / "CURRENT.json").unlink()
        before = cp.collect(self.root)
        with self.assertRaises(cp.CheckpointError):
            cp.read_checkpoint(self.root)
        self.assertEqual(cp.collect(self.root), before)

    def test_interrupted_initial_pointer_write_can_adopt_only_identical_bootstrap(self):
        original_write = cp.atomic_write_bytes
        def fail_current(path, data):
            if Path(path).name == "CURRENT.json":
                raise OSError("initial pointer write failed")
            return original_write(path, data)
        with patch.object(cp, "atomic_write_bytes", fail_current):
            with self.assertRaises(OSError):
                cp.read_checkpoint(self.root)
        self.assertEqual(cp.collect(self.root), self.original)
        self.assertEqual(cp.read_checkpoint(self.root)["files"], self.original)

    def test_verify_recovers_activated_etf_phase_before_publication(self):
        cp.run_checkpoint(self.root, "crypto", advance)
        def sleeve():
            state = cp.json_value(Path("sp500_demo/state.json").read_bytes())
            output = cp.json_value(Path("dashboard/sp500.json").read_bytes())
            state["cash"] = output["cash"] = 199.
            write(Path.cwd(), "sp500_demo/state.json", state)
            write(Path.cwd(), "dashboard/sp500.json", output)
        def fault(phase):
            if phase == "after_activate":
                raise SimulatedDeath()
        with self.assertRaises(SimulatedDeath):
            cp.run_checkpoint(self.root, "sp500", sleeve, fault=fault)
        old_directory = Path.cwd()
        try:
            os.chdir(self.root)
            self.assertEqual(cp.cli_main(["verify"]), 0)
        finally:
            os.chdir(old_directory)
        self.assertEqual(cp.json_value((self.root / "sp500_demo/state.json").read_bytes())["cash"], 199.)
        self.assert_balances(1001.)

    def test_reader_keeps_one_immutable_in_memory_version(self):
        old = cp.read_checkpoint(self.root)
        cp.run_checkpoint(self.root, "one", advance)
        cp.run_checkpoint(self.root, "two", advance)
        self.assertEqual(old["files"], self.original)
        self.assert_balances(1002.)

    def test_summary_mismatch_is_not_activated(self):
        def operation():
            advance()
            payload = cp.json_value(Path("dashboard/strategies.json").read_bytes())
            payload["strategies"][0]["cash"] = 0.
            write(Path.cwd(), "dashboard/strategies.json", payload)
        with self.assertRaises(cp.CheckpointError):
            cp.run_checkpoint(self.root, "cycle", operation)
        self.assertEqual(cp.collect(self.root), self.original)

    def test_source_revision_change_aborts_commit(self):
        source = ["old"]
        def operation():
            advance()
            source[0] = "new"
        with patch.object(cp, "revision", side_effect=lambda root: source[0]):
            with self.assertRaises(cp.CheckpointError):
                cp.run_checkpoint(self.root, "cycle", operation)
        self.assertEqual(cp.collect(self.root), self.original)

    def test_manifest_paths_cannot_escape_workspace(self):
        with self.assertRaises(cp.CheckpointError):
            cp.safe_path(self.root, "../state.json")
        with self.assertRaises(cp.CheckpointError):
            cp.safe_path(self.root, "strategy_states/../../other.json")

    def test_concurrent_reader_waits_for_a_complete_cycle(self):
        code = (
            "import sys,time;from pathlib import Path;"
            "sys.path.insert(0,sys.argv[1]);sys.path.insert(0,sys.argv[2]);"
            "import atlas_checkpoint as cp;from test_checkpoint import advance;"
            "ready=Path(sys.argv[3])/'reader-ready';"
            "operation=lambda:(ready.write_text('ready'),time.sleep(.6),advance());"
            "cp.run_checkpoint(sys.argv[3], 'concurrent', operation)"
        )
        child = subprocess.Popen([sys.executable, "-c", code, str(MODULE_ROOT),
                                  str(Path(__file__).resolve().parent), str(self.root)],
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 10
            while not (self.root / "reader-ready").exists() and time.monotonic() < deadline:
                if child.poll() is not None:
                    break
                time.sleep(.01)
            self.assertTrue((self.root / "reader-ready").exists())
            self.assert_balances(1001.)
            out, err = child.communicate(timeout=15)
            self.assertEqual(child.returncode, 0, err)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=5)
            if child.stdout:
                child.stdout.close()
            if child.stderr:
                child.stderr.close()


if __name__ == "__main__":
    unittest.main()
