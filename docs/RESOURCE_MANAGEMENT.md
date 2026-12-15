# Cooperative resource management

`wsl-t3 resources status` reports timestamped available RAM, cache/shared memory,
memory PSI, swap occupancy/activity and usage/filesystem type for `/tmp` and
`/dev/shm`. Add `--kernel` to look for allocation failures/OOM messages in the
last 40 kernel journal entries from the last ten minutes. Missing permissions
are reported; nothing requests sudo or loads a model. Kernel output has a
1 MiB disk budget, a 64 KiB read limit and a two-second deadline. A clean result
is only a bounded observation, not proof that earlier allocation failures are fixed.

Read-only `/proc` observations are cached for 15 seconds; only 64 samples are
retained in `state/resources/samples.json`. No daemon, filesystem scan, model
probe, memory stress test, cache flush or inference call is involved. Swap
activity is a counter delta between samples on the same boot, in pages/second;
swap occupancy alone does not establish pressure. Missing counters are labeled
`partial` and admission fails open. PSI percentages are defined by the
[kernel PSI documentation](https://docs.kernel.org/accounting/psi.html).

## Optional work

Foreground commands retain their existing behavior. Add `--background` only to
work that can wait:

```sh
wsl-t3 sleep --prepare --no-issues --background
wsl-t3 audit --prepare --background
wsl-t3 log cluster --background
wsl-t3 log sync --quiet --background
wsl-t3 resources resume          # retry at most one queued job
wsl-t3 resources resume --force  # explicitly proceed despite pressure/backoff
```

The initial, conservative admission policy defers optional work when either:

- memory PSI `some avg60 >= 5%` or `full avg60 >= 1%`; or
- available RAM is below 5% of total, combined with `some avg10 >= 1%` or at
  least 256 pages/second of observed swap activity.

These are admission heuristics, not measured workload memory ceilings. Cache
occupancy and `MemFree` alone never defer work. No session is killed, model
unloaded, context shortened, or model substituted. Safely identifying idle
shared models and selecting workload limits remain future work.

One advisory lock serializes optional jobs across cooperating CLI processes.
The queue preserves the command arguments, deduplicates identical commands,
and holds at most 16 distinct jobs (a full queue returns an error rather than
dropping work). Resume waits at least 60 seconds after the most recent observed
pressure. Failed/interrupted admissions back off exponentially to one hour.
State reads are bounded at 512 KiB, including JSON escaping for a full queue.
Malformed or oversized state is reported and preserved for inspection rather
than treated as an empty queue. `resources resume` sends job output to stderr
and returns one JSON result on stdout.
After five failed/interrupted attempts, automatic retries pause and the notice
points to `resources resume --force`. Jobs are removed only on success.
Delivery is **at least once**: an interruption after side effects but before
acknowledgment can replay a command. Use preparation/dry-run modes for optional
audits if replaying external side effects would be inappropriate.

The managed SessionEnd hook uses background admission for telemetry and retries
one queued job. This requires the usual `wsl-t3 install`/sync hook installation.
There is no continuous scheduler: retries happen on later SessionEnd ticks or
explicit resume commands. Each hook has a five-second host deadline; longer
jobs may require an explicit foreground resume. Existing running jobs are
allowed to finish if pressure rises after admission. Doctor and SessionStart
notices expose deferred/paused work. Removing `--background` bypasses admission;
`resume --force` also acknowledges a retained job on success.

## Safe scratch artifacts

The reusable `wsl_t3.safe_temp.artifact(cfg, budget=<bytes>)` context writes
through `item.write(bytes)` and exposes `item.path` for readers. The shim
optimizer uses it with a 1 MiB budget; explicit kernel diagnostics use the same
helper. This protects those paths; it is not a machine-wide guard on arbitrary
shell writes or a retrofit of media downloads.

Scratch files default to `state/resource-tmp/`. Override the location in
`config.yaml` when state lives on a memory filesystem:

```yaml
resources:
  temp_dir: /absolute/disk/path/wsl-t3-scratch
```

The helper verifies a known disk filesystem using the resolved containing mount
and requires the explicit budget plus a 64 MiB free-space reserve before writing.
Unknown/overlay and RAM filesystems fail closed; configure a verified disk path
instead. The scratch directory must be owned by the current user and private
(mode 0700). Streaming writes enforce the total artifact budget and recheck free
space. This is cooperative enforcement through the helper, not a filesystem quota
on code opening `item.path` independently. Tmpfs consumes memory and potentially
swap; see the [kernel tmpfs documentation](https://docs.kernel.org/filesystems/tmpfs.html).

Normal exit, exceptions, Ctrl-C, SIGTERM and SIGHUP remove the artifact. SIGKILL
cannot run cleanup. Each artifact holds a live file lock; subsequent artifact
creation or `wsl-t3 resources cleanup` inspects at most 100 entries and removes
only owned regular files named `artifact-*`, older than 24 hours and unlocked.
It preserves active jobs, symlinks and unrelated filenames. Use this directory
only for helper-owned scratch artifacts. Bounded cleanup may need multiple runs
for a large backlog; it never scans elsewhere.

Tests use recorded counters/filesystem identities and tiny files, including
real subprocess interruption and forced-kill recovery. No tests exhaust live
RAM, swap or disk. Live observation after incident cleanup remains necessary to
investigate the original intermittent allocation failures.
