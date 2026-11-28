# vlinux architecture

## Why

OpenHands sandboxes are shared, mutable containers. Programs run directly on
the container filesystem with no declared resource contract and no accounting.
vlinux replaces that with a declared world: a documented hardware contract, an
enforced ceiling for every resource the host can enforce, and a per-command
ledger measured in world units.

## Execution path

```
vlinux exec -- CMD
  +- sudo -n unshare --mount --pid --fork --uts --ipc [--net] --propagation private
       +- python3 vlinux.py __child
            |- mount --rbind / $VH/worldroot ; make-rslave ; remount,ro,bind
            |- bind /workspace           -> worldroot/workspace   (rw, shared)
            |- bind $VH/disk             -> worldroot/srv         (rw, thin)
            |- tmpfs                     -> worldroot/tmp         (private)
            |- tmpfs                     -> worldroot/dev/shm     (private)
            |- mount -t proc proc        -> worldroot/proc        (new pidns)
            |- bind $VH/run              -> worldroot/mnt         (control)
            |- tmpfs masks on container-runtime paths
            |- sethostname(vlinux-<id>)
            +- chroot(worldroot)
                 +- fork -> setuid(invoker) -> setaffinity -> rlimits -> execve
```

## World specification

`~/.vlinux/world.json`

```json
{
  "schema": 1,
  "world_id": "vworld-...",
  "declared": { "vcpu": 50, "ram_gb": 150, "gpu": 3, "npu": 3,
                "disk_gb": 1024, "clock_ghz": 3.2 },
  "policy": { "network": "shared", "rate": 1.0,
              "enforce_vcpu": true, "enforce_ram": true,
              "enforce_disk": true, "mask_host_paths": true },
  "measurement": { "reference_workload_s": 0.0067, "bench_n": 20000 }
}
```

## Capacity model

For each resource, the achievable fraction is `min(1, host / declared)`.
The headline deficit is `1 - min(cpu, ram, disk, rate)`; accelerator deficits
are reported separately because no physical GPU or NPU exists on this host.

The honest statement, which vlinux prints every time:

> declared world exceeds physical capacity; vlinux clamps to host and reports
> the shortfall. It never reports capacity it does not have.

## Measurement model

Every execution records, in `~/.vlinux/ledger.jsonl`:

- `host_wall_s`, `host_cpu_s` -- measured on the host
- `world_wall_s`, `world_cpu_s` -- `host / rate`
- `maxrss_kb` -- peak resident memory from `wait4` rusage
- `exit`, `argv`, `cwd`, `net`, `declared`, `ts`

World time is the unit the agent reports. When `rate < 1`, vlinux sleeps
`cpu * (1/rate - 1)` after the command, so the wall clock the caller
experiences equals world time. The declared rate is enforced, not relabelled.

## Trust boundaries

- The world cannot see the physical host. It is already inside a container.
- The container's runtime internals are masked with empty tmpfs.
- Mounts are `rslave` + `private`: the world cannot publish mounts back.
- `/workspace` is intentionally shared so platform file APIs, git diffs and
  previews continue to work.
- The world runs as the invoking uid, never as root, so file ownership stays
  compatible with the platform.

## What vlinux does not do

- It does not create CPU, RAM, GPU, NPU or disk that the host lacks.
- It does not replace the sandbox image. That is a separate, higher-risk
  operation: build a derived image and pin `sandbox_runtime_container_image`.
- It does not survive as a daemon. There is no long-lived process to crash.
