# vlinux

A declared, separated execution world for OpenHands sandboxes. Zero
dependencies, standard library only, serverless.

Every command runs in a fresh PID / mount / UTS / IPC namespace, chrooted into
the immutable base image, with the container's runtime internals masked, the
declared resource ceilings applied, and the result measured in world units.

```bash
vlinux doctor
vlinux init
vlinux exec -- python3 -c 'print("inside the world")'
vlinux status
vlinux bench
```

## What it actually does

| Claim | Mechanism | Verified |
|---|---|---|
| separate process tree | `unshare --pid --fork` | command is PID 1 of its namespace |
| separate hostname | `unshare --uts` + `sethostname` | `hostname` prints `vlinux-<id>` |
| separate mount tree | `unshare --mount --propagation private` | mounts never publish back |
| immutable base | `mount --rbind /` + `remount,ro,bind` | base image read-only |
| masked host | tmpfs over container-runtime paths | `/var/lib/containerd` empty |
| vCPU ceiling | `sched_setaffinity` | `--vcpu 2` on a 4-core host gives `nproc=2` |
| RAM ceiling | `RLIMIT_AS` clamped to host available | 20 GiB allocation fails safely |
| disk ceiling | `RLIMIT_FSIZE` + thin world disk | `vlinux df` reports declared vs physical |
| world rate | wall-time throttle | `rate=0.4` stretches a 0.4 s job to ~1.0 s |
| GPU / NPU | virtual devices, CPU kernel | labelled `emulated: true` |
| accounting | `wait4` rusage + ledger | wall, cpu, maxrss per run |

## Honest limits

Declared capacity above the host is clamped, and the deficit is printed on
every status. vlinux never reports silicon it does not have. A 50 vCPU / 150 GiB
/ 3 GPU / 3 NPU / 1 TiB declaration on a 4 vCPU / 15 GiB host yields an 8%
CPU, 10% RAM, 0% accelerator and 5% disk world, and says so.

## Layout

```
marketplace.json                   marketplace manifest
skills/vlinux/SKILL.md             agent instructions
skills/vlinux/scripts/vlinux.py    the implementation
skills/vlinux/references/          architecture and troubleshooting
install.sh                         installs ~/.local/bin/vlinux
tests/                             unit and integration tests
```

## Install

```bash
./install.sh && vlinux doctor && vlinux init
```
