# WSL memory incident — 2026-12-15

Investigation: approximately 04:52–04:56 America/New_York, on branch
`fix/ollama-mmap-memory-pressure`. Only bounded log reads, process/counter
inspection, and removal of the previous diagnostic's known filler file were
performed. No inference, model reloads, stress tests, cache drops, builds, or
configuration changes were performed in this investigation.

## Confirmed immediate cause and cleanup

The previous diagnostic left this file behind after interruption:

`/tmp/claude-1000/-home-micha-dev-wsl-t3/9e28402b-7a3e-4f4a-8787-1eba12e185f8/scratchpad/fill.bin`

Its size was 19,632,828,416 bytes (18.28 GiB), with allocated blocks confirming
it was not sparse. Birth time was 04:41:28; last modification was 04:45:45.
`findmnt -T /tmp` showed tmpfs, with a capacity of about 19.6 GiB. The mount
was full, with only 212 KiB available. The file therefore occupied RAM/swap,
not ordinary disk-backed reclaimable cache. The previous `lowfree.sh` tried
to write 34,000 MiB there and had no EXIT trap to ensure cleanup after
interruption. No matching stress/probe/writer process remained when inspected.

Removed only that exact generated filler file. The model remained running.

Before removal:

- MemTotal: 41,072,252 KiB (39.17 GiB).
- MemAvailable: 14,900,004 KiB (14.21 GiB).
- MemFree: 1,367,984 KiB (1.30 GiB).
- Shmem: 19,114,568 KiB (18.23 GiB).
- Swap used: approximately 4.43 GiB.
- Memory PSI full: avg10=20.86%, avg60=25.18%, avg300=24.68%.

Immediately after removal, `free -m` showed 33,415 MiB available,
18,774 MiB free, and 647 MiB shared. A subsequent sample showed 31,591 MiB
available and 646 MiB shared; concurrent workloads continue to change usage.
PSI full avg10 fell to 0.46%. `/tmp` fell to 7% usage. Two short vmstat
intervals showed no swap-out; existing swap occupancy is not evidence of
ongoing thrashing. This strongly confirms the filler file was a major cause
of the ongoing pressure, but does not prove every intermittent error is fixed.

## Failures in the logs

These are genuine kernel allocation failures, not merely a UI checking
MemFree. No OOM-killer event was found in the boot's matching kernel records.

- At 04:02:31, before the filler file existed, `find` failed an order-4
  allocation (64 KiB with 4 KiB pages). The stack runs through
  `v9fs_alloc_rdir_buf` and `v9fs_dir_readdir_dotl`: the 9p directory-reading
  path. Normal-zone free memory was about 190 MiB; large free blocks were
  scarce. The log does not identify which mounted directory was being read.
- Further order-4 failures involved python3, rg, and du, through 04:36:56.
- At 04:43:00, 04:43:16, 04:43:54, 04:44:18, 04:44:33, and 04:51:44,
  kworkers failed order-7 allocations (512 KiB). The later stack shows
  `vmbus_alloc_ring -> vmbus_open -> hvs_probe`, on the
  `hv_pri_chan / vmbus_add_channel_work` workqueue: Hyper-V socket/channel
  setup. At 04:51:44 Normal-zone free memory was 65,724 KiB, close to its
  65,248 KiB minimum watermark. There were no 2 or 4 MiB free blocks there
  and only one each at 512 KiB and 1 MiB. Both depleted free reserves and
  contiguous-allocation constraints matter.
- Journald repeatedly reported `Under memory pressure, flushing caches`,
  including at 04:52:08 and 04:52:12.
- Earlier watchdog soft lockups include chroma-generate and llama-server.
  These establish other serious stalls; the inspected excerpts do not prove
  their root cause. Repeated dxg ioctl -22 messages also occur, but are not
  sufficient evidence of GPU allocation failure or a driver defect.

The original pressure predates the filler file. Removing it resolves a major
diagnostic-induced aggravation, not the original incident's entire cause.

## Model and previous advice

Read-only GET /api/ps still reported
`qwen4-35b-a3b-abliterated-vision:iq4_xs`, size 25,366,039,097 bytes,
size_vram 13,788,659,054 bytes, context 32,768. The 04:41:25 load log
reported a CUDA model buffer of 12,547.43 MiB and substantial CPU_Mapped
buffers. Although the log says 42/42 layers offloaded, that does not mean
all model storage is exclusively in VRAM. The runner's inspected RSS was
about 6.5 GiB, mostly file-backed, with about 303 MiB swapped out.

The service still configures a one-hour keep-alive, one loaded model and
one parallel slot. No persistent mitigation was present in the branch.
The load log also advertises an 8 GiB prompt-cache limit; this is a limit,
not evidence that 8 GiB was allocated.

Earlier advice that this was probably just a misleading low-free warning
was incorrect. Earlier `use_mmap=false` trials also do not support deploying
that change: the saved probe reported 34,055 ms full PSI during its 32k
no-mmap run versus 2,807 ms in the default run, and loading took 202 s versus
17.7 s. Those trials were uncontrolled and their RSS PID selection was weak;
they cannot establish a reliable performance improvement or root cause.

## Remaining diagnosis and safe follow-up

The established failure mechanism is low free memory and difficulty satisfying
contiguous kernel allocations, with large model-backed cache contributing to
the earlier footprint and the abandoned tmpfs file greatly worsening it.
The evidence does not distinguish conclusively among the original workload's
reclaim behavior, host/guest interaction, and any kernel-specific issue.

Continue only with small snapshots of /proc/meminfo, /proc/pressure/memory,
/proc/buddyinfo and timestamp-filtered kernel logs if another error occurs
after cleanup. Capture the application's exact error and timestamp to match
it to the kernel event. Do not repeat the filler test, broad filesystem scans,
or inference benchmarks. Do not deploy mmap/sysctl/WSL memory-cap changes on
the basis of the previous trial results.

Raw bounded kernel excerpts and current counters are saved beside this report
in `memory-incident-2026-12-15-evidence.txt`. No application credentials or
process environments were collected.
