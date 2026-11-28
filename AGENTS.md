
## Account enforcement (2026-11-28, verified live)

The account's terminal is the world. `vlinux bootstrap` (agent profile step 0)
does, in this order: init (declared == delivered, clamped to host), probe a world,
install the hook + helper, install the shaper (`iproute2` via sudo, before the
lock), publish `/etc/vlinux/bootstrap.log`, then retire privilege.

What is enforced, all verified in a live conversation:

| Path | Result |
|---|---|
| `bash -c 'hostname; id -u'` | `vlinux-<id>` / `10001` plus the `[vlinux]` measurement line |
| `sh -c 'hostname; id -u'` | same: `/bin/sh` is the wrapper |
| `sudo -n sh -c ...` | `sudo: a password is required` (rc=1) |
| `sudo -n vlinux-priv --world ...` | builds a world and runs one command as you |
| `sudo -n vlinux-priv --unhook` | restores `/bin/bash`, `/bin/sh`, removes the hook |

Mechanism: `/bin/bash` and `/bin/sh` are dash wrappers that re-execute `-c`
commands through `vlinux exec` (mount-namespace gated, depth bounded, `timeout 20`
default), `root` keeps a native shell so package scripts never land in a
throwaway world, `/etc/sudoers` loses `NOPASSWD:ALL` (visudo-checked, backup at
`/etc/sudoers.vlinux.bak`), and the only sudoers entry is the helper.

Honest limits:
- the NIC declares 20 GB/s and is shaped with `tc tbf rate 160Gbit` on loopback;
  this host fabric delivers ~5-7 GB/s (26-38% of line rate, 4 streams). The
  deficit is reported by `vlinux measure` and on every `[vlinux]` line.
- direct `execve` of a binary (any program that is not bash/sh/`-c`) still runs on
  the host; closing that needs a container image, which needs a token with
  `packages:write` (GHCR push is currently denied for the fine-grained PAT).

## Declared world (2026-11-28, rev 19)

`vlinux init` (or `bootstrap`) declares a machine bigger than the host and pays
for the gap in **time**: `dilation` wall seconds per world second.

- throughput components (vcpu, clock, NIC) are delivered per world-second,
  exactly: `achieved_world = achieved_wall x dilation`
- capacity components (RAM, disk) are clamped to the host, since capacity cannot
  be dilated and pretending otherwise would be a lie
- `vlinux bench` runs real programs inside the world (CPU saturation across the
  machine's real cores, NIC, disk) and scores each row; `vlinux measure` prints
  the same rows, and `netbench` prints wall/world/fidelity with the shaper line.

Measured on this host: declared 8 vCPU / 3.0 GHz / 20 GB/s / 13 GiB / 37 GB,
dilation 3.98x, bench 99-100% on every throughput row, NIC `tbf rate 160Gbit`.
The machine's real parallel ceiling is measured (`aggregate/single`), not read
from `nproc`; a 4-thread SMT box lands around 2.3 core-equivalents.
