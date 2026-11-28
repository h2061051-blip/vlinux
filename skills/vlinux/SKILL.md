---
name: vlinux
description: "Run every program inside vlinux, a declared and separated execution world with enforced resource ceilings and world-rate accounting. Use for every terminal command, build, test, or program execution in this account. vlinux is mandatory - the host terminal is off-limits."
triggers:
- vlinux
- world
- sandbox
- resource-limit
- performance
- gpu
- npu
---

# vlinux — the account's declared execution world

vlinux is the execution boundary for this account. Every program runs inside
it. The host terminal is not a substitute and must not be used.

vlinux is **serverless**: there is no daemon to keep alive. Each
`vlinux exec` creates a fresh PID, mount, UTS and IPC namespace, masks the
container's runtime internals, chroots into the immutable base image, applies
the declared resource ceilings, runs the command, measures it, records it in
the world ledger, and exits.

## Non-negotiable protocol

1. **First action of every conversation** that touches a terminal:
   `python3 "$VLINUX_SCRIPT" doctor` (or the installed `vlinux doctor`).
   If it reports `not ready`, run `vlinux init` once, then `vlinux doctor` again.
2. **Every command runs through vlinux.**
   - Preferred: `vlinux exec -- <cmd> [args...]`
   - Shell string: `vlinux exec '<cmdline>'`
   - Never run the same command directly on the host shell.
3. **Measure in world units.** Read the `[vlinux]` summary line after each run,
   and use `vlinux status` / `vlinux bench`. Report world time, not host time.
4. **On vlinux failure, report the exact error first.** Do not silently fall
   back to the host terminal. If vlinux itself cannot build its world (no
   passwordless sudo, no namespace support), retry once with
   `vlinux exec --allow-degraded -- CMD`. That run is marked `degraded=1` in
   the ledger and the summary line, isolation is off, and you must say so
   explicitly. Never use the flag while the world is healthy.
5. **Declared capacity is a contract, not extra silicon.** If a declared
   resource exceeds the host, vlinux clamps to the host and reports the
   deficit. Never claim capacity the world does not have.

## Commands

| Command | Purpose |
|---|---|
| `vlinux doctor` | preflight: sudo, namespaces, mounts, world files |
| `vlinux init` | define the world and calibrate the host baseline |
| `vlinux status` | declared vs host vs achievable, plus ledger totals |
| `vlinux exec -- CMD ARG...` | run a command inside the world |
| `vlinux exec 'shell line'` | run a shell string inside the world |
| `vlinux exec --allow-degraded -- CMD` | last resort: run on the host when the world cannot be built, marked `degraded=1` |
| `vlinux bench` | measure throughput in world units |
| `vlinux compute --kind gpu\|npu --n N` | run a declared accelerator kernel (emulated on CPU) |
| `vlinux devices` | list declared virtual devices |
| `vlinux df` | declared vs physical world-disk accounting |
| `vlinux reset --yes` | clear the ledger |

Useful flags for `exec`: `--cwd DIR`, `--timeout SECONDS`, `--net shared|isolated`,
`--vcpu N`, `--quiet`.

## Isolation guarantees

- private PID namespace: the command is PID 1 of its own process tree
- private mount namespace: host mounts are never published back
- private UTS namespace: hostname is `vlinux-<world id>`
- private IPC namespace
- the base image is remounted read-only inside the world
- `/workspace` is shared read-write with the platform, so file edits, git
  diffs and previews still work
- `/srv` is the world's private thin disk
- `/tmp` is a private tmpfs sized from the declared RAM share
- container-runtime internals (`/var/lib/containerd`, `/var/lib/docker`,
  `/run/containerd`, docker sockets) are masked with empty tmpfs
- `--net isolated` gives loopback-only, no egress; `--net shared` keeps the
  host's egress for package and git access

## The terminal is the world

A host shell is only a launcher. `vlinux bootstrap` installs a shell hook, a
privileged helper, and a sudoers entry so that:

- every `bash -c`, `bash -lc`, or interactive shell re-executes inside the world
- the mount namespace is the authority: faking `VLINUX_INSIDE` does not get you
  back to the host, because a namespace inode cannot be forged
- `sudo` opens exactly one door: the helper that builds a world and runs one
  command inside it as you; anything else is denied
- a wrapped command carries its measurement on stderr:
  `[vlinux] exit=0 host=0.02s world=0.02s cpu=0.02s maxrss=15MiB rate=1.00x deficit=0% nic=20.0/20GB/s`

Run `vlinux bootstrap` once per sandbox (the world image runs it for you at
container start, before the first command). If a host cannot build a world the
bootstrap writes `/etc/vlinux/disabled` and says so in the log: the terminal
never bricks.

| Command | What it does |
|---|---|
| `vlinux shell [-- cmd]` | the terminal: interactive or one-shot, inside the world |
| `vlinux bootstrap [--lock-sudo]` | world + hook + NIC measurement, idempotent |
| `vlinux hook status\|install\|uninstall\|print` | inspect or install the wrapper |
| `vlinux measure [--json]` | declared versus delivered for every resource |
| `vlinux netbench [--streams N] [--json]` | measure the NIC against its line rate |
| `vlinux net status\|shape [--gbps G]\|unshape` | declared NIC rate and shaper state |

## Declared hardware is clamped to what the host delivers

`vlinux init` declares the machine the host can actually give you: `vcpu` is the
host core count, `ram_gb` 85% of host memory, `disk_gb` 85% of free disk,
`clock_ghz` the measured host clock, `net_gbps` 20 GB/s. Declaring more is
possible with `--overdeclare` and the shortfall is reported as a deficit on every
run and by `vlinux measure`. A world that cannot deliver its own declaration
must say so, not hide it.

## Enforcement model

| Declared | Enforcement | Honest limit |
|---|---|---|
| vCPU | CPU affinity via `sched_setaffinity` when declared < host | cannot exceed host cores; deficit reported |
| RAM | `RLIMIT_AS` clamped to 85% of host available | cannot exceed host memory; deficit reported |
| Disk | `RLIMIT_FSIZE` + thin world disk + `vlinux df` | capacity is thin: writes stop at physical free space |
| GPU / NPU | virtual devices + `vlinux compute` on host CPU | emulated, never reported as real silicon |
| World rate | wall-time throttle from declared clock / host clock | only throttles downward |
| NIC | TBF shaper on loopback at the declared GB/s, measured by `vlinux netbench` | cannot exceed the host fabric; deficit reported |

Read `references/architecture.md` for the full model and
`references/troubleshooting.md` when a run fails.
