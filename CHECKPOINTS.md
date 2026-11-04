# Whole-cycle PAPER checkpoints

## Authoritative state
The active version is selected by `.atlas_checkpoints/CURRENT.json`.
It references a complete immutable bundle in `.atlas_checkpoints/objects/`.
Each bundle contains exact file bytes, SHA-256 checksums, cohort identity and a
ledger of successfully applied logical cycle IDs.

The familiar state/dashboard/log paths remain compatibility mirrors. Supported
production entrypoints finish synchronizing those mirrors before returning;
the workflow verifies the complete checkpoint again before staging any state.

## Supported entrypoints
- `python atlas_multi_runner.py`: isolated crypto SIGNAL/STOP_ONLY phase.
- `python atlas_sp500_runner.py`: isolated ETF demo phase.
- `python atlas_checkpoint.py verify`: verify/repair an interrupted promotion;
  no market calls and no trading-cycle execution.
- Explicit local retry: `python atlas_checkpoint.py crypto --cycle-id MY_ID`.
  Reuse the SAME ID for retries of that logical phase. A new ID is a new phase.
- In GitHub Actions, IDs derive from run ID + run attempt + phase + cycle mode,
  so the existing shell retries share an ID automatically.

Calling a runner's Python `main()` directly bypasses isolation; reserve that
interface for controlled tests. Do not run legacy single-account runners in
the production working tree.

## Normal execution
1. Acquire a process lock.
2. Bootstrap once from the existing, structurally coherent cohort; never blank
   or reset any account. Later executions use the selected bundle.
3. Copy the complete selected runtime state to a unique isolated staging folder.
   Read the current private control file separately from the source checkout.
4. Execute unchanged strategy/valuation code in staging.
5. Validate JSON/JSONL, all account IDs/cohorts, holdings/counts/cash agreement
   with the public summary, ETF summary agreement and immutable archives.
6. Check that original runtime files, private controls and source revision did
   not change while the phase was isolated.
7. Write a complete new bundle and recovery journal. Atomically replace CURRENT.
8. Synchronize compatibility mirrors; clear journal. Keep current and previous
   bundle in the working tree. Older versions remain in Git history.
9. Verify again before the workflow stages state. Publish through the existing
   guarded Git push helper, without force-push or merging divergent state.

## Interruption semantics
- Before CURRENT activation: official state is unchanged; discard the attempt.
- After activation: the complete new bundle is authoritative. On retry, finish
  mirror synchronization and do not recalculate an already applied cycle.
- Mid-mirror recovery accepts only each file's recorded old or new checksum.
  Any third value, unknown runtime file or changed source revision stops recovery
  without overwriting it.
- Missing/corrupt selected bundles, pointers or unexpected external edits fail
  closed. No automatic fallback to a potentially older financial state.
- If the very first bootstrap pointer write fails, an identical unused bootstrap
  bundle can be adopted only after full validation.
- Readers needing version consistency should call `read_checkpoint(root)` once
  and use its returned in-memory files. It pins one version under the lock;
  independent reads of legacy mirrors during an interrupted process are not
  an authoritative snapshot.

## ETF behavior
The ETF phase remains independently optional as before. A feed failure preserves
the prior ETF state together with the completed crypto checkpoint. An interrupted
activated ETF phase must be recovered/verified before any checkpoint is committed.
No strategy, fee, size, risk, promotion or learning parameter changes.

## Persistence boundaries
Git commits publish the selected checkpoint and mirrors as one repository version.
Private-state and public-dashboard publication are separate remote operations;
a dashboard outage can still leave public data stale. External notification
delivery is outside the state transaction and is not claimed to be exactly-once.

Bundles include private paper state and logs: keep them in the private repo.
Staging, lock files and recovery journals are ignored by Git. A process killed
without cleanup can leave an ignored staging folder; it is not adopted as state.
Only current/previous completed bundles are kept in the working tree; Git history
retains older committed checkpoints. Monitor repository growth.

Do not edit state/archives/mirrors manually behind CURRENT. Private
`atlas_control.json` remains a separate supported input, not frozen in a bundle.
Manual reconciliation of external state edits requires review; never delete
CURRENT to bypass a conflict.

## Tests
```text
python -m unittest discover -s tests -p "test_*.py" -v
python -m py_compile atlas_checkpoint.py atlas_storage.py atlas_multi_runner.py atlas_sp500_runner.py
```
Offline tests include pre/post-activation failure, mirror interruption, process
termination, partial account writes, duplicate retries, external edits, cohort
reset prevention, archive preservation, concurrent readers and binary fidelity.

