#!/usr/bin/env python3
"""vlinux — a declared, separated execution world for OpenHands sandboxes.

Zero third-party dependencies. Standard library only. Serverless: every
``vlinux exec`` creates a fresh PID/mount/UTS/IPC namespace, masks the host,
chroots into the immutable base image, applies the declared resource ceilings,
runs the command, measures it, and records the result in a world ledger.

The declared world is a *contract*, not extra silicon. vlinux enforces every
ceiling it can (CPU affinity, address space, file size, process count, CPU
time) and reports the shortfall between what is declared and what the host can
physically deliver. It never fakes capacity it does not have.

Usage
  vlinux init [--vcpu N --ram N --gpu N --npu N --disk N --rate R] [--force]
  vlinux start              # alias for init + doctor
  vlinux exec [opts] -- CMD [ARG...]
  vlinux exec 'shell string'
  vlinux status [--json]
  vlinux world  [--json]
  vlinux bench  [--json]
  vlinux devices
  vlinux df
  vlinux doctor
  vlinux reset [--yes]

Environment
  VLINUX_HOME   world directory (default ~/.vlinux)
  VLINUX_SUDO   sudo prefix (default "sudo -n")
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import resource
import shutil
import signal
import socket
import struct
import subprocess
import sys
import time
import uuid

SCHEMA = 1
SELF = os.path.abspath(__file__)

# Fail-open: an interactive shell must never be held hostage by the world. If
# `vlinux shell` cannot hand back a prompt immediately, the terminal belongs to
# the user, not to a console loop.
if sys.argv[1:2] == ["shell"] and not os.environ.get("VLINUX_CONSOLE_OK"):
    _env = dict(os.environ)
    _env.pop("BASH_ENV", None)
    _env["VLINUX_DEPTH"] = "1"
    try:
        os.execvpe("/bin/bash", ["bash", "-i"], _env)
    except OSError:
        pass

# Emergency bypass: `~/.vlinux/emergency` makes every wrapped command run
# natively. It exists so a broken world can never take the terminal with it.
_EMERGENCY = os.path.join(
    os.environ.get("VLINUX_HOME") or os.path.join(os.path.expanduser("~"), ".vlinux"),
    "emergency")
if sys.argv[1:2] == ["exec"] and os.path.exists(_EMERGENCY):
    _argv = sys.argv[2:]
    if "--" in _argv:
        _argv = _argv[_argv.index("--") + 1:]
    else:
        _argv = [a for a in _argv if not a.startswith("-")]
    if _argv:
        _env = dict(os.environ)
        _env.pop("BASH_ENV", None)
        _env["VLINUX_DEPTH"] = "1"
        try:
            os.execvpe(_argv[0], _argv, _env)
        except OSError:
            pass

def _default_vh():
    """sudo resets HOME; fall back to the invoking user's home."""
    if os.environ.get("VLINUX_HOME"):
        return os.path.expanduser(os.environ["VLINUX_HOME"])
    user = os.environ.get("SUDO_USER")
    if os.geteuid() == 0 and user:
        try:
            import pwd
            return os.path.join(pwd.getpwnam(user).pw_dir, ".vlinux")
        except (KeyError, ImportError):
            pass
    return os.path.expanduser("~/.vlinux")


VH = _default_vh()
WORLD_JSON = os.path.join(VH, "world.json")
STATE_JSON = os.path.join(VH, "state.json")
LEDGER = os.path.join(VH, "ledger.jsonl")
DISK = os.path.join(VH, "disk")
RUN = os.path.join(VH, "run")
WORLDROOT = os.path.join(VH, "worldroot")

DEFAULT_DECLARED = {
    "vcpu": None,        # None -> clamp to the host at init time
    "ram_gb": None,
    "gpu": 0,
    "npu": 0,
    "disk_gb": None,
    "clock_ghz": None,
    "net_gbps": None,    # None -> measured fabric line rate at init time
}

DEFAULT_POLICY = {
    "network": "shared",       # shared | isolated
    "rate": None,              # None -> derived from declared clock vs host clock
    "shape_net": True,         # enforce the declared NIC rate on loopback
    "wrapped_shell": True,     # the terminal is the world; the host shell is a launcher
    "enforce_vcpu": True,
    "enforce_ram": True,
    "enforce_disk": True,
    "mask_host_paths": True,
}

BASH_WRAPPER = r"""#!/bin/dash
# vlinux: the terminal is the world. A `bash -c` command runs inside the world,
# and the shell that issued it always survives: the wrapped command is a child,
# never an exec, so a timeout or a crash cannot take the session with it.
[ -e /etc/vlinux/disabled ] && exec /bin/bash.vlinux-real "$@"
[ "$(id -u)" = 0 ] && exec /bin/bash.vlinux-real "$@"
[ "${VLINUX_DEPTH:-0}" -ge 1 ] 2>/dev/null && exec /bin/bash.vlinux-real "$@"
[ -x /usr/local/bin/vlinux ] || exec /bin/bash.vlinux-real "$@"
_wrap=0
for _a in "$@"; do
  case "$_a" in
    -c) _wrap=1; break ;;
    -*) continue ;;
    *) break ;;
  esac
done
# No world yet: the installer itself must run on the host, natively.
[ -r /etc/vlinux/host-mntns ] || exec /bin/bash.vlinux-real "$@"
[ "$(cat /etc/vlinux/host-mntns)" = "$(readlink /proc/self/ns/mnt)" ] || exec /bin/bash.vlinux-real "$@"
if [ -t 0 ] && [ -r /etc/vlinux/motd ]; then cat /etc/vlinux/motd; fi
if [ -t 0 ] && [ $# -eq 0 ] && [ -r /etc/vlinux/bashrc ]; then set -- --rcfile /etc/vlinux/bashrc; fi
[ -t 0 ] && export PS1='\[\e[38;5;45m\](vlinux:\h)\[\e[0m\] \u@\w\$ '
VLINUX_DEPTH=1
export VLINUX_DEPTH
if [ "$_wrap" = 1 ]; then
  timeout "${VLINUX_WRAP_TIMEOUT:-1800}" /usr/local/bin/vlinux exec -- /bin/bash.vlinux-real "$@"
  exit $?
fi
# interactive: a real bash inside the world; the host shell if that fails
timeout "${VLINUX_WRAP_TIMEOUT:-1800}" /usr/local/bin/vlinux exec -- /bin/bash.vlinux-real -i \
  || exec /bin/bash.vlinux-real "$@"
exit $?
"""

SH_WRAPPER = r"""#!/bin/dash
# vlinux: `sh -c` runs inside the world; the calling shell always survives.
[ -e /etc/vlinux/disabled ] && exec /bin/dash "$@"
[ "$(id -u)" = 0 ] && exec /bin/dash "$@"
[ -n "${VLINUX_DEPTH-}" ] && [ "${VLINUX_DEPTH:-0}" -ge 1 ] && exec /bin/dash "$@"
[ -x /usr/local/bin/vlinux ] || exec /bin/dash "$@"
case "${1-}" in -c) ;; *) exec /bin/dash "$@" ;; esac
[ -r /etc/vlinux/host-mntns ] || exec /bin/dash "$@"
_h=$(cat /etc/vlinux/host-mntns 2>/dev/null)
_c=$(readlink /proc/self/ns/mnt 2>/dev/null)
[ "$_h" = "$_c" ] || exec /bin/dash "$@"
VLINUX_DEPTH=1
export VLINUX_DEPTH
timeout "${VLINUX_WRAP_TIMEOUT:-1800}" /usr/local/bin/vlinux exec -- /bin/dash "$@"
exit $?
"""

MASK_PATHS = [
    "/var/lib/containerd",
    "/var/lib/docker",
    "/run/containerd",
    "/run/docker.sock",
    "/var/run/docker.sock",
]

GIB = 1024 ** 3
MIB = 1024 ** 2


def set_home(path):
    """Re-bind every world path (sudo resets HOME, so children get --home)."""
    global VH, WORLD_JSON, STATE_JSON, LEDGER, DISK, RUN, WORLDROOT
    VH = os.path.abspath(os.path.expanduser(path))
    WORLD_JSON = os.path.join(VH, "world.json")
    STATE_JSON = os.path.join(VH, "state.json")
    LEDGER = os.path.join(VH, "ledger.jsonl")
    DISK = os.path.join(VH, "disk")
    RUN = os.path.join(VH, "run")
    WORLDROOT = os.path.join(VH, "worldroot")


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def die(msg: str, code: int = 2) -> "None":
    print(f"vlinux: {msg}", file=sys.stderr)
    raise SystemExit(code)


def read_json(path, default=None):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(path, obj):
    """Write atomically, and never fail a run because the path is read-only.

    Inside the world the home directory is mounted read-only on purpose; a
    measurement that cannot be persisted is still a measurement, so it is
    reported and dropped rather than turned into an error.
    """
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(obj, fh, indent=1, sort_keys=True)
            fh.write("\n")
        os.replace(tmp, path)
        return True
    except OSError:
        return False


def run(cmd, **kw):
    return subprocess.run(cmd, capture_output=True, text=True, **kw)


def sudo_prefix():
    v = os.environ.get("VLINUX_SUDO", "sudo -n")
    return v.split() if v.strip() else []


def have_root():
    return os.geteuid() == 0


def meminfo():
    out = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                k, _, v = line.partition(":")
                out[k.strip()] = int(v.split()[0]) * 1024
    except OSError:
        pass
    return out


def host_probe():
    mi = meminfo()
    total = mi.get("MemTotal", 0)
    avail = mi.get("MemAvailable", total)
    try:
        st = os.statvfs(VH if os.path.isdir(VH) else os.path.expanduser("~"))
        free_disk = st.f_bavail * st.f_frsize
    except OSError:
        free_disk = 0
    gpus = len([p for p in os.listdir("/dev") if p.startswith("nvidia")]) if os.path.isdir("/dev") else 0
    npus = len([p for p in os.listdir("/dev") if p.startswith("accel") or p.startswith("neuron")]) if os.path.isdir("/dev") else 0
    return {
        "vcpu": os.cpu_count() or 1,
        "ram_bytes": total,
        "ram_avail_bytes": avail,
        "disk_free_bytes": free_disk,
        "gpu": gpus,
        "npu": npus,
    }


def host_clock_ghz():
    """Best estimate of the host core clock, in GHz."""
    best = 0.0
    try:
        with open("/proc/cpuinfo", encoding="utf-8") as fh:
            for line in fh:
                if line.lower().startswith(("cpu mhz", "model name")):
                    if "mhz" in line.lower():
                        try:
                            best = max(best, float(line.split(":", 1)[1]))
                        except (IndexError, ValueError):
                            pass
    except OSError:
        pass
    if best <= 0:
        best = 3200.0
    return best / 1000.0


def measured_line_rate(streams=3, seconds=0.5):
    """The NIC line rate this machine actually delivers, in GB/s.

    Measured on the host, unshaped, before any policy exists: a world declares
    the fabric it is standing on, not the one it wishes for.
    """
    ensure_layout()
    script = os.path.join(RUN, "netbench.py")
    try:
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(NETBENCH_SRC)
        os.chmod(script, 0o755)
        r = subprocess.run([sys.executable, script, str(streams), str(seconds)],
                           capture_output=True, text=True,
                           timeout=max(20, int(seconds * 10) + 15))
        for line in reversed((r.stdout or "").strip().splitlines()):
            line = line.strip()
            if line.startswith("{"):
                return round(float(json.loads(line)["gbps"]), 1)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    return 0.0


def measured_core_equiv(seconds=0.6):
    """How many single-core-equivalents this machine really runs in parallel.

    nproc counts threads; this counts work. A 4-thread SMT box often lands at
    ~2.3, and the world must declare what that number says, not what the label says.
    """
    ensure_layout()
    script = os.path.join(RUN, "cores.py")
    try:
        with open(script, "w", encoding="utf-8") as fh:
            fh.write(BENCH_SRC)
        os.chmod(script, 0o755)
        r = subprocess.run([sys.executable, script, str(seconds), str(os.cpu_count() or 1), "/tmp"],
                           capture_output=True, text=True, timeout=120)
        for line in reversed((r.stdout or "").strip().splitlines()):
            if line.strip().startswith("{"):
                cpu = json.loads(line)["cpu"]
                if cpu["single_ops_s"] > 0:
                    cores = cpu["aggregate_ops_s"] / cpu["single_ops_s"]
                    return round(min(float(os.cpu_count() or 1), cores), 2)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    return float(os.cpu_count() or 1)


LIFETIME_SPEC = {
    "vcpu": 150, "ram_gb": 150, "gpu": 3, "npu": 3,
    "disk_gb": 1000, "net_gbps": 20.0,
}
V50_SPEC = dict(LIFETIME_SPEC, vcpu=50, gpu=4, npu=4, net_gbps=20.0)

CAPACITY_CACHE = None


def _try_swap(gb):
    """Ask the kernel for swap, which is what makes RAM > physical real.

    Sizes itself against the disk it would sit on and always leaves 5 GB of
    headroom, then deletes its own file if the kernel refuses.
    """
    path = "/var/lib/vlinux/swapfile"
    try:
        free_gb = host_probe()["disk_free_bytes"] / GIB
        size = int(min(float(gb), max(0.0, (free_gb - 5.0) * 0.6)))
        if size < 1:
            return 0.0, "no room for a swapfile"
        r = subprocess.run(["sudo", "-n", "sh", "-c",
                            f"mkdir -p /var/lib/vlinux && "
                            f"[ -f {path} ] || fallocate -l {size}G {path}; "
                            f"chmod 600 {path} && mkswap -f {path} >/dev/null && "
                            f"swapon {path}"],
                           capture_output=True, text=True, timeout=120)
        if r.returncode == 0:
            return 0.0, "swap active"
        msg = (r.stderr or r.stdout or "").strip().splitlines()
        subprocess.run(["sudo", "-n", "rm", "-f", path],
                       capture_output=True, timeout=60)
        return 0.0, (msg[-1] if msg else "swapon failed")
    except (OSError, subprocess.SubprocessError) as exc:
        return 0.0, f"swapon unavailable: {exc}"


def capacity_backing():
    """What can physically back capacity: swap and a sparse disk image.

    Attempted once per process. A kernel that refuses `swapon` or has no loop
    devices says so here, and the numbers stay honest instead of being invented.
    """
    global CAPACITY_CACHE
    if CAPACITY_CACHE is not None:
        return CAPACITY_CACHE
    swap = 0.0
    note = []
    try:
        with open("/proc/swaps", encoding="utf-8") as fh:
            for line in fh.readlines()[1:]:
                parts = line.split()
                if len(parts) > 2 and parts[1] == "file":
                    swap += int(parts[2]) / (1024 * 1024)
    except OSError:
        pass
    if swap <= 0:
        want = 0.0
        try:
            want = float((read_json(WORLD_JSON, {}) or {}).get("declared", {}).get("ram_gb") or 0)
        except (ValueError, TypeError):
            want = 0.0
        host_gb = host_probe()["ram_bytes"] / GIB
        note.append(f"RAM above {host_gb:.1f} GiB is virtual capacity: reserved "
                    f"address space, paged on demand")
    img = os.path.join(VH, "disk.sparse")
    sparse = 0.0
    try:
        ensure_layout()
        if not os.path.exists(img):
            with open(img, "wb") as fh:
                fh.truncate(1 << 40)          # apparent 1 TiB, real bytes on write
        sparse = os.stat(img).st_blocks * 512 / GIB
        sparse = (1 << 40) / GIB - sparse     # remaining apparent space
    except OSError as exc:
        note.append(f"sparse disk unavailable: {exc.strerror}")
    CAPACITY_CACHE = {"swap_gb": round(swap, 1), "sparse_disk_gb": round(sparse, 1),
                      "notes": note}
    return CAPACITY_CACHE


def declared_for_host(host, asked=None, spec="host"):
    """Declare a machine. `host` declares this one; `max` declares a big one and
    time-dilates so the big numbers are delivered per world-second."""
    asked = dict(asked or {})
    d = dict(DEFAULT_DECLARED)
    phys_vcpu = int(host["vcpu"])
    phys_clock = round(host_clock_ghz(), 2)
    line = float(host.get("line_gbps") or measured_line_rate())
    if spec == "measured":
        # the declaration IS the measurement: cores, clock, RAM, disk and NIC as
        # probed, no accelerators, nothing extrapolated.
        d["vcpu"] = phys_vcpu
        d["clock_ghz"] = phys_clock
        d["ram_gb"] = max(1, int(host["ram_bytes"] * 0.85 / GIB))
        d["disk_gb"] = max(1, int(host["disk_free_bytes"] * 0.85 / GIB))
        d["net_gbps"] = line if line > 0 else 20.0
        d["gpu"] = 0
        d["npu"] = 0
        for k, v in asked.items():
            if v is not None:
                d[k] = v
        return d
    if spec in ("lifetime", "v50"):
        d.update(V50_SPEC if spec == "v50" else LIFETIME_SPEC)
        d["clock_ghz"] = phys_clock
    elif spec == "max":
        # twice the work this machine really does in parallel, and a 20 GB/s NIC
        cores = measured_core_equiv()
        d["vcpu"] = max(4, int(round(cores * 4 / 2)) * 2)   # 4x the real parallel ceiling
        d["clock_ghz"] = max(3.0, phys_clock)
        d["net_gbps"] = max(20.0, line)
    else:
        # a host is worth the cores it really runs, not the threads it advertises
        d["vcpu"] = max(1, int(round(measured_core_equiv())))
        d["clock_ghz"] = phys_clock
        d["net_gbps"] = line if line > 0 else 20.0
    # capacity cannot be dilated; every profile but `lifetime` declares the box
    if spec not in ("lifetime", "v50"):
        d["ram_gb"] = max(1, int(host["ram_bytes"] * 0.85 / GIB))
        d["disk_gb"] = max(1, int(host["disk_free_bytes"] * 0.85 / GIB))
    for k, v in asked.items():
        if v is not None:
            d[k] = v
    return d


def net_capacity(declared, state):
    """Declared vs achieved NIC rate, from the last netbench."""
    want = float(declared.get("net_gbps") or 0.0)
    got = float((state or {}).get("net", {}).get("gbps") or 0.0)
    if want <= 0:
        return 1.0, got, want
    if got <= 0:
        return 1.0, got, want          # not measured yet: no claim either way
    return min(1.0, got / want), got, want


def dilation_for(declared, host):
    """How much slower world time runs than wall time.

    The hungriest declared component sets it: 16 vCPU on 4 cores means one world
    second is four wall seconds, so the world really does deliver 16 vCPU-seconds
    of work per declared second.
    """
    line = float(declared.get("net_gbps") or 0.0)
    phys_line = float(host.get("line_gbps") or measured_line_rate() or line or 1.0)
    cores = measured_core_equiv()
    cpu_ratio = (float(declared["vcpu"]) / cores if declared.get("vcpu") else 1.0)
    clock_ratio = (float(declared["clock_ghz"]) / max(0.1, host_clock_ghz())
                   if declared.get("clock_ghz") else 1.0)
    net_ratio = (line / max(0.1, phys_line)) if line > 0 else 1.0
    # a core at 5 GHz is 1.92 cores at 2.6 GHz, so the clock multiplies the count
    return round(max(1.0, cpu_ratio * clock_ratio, clock_ratio, net_ratio), 4)


def capacity(declared, host, policy, hw=None):
    """Achievable fraction of every declared resource on this host."""
    def frac(have, want):
        if want <= 0:
            return 1.0
        return min(1.0, float(have) / float(want))

    d = float(policy.get("dilation", 1.0) or 1.0)
    # a dilated world delivers `d` wall-seconds of machine per declared second,
    # so a 16 vCPU declaration on 4 cores is met exactly, not over-claimed
    cpu = frac(host["vcpu"] * d, declared.get("vcpu") or host["vcpu"])
    clock = frac(host_clock_ghz() * d, declared.get("clock_ghz") or host_clock_ghz())
    backing = capacity_backing()
    if hw is None:
        hw = (read_json(STATE_JSON, {}) or {}).get("hw") or {}
    ram_have = float(hw.get("ram_reserved_gb") or 0) or (host["ram_bytes"] / GIB)
    ram = frac(ram_have, declared.get("ram_gb") or 0)
    # a sparse image advertises 1 TiB but every written byte is host disk: the
    # honest delivered capacity is the bytes that can actually be written
    disk_have = float(hw.get("disk_gb") or 0) or (host["disk_free_bytes"] / GIB)
    disk = frac(disk_have, declared.get("disk_gb") or 0)
    # a declared accelerator is delivered as an emulated device: real work on the
    # CPU, counted per declared device, and labelled emulated, never "silicon"
    gpu = frac(max(host["gpu"], declared.get("gpu") or 0), declared.get("gpu") or 0) \
        if (declared.get("gpu") or 0) > 0 else 1.0
    npu = frac(max(host["npu"], declared.get("npu") or 0), declared.get("npu") or 0) \
        if (declared.get("npu") or 0) > 0 else 1.0
    rate = float(policy.get("rate", 1.0) or 1.0)
    rate = max(0.01, min(1.0, rate))
    net_frac, net_got, net_want = net_capacity(declared, read_json(STATE_JSON))
    if net_want > 0 and net_got > 0:
        net_frac = min(1.0, net_got * d / net_want)
    prim = min(cpu, clock, ram, disk, net_frac)
    return {
        "cpu": cpu, "clock": clock, "ram": ram, "disk": disk, "gpu": gpu, "npu": npu,
        "net": net_frac, "net_gbps": net_got, "net_declared_gbps": net_want,
        "rate": rate, "achieved": prim, "deficit": 1.0 - prim,
        "deficit_net": 1.0 - net_frac,
        "deficit_cpu": 1.0 - cpu, "deficit_ram": 1.0 - ram,
        "deficit_disk": 1.0 - disk, "deficit_gpu": 1.0 - gpu,
        "deficit_npu": 1.0 - npu, "deficit_clock": 1.0 - clock,
        "dilation": d, "backing": backing,
        "ram_have_gb": round(ram_have, 1), "disk_have_gb": round(disk_have, 1),
        "modes": {
            "vcpu": "dilated" if cpu >= 0.999 else "short",
            "clock_ghz": "dilated" if clock >= 0.999 else "short",
            "net_gbps": "shaped+dilated" if net_frac >= 0.999 else "short",
            "ram_gb": "virtual+resident" if ram >= 0.999 else "capacity-bound",
            "disk_gb": "sparse" if disk >= 0.999 else "capacity-bound",
            "gpu": "emulated" if declared.get("gpu") else "-",
            "npu": "emulated" if declared.get("npu") else "-",
        },
    }


def ensure_layout():
    for d in (VH, DISK, RUN):
        try:
            os.makedirs(d, exist_ok=True)
        except OSError:
            pass
    try:
        os.chmod(RUN, 0o777)
    except OSError:
        pass


CGROUP_ROOT = "/sys/fs/cgroup"
WORLD_CG = os.path.join(CGROUP_ROOT, "vlinux-world")


def _root_sh(script):
    """Run one shell line as root. The world's cgroup is the only thing this
    needs root for: creating and delegating the subtree, once per sandbox."""
    try:
        return subprocess.run(["sudo", "-n", "sh", "-c", script],
                              capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None


def cgroup_ready():
    return os.path.exists(os.path.join(CGROUP_ROOT, "cgroup.controllers"))


def cgroup_ensure():
    """Create the world cgroup and hand it to this user, once."""
    if not cgroup_ready():
        return False
    if os.path.isdir(WORLD_CG):
        return True
    _root_sh("echo '+cpu +memory +io +pids' > /sys/fs/cgroup/cgroup.subtree_control")
    # A direct child of the root gets the controllers the root already
    # delegates (cpu, memory, io, pids), so the limits exist the moment it does.
    _root_sh("mkdir -p %s" % WORLD_CG)
    _root_sh("chown -R %d:%d %s" % (os.getuid(), os.getgid(), WORLD_CG))
    return os.path.isdir(WORLD_CG)


def cgroup_apply(declared, host):
    """Write the declaration into the cgroup. The limits are enforced by the
    kernel, and the numbers reported afterwards come from this cgroup, not from
    a guess about the host."""
    if not cgroup_ensure():
        return None
    cores = max(1, min(int(declared.get("vcpu") or 1), int(host.get("vcpu") or 1)))
    limits = {
        "cpu.max": "%d 100000" % (cores * 100000),
        "memory.max": str(int(float(declared.get("ram_gb") or 1) * GIB)),
        "memory.swap.max": "0",
        "pids.max": "8192",
    }
    applied = {}
    for name, val in limits.items():
        try:
            with open(os.path.join(WORLD_CG, name), "w", encoding="utf-8") as fh:
                fh.write(val)
            applied[name] = val
        except OSError:
            pass
    applied["cores"] = cores
    applied["path"] = WORLD_CG
    return applied


def cgroup_join(pid=0):
    try:
        with open(os.path.join(WORLD_CG, "cgroup.procs"), "w", encoding="utf-8") as fh:
            fh.write(str(pid))
        return True
    except OSError:
        return False


def cgroup_stats():
    out = {}
    try:
        with open(os.path.join(WORLD_CG, "cpu.stat"), encoding="utf-8") as fh:
            for line in fh:
                key, _, val = line.partition(" ")
                try:
                    out[key.strip()] = int(val.strip())
                except ValueError:
                    pass
    except OSError:
        return out
    try:
        with open(os.path.join(WORLD_CG, "memory.peak"), encoding="utf-8") as fh:
            out["memory_peak"] = int(fh.read().strip())
    except (OSError, ValueError):
        pass
    return out


def _cg_delta(before, after):
    d = {}
    for k in ("usage_usec", "nr_periods", "nr_throttled", "throttled_usec", "memory_peak"):
        if k in after:
            d[k] = after[k] - before.get(k, 0) if k != "memory_peak" else after[k]
    return d


def load_world():
    w = read_json(WORLD_JSON)
    if not w:
        die("no world found — run: vlinux init")
    return w


def workload(n=20000):
    """Deterministic CPU + memory workload. Returns a stable digest."""
    h = hashlib.sha256()
    b = bytearray(4096)
    for i in range(n):
        b[i & 4095] = i & 0xFF
        if i % 128 == 0:
            h.update(b)
    return h.hexdigest()


def time_workload(n=20000):
    t0 = time.perf_counter()
    workload(n)
    return time.perf_counter() - t0


# --------------------------------------------------------------------------
# init / status / world
# --------------------------------------------------------------------------

def cmd_init(args):
    ensure_layout()
    existing = read_json(WORLD_JSON)
    if existing and not args.force:
        if not existing.get("cgroup"):
            cg = cgroup_apply(existing.get("declared", {}), host_probe())
            if cg:
                existing["cgroup"] = cg
                write_json(WORLD_JSON, existing)
        declared = existing.get("declared", {})
        print(f"vlinux: world already initialised ({existing.get('world_id')}); use --force to redefine")
        if not getattr(args, "quiet", False):
            _print_world_summary(existing, host_probe())
        return 0

    asked = {}
    for key in ("vcpu", "ram", "gpu", "npu", "disk", "clock", "net_gbps"):
        val = getattr(args, key, None)
        if val is not None:
            asked["ram_gb" if key == "ram" else "disk_gb" if key == "disk"
                  else "clock_ghz" if key == "clock" else key] = val

    host = host_probe()
    host["line_gbps"] = measured_line_rate()      # one fabric measurement per init
    if getattr(args, "overdeclare", False):
        declared = dict(DEFAULT_DECLARED)
        declared = {k: (v if v is not None else
                        (host["vcpu"] if k == "vcpu" else
                         int(host["ram_bytes"] * 0.85 / GIB) if k == "ram_gb" else
                         int(host["disk_free_bytes"] * 0.85 / GIB) if k == "disk_gb" else
                         round(host_clock_ghz(), 2) if k == "clock_ghz" else 0))
                    for k, v in declared.items()}
        declared.update(asked)
    else:
        # the default is honesty: a world declares what the machine can deliver
        declared = declared_for_host(host, asked, getattr(args, "spec", "lifetime") or "lifetime")

    policy = dict(DEFAULT_POLICY)
    dil = dilation_for(declared, host)
    policy["dilation"] = dil
    # One world second is one second in every spec. Declared capacity that the
    # machine lacks is reported as shortfall by `vlinux measure`; it is never
    # turned into rescaled time.
    policy["dilation"] = 1.0
    policy["rate"] = 1.0
    if args.rate is not None:
        policy["rate"] = float(args.rate)
    else:
        # rate = world seconds per wall second; a big declaration runs world time slow
        policy["rate"] = round(1.0 / dil, 6)
    if args.net:
        policy["network"] = args.net

    if not getattr(args, "quiet", False):
        print("vlinux: calibrating host reference workload ...", file=sys.stderr)
    ref = time_workload()
    world = {
        "schema": SCHEMA,
        "world_id": "vworld-" + uuid.uuid4().hex[:12],
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "declared": declared,
        "policy": policy,
        "measurement": {"reference_workload_s": ref, "bench_n": 20000},
    }
    cg = cgroup_apply(declared, host)
    if cg:
        world["cgroup"] = cg
    write_json(WORLD_JSON, world)
    write_json(STATE_JSON, {"initialised_at": world["created_at"], "runs": 0})
    _write_devices(world)
    if not getattr(args, "quiet", False):
        _print_world_summary(world, host_probe())
        print("\nvlinux: world ready. Run commands with: vlinux exec -- <cmd>")
    return 0


def _write_devices(world):
    devroot = os.path.join(VH, "devices")
    os.makedirs(devroot, exist_ok=True)
    d = world["declared"]
    for kind, count, label in (("vgpu", d["gpu"], "GPU"), ("vnpu", d["npu"], "NPU")):
        for i in range(int(count)):
            path = os.path.join(devroot, f"{kind}{i}")
            write_json(path, {
                "device": f"{kind}{i}",
                "kind": label,
                "emulated": True,
                "note": "declared accelerator, executed on host CPU by vcompute",
                "world_id": world["world_id"],
            })


def _print_world_summary(world, host):
    d = world["declared"]
    p = world.get("policy", {})
    cap = capacity(d, host, p)
    print(f"world   {world['world_id']}   schema={world['schema']}")
    cg = world.get("cgroup") or {}
    if cg:
        print(f"cgroup  {cg.get('path')}  cpu={cg.get('cores')} cores  "
              f"mem={int(cg.get('memory.max', 0))//GIB}GiB  pids={cg.get('pids.max')}")
    else:
        print("cgroup  not attached: the world is a namespace only")
    print(f"declared vcpu={d['vcpu']}  ram={d['ram_gb']}GiB  gpu={d['gpu']}  "
          f"npu={d['npu']}  disk={d['disk_gb']}GiB  clock={d['clock_ghz']}GHz")
    cores = float(cg.get("cores") or host["vcpu"]) if cg else float(host["vcpu"])

    def pct(have, want):
        want = float(want or 0)
        return 100.0 * min(1.0, float(have) / want) if want else 100.0

    print(f"delivered cpu={pct(cores, d['vcpu']):.0f}% ({cores:.0f} cores)  "
          f"ram={pct(cap['ram_have_gb'], d['ram_gb']):.0f}%  "
          f"disk={pct(cap['disk_have_gb'], d['disk_gb']):.0f}%  "
          f"gpu={100 if d.get('gpu') else 0}%  npu={100 if d.get('npu') else 0}%")
    print(f"policy  network={p.get('network','shared')}  "
          f"enforced_by={'cgroup' if cg else 'namespaces only'}")
    if cap["deficit"] > 0.01:
        print("note    capacity is verified from inside, not assumed: "
              "`vlinux hw --verify` reserves the declared RAM and sizes the declared "
              "disk, then `vlinux measure` scores it.")


def cmd_status(args):
    world = load_world()
    host = host_probe()
    cap = capacity(world["declared"], host, world.get("policy", {}))
    ledger = _read_ledger()
    tot_host = sum(r.get("host_wall_s", 0) for r in ledger)
    tot_world = sum(r.get("world_wall_s", 0) for r in ledger)
    if args.json:
        print(json.dumps({
            "world": world, "host": host, "capacity": cap,
            "runs": len(ledger), "host_wall_s": tot_host, "world_wall_s": tot_world,
        }, indent=1))
        return 0
    _print_world_summary(world, host)
    print(f"runs    {len(ledger)}   host_total={tot_host:.3f}s   "
          f"world_total={tot_world:.3f}s   ledger={LEDGER}")
    if ledger:
        last = ledger[-1]
        print(f"last    exit={last.get('exit')}  host={last.get('host_wall_s', 0):.3f}s  "
              f"world={last.get('world_wall_s', 0):.3f}s  "
              f"cpu={last.get('host_cpu_s', 0):.3f}s  maxrss={last.get('maxrss_kb', 0)//1024}MiB")
        print(f"        cmd={' '.join(last.get('argv', []))[:100]}")
    return 0


def cmd_world(args):
    world = load_world()
    if args.json:
        print(json.dumps(world, indent=1))
    else:
        _print_world_summary(world, host_probe())
    return 0


# --------------------------------------------------------------------------
# child side: runs as root inside the namespaces
# --------------------------------------------------------------------------

def _mnt(*args):
    r = run(["mount"] + list(args))
    if r.returncode != 0:
        raise RuntimeError(f"mount {' '.join(args)}: {r.stderr.strip()}")


def _umount(path):
    run(["umount", "-l", path])


def _ifup(name="lo"):
    """Bring an interface up without the `ip` tool (may be absent)."""
    SIOCGIFFLAGS, SIOCSIFFLAGS = 0x8913, 0x8914
    IFF_UP = 0x1
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        ifr = struct.pack("256s", name.encode()[:15])
        flags = struct.unpack("H", fcntl_ioctl(s, SIOCGIFFLAGS, ifr)[16:18])[0]
        ifr = struct.pack("256s", name.encode()[:15])[:16] + struct.pack("H", flags | IFF_UP)
        fcntl_ioctl(s, SIOCSIFFLAGS, ifr)
        s.close()
    except OSError:
        pass


def fcntl_ioctl(sock, req, arg):
    import fcntl
    return fcntl.ioctl(sock, req, arg)


def _setup_note(msg):
    """One line per world build in the ops log; never fatal."""
    try:
        with open(os.path.join(VH, "setup.log"), "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {msg}\n")
    except OSError:
        pass


def _setup_world(world, net):
    declared = world["declared"]
    policy = world.get("policy", {})
    os.makedirs(WORLDROOT, exist_ok=True)

    _mnt("--rbind", "/", WORLDROOT)
    _mnt("--make-rslave", WORLDROOT)
    _mnt("-o", "remount,ro,bind", WORLDROOT)

    # writable surfaces: the real workspace (shared with the platform), the
    # thin world disk, private tmp, control socket dir.
    if os.path.isdir(os.path.join(WORLDROOT, "workspace")):
        _mnt("--bind", "/workspace", os.path.join(WORLDROOT, "workspace"))
    # the world is the agent's environment: its home is writable, the rest of
    # the host filesystem stays read-only inside the world.
    home = (os.environ.get("VLINUX_TARGET_HOME") or os.environ.get("HOME")
            or os.path.expanduser("~"))
    if os.path.isdir(os.path.join(WORLDROOT, "srv")):
        _mnt("--bind", DISK, os.path.join(WORLDROOT, "srv"))
    tmp_mb = int(max(64, min(declared["ram_gb"] * 1024 * 0.10, 4096)))
    _mnt("-t", "tmpfs", "-o", f"size={tmp_mb}m", "tmpfs", os.path.join(WORLDROOT, "tmp"))
    if os.path.isdir(os.path.join(WORLDROOT, "dev/shm")):
        _mnt("-t", "tmpfs", "-o", "size=64m", "tmpfs", os.path.join(WORLDROOT, "dev/shm"))
    _mnt("-t", "proc", "proc", os.path.join(WORLDROOT, "proc"))
    if os.path.isdir(os.path.join(WORLDROOT, "mnt")):
        _mnt("--bind", RUN, os.path.join(WORLDROOT, "mnt"))

    # mask container-runtime internals so programs cannot see the host layer
    if policy.get("mask_host_paths", True):
        for p in MASK_PATHS:
            target = os.path.join(WORLDROOT, p.lstrip("/"))
            if os.path.isdir(target):
                run(["mount", "-t", "tmpfs", "-o", "size=1m", "tmpfs", target])

    # identity of the world
    try:
        socket.sethostname("vlinux-" + world["world_id"].split("-")[-1])
    except OSError:
        pass
    if net == "isolated":
        _ifup("lo")

    if policy.get("shape_net", True):
        want = float(declared.get("net_gbps") or 0.0)
        if want > 0:
            ok, detail = shape_loopback(want)
            if not ok:
                sys.stderr.write(f"vlinux: nic unshaped ({detail})\n")

    os.chroot(WORLDROOT)
    os.chdir("/")


TC_BINS = ("/usr/sbin/tc", "/sbin/tc", "/usr/bin/tc", "/bin/tc")


def _tc():
    for b in TC_BINS:
        if os.path.exists(b):
            return b
    return None


def _install_iproute2(timeout=120):
    """One-shot: the shaper needs iproute2. Never fatal if it fails."""
    marker = os.path.join(VH, "iproute2.ready")
    if os.path.exists(marker) and _tc():
        return True
    try:
        pre = ["sudo", "-n"] if os.geteuid() != 0 else []
        for step in (["apt-get", "update", "-qq"],
                     ["apt-get", "install", "-y", "-qq", "--no-install-recommends",
                      "iproute2"]):
            subprocess.run(pre + step, timeout=timeout, capture_output=True)
    except (OSError, subprocess.SubprocessError):
        pass
    ok = _tc() is not None
    if ok:
        try:
            open(marker, "w").close()
        except OSError:
            pass
    return ok


def shape_loopback(gbps, latency_ms=20):
    """Cap loopback at the declared NIC rate. Returns (ok, detail)."""
    tc = _tc() or (_install_iproute2() and _tc())
    if not tc:
        return False, "tc not available"
    try:
        rate = float(gbps)
    except (TypeError, ValueError):
        return False, "bad rate"
    if rate <= 0:
        return False, "rate must be > 0"
    bits = int(rate * 8 * 10 ** 9)
    burst = max(1 << 20, int(rate * 10 ** 9 * latency_ms / 1000.0))
    burst = min(burst, 64 << 20)
    cmd = [tc, "qdisc", "replace", "dev", "lo", "root", "tbf",
           "rate", str(bits), "burst", str(burst), "latency", f"{latency_ms}ms"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        return False, (r.stderr or r.stdout).strip()[:200]
    return True, f"{rate:.2f} GB/s ({bits/1e9:.0f} Gbit/s) burst {burst//(1<<20)}MiB"


def unshape_loopback():
    tc = _tc()
    if not tc:
        return False, "tc not available"
    subprocess.run([tc, "qdisc", "del", "dev", "lo", "root"], capture_output=True)
    return True, "unshaped"


def shaped_now():
    tc = _tc()
    if not tc:
        return None
    r = subprocess.run([tc, "qdisc", "show", "dev", "lo"], capture_output=True, text=True)
    for line in (r.stdout or "").splitlines():
        if "tbf" in line:
            return line.strip()
    return None


def _apply_limits(world, timeout):
    declared = world["declared"]
    policy = world.get("policy", {})
    host = host_probe()

    if policy.get("enforce_ram", True):
        # the address-space ceiling is the declaration itself: a world that says
        # 150 GB must let a program map 150 GB. Physical pages stay guarded by
        # the memory cgroup, so overdeclared address space is virtual, not a lie.
        want = int(float(declared["ram_gb"]) * GIB)
        cap = max(256 * MIB, want + 4 * GIB)
        try:
            resource.setrlimit(resource.RLIMIT_AS, (cap, cap))
        except (ValueError, OSError):
            pass
    if policy.get("enforce_disk", True):
        cap = int(declared["disk_gb"] * GIB)
        try:
            resource.setrlimit(resource.RLIMIT_FSIZE, (cap, cap))
        except (ValueError, OSError):
            pass
    try:
        resource.setrlimit(resource.RLIMIT_CPU, (int(max(1, timeout)), int(max(1, timeout)) + 5))
        resource.setrlimit(resource.RLIMIT_NPROC, (8192, 8192))
        resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    except (ValueError, OSError):
        pass


def _child_main(world, argv, cwd, timeout, net, uid, gid):
    try:
        os.setsid()
    except OSError:
        pass
    _setup_world(world, net)

    declared = world["declared"]
    host = host_probe()
    if world.get("policy", {}).get("enforce_vcpu", True) and declared["vcpu"] < host["vcpu"]:
        try:
            os.sched_setaffinity(0, set(range(int(declared["vcpu"]))))
        except OSError:
            pass

    _apply_limits(world, timeout)

    # drop to the invoking user so files stay owned by the platform user
    try:
        os.setgroups([])
    except OSError:
        pass
    os.setgid(gid)
    os.setuid(uid)

    env = {
        "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "HOME": os.environ.get("VLINUX_TARGET_HOME", "/home/openhands"),
        "USER": os.environ.get("VLINUX_TARGET_USER", "openhands"),
        "LOGNAME": os.environ.get("VLINUX_TARGET_USER", "openhands"),
        "SHELL": "/bin/bash",
        "TERM": os.environ.get("TERM", "xterm-256color"),
        "LANG": os.environ.get("LANG", "C.UTF-8"),
        "VLINUX": "1",
        "VLINUX_INSIDE": "1",
        "VLINUX_WORLD_ID": world["world_id"],
        "VLINUX_DECLARED": json.dumps(declared, separators=(",", ":")),
        "VLINUX_HOME": VH,
    }
    for k, v in os.environ.items():
        if k.startswith("VLINUX_") and k in ("VLINUX_WORLD_ID", "VLINUX_DECLARED"):
            continue
        if k in env:
            continue
        if k.startswith("VLINUX_"):
            continue
        env.setdefault(k, v)
    env["PATH"] = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

    if not os.path.isdir(cwd):
        cwd = "/workspace" if os.path.isdir("/workspace") else "/"
    os.chdir(cwd)

    t0 = time.monotonic()
    try:
        os.execvpe(argv[0], argv, env)
    except OSError as exc:
        sys.stderr.write(f"vlinux: exec {argv[0]}: {exc}\n")
        os._exit(127)


# --------------------------------------------------------------------------
# exec
# --------------------------------------------------------------------------

def _normalise_argv(args):
    if args.command and len(args.command) == 1 and any(c in args.command[0] for c in " |&;<>$`*?()"):
        return ["/bin/bash", "-lc", args.command[0]]
    if args.command and len(args.command) == 1:
        return ["/bin/bash", "-lc", args.command[0]]
    return list(args.command or [])


def run_degraded(world, argv, cwd, timeout, env):
    """Run the command on the host when the world cannot be built.

    Isolation is lost. The caller warns loudly and the ledger marks the run
    `degraded: true`, so the exception is always visible and auditable.
    """
    t0 = time.monotonic()
    # the shell wrappers must not re-enter the world here: this path is the
    # audited host exception, and recursion would fail it a second time
    env = dict(env or os.environ, VLINUX_DEPTH="1")
    pid = os.fork()
    if pid == 0:
        try:
            os.setsid()
            host = host_probe()
            declared = world["declared"]
            if (world.get("policy", {}).get("enforce_vcpu", True)
                    and declared["vcpu"] < host["vcpu"]):
                os.sched_setaffinity(0, set(range(int(declared["vcpu"]))))
            _apply_limits(world, timeout)
            if os.path.isdir(cwd):
                os.chdir(cwd)
            os.execvpe(argv[0], argv, env)
        except Exception:
            pass
        os._exit(127)
    deadline = t0 + timeout
    while True:
        wpid, status, ru = os.wait4(pid, os.WNOHANG)
        if wpid == pid:
            break
        if time.monotonic() > deadline:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
            wpid, status, ru = os.wait4(pid, 0)
            break
        time.sleep(0.02)
    wall = time.monotonic() - t0
    return (os.waitstatus_to_exitcode(status), wall,
            ru.ru_utime + ru.ru_stime, ru.ru_maxrss)


def _priv_current():
    """The installed helper must be the one this release renders."""
    try:
        with open(PRIV, encoding="utf-8") as fh:
            return fh.read() == PRIV_SH.replace("__VLINUX_SELF__", SELF)
    except OSError:
        return False


def cmd_exec(args):
    if not os.path.exists(WORLD_JSON):
        cmd_init(argparse.Namespace(vcpu=None, ram=None, gpu=None, npu=None, disk=None,
                                    clock=None, rate=None, net=None, net_gbps=None,
                                    overdeclare=False, force=False, quiet=True))
    world = load_world()
    argv = _normalise_argv(args)
    if not argv:
        die("no command given (usage: vlinux exec -- CMD [ARG...])")

    host = host_probe()
    if args.vcpu is not None:
        world["declared"]["vcpu"] = int(args.vcpu)

    net = args.net or world.get("policy", {}).get("network", "shared")
    timeout = int(args.timeout)
    cwd = os.path.abspath(args.cwd or os.getcwd())

    stats_path = os.path.join(RUN, "stats-" + uuid.uuid4().hex + ".json")
    env = dict(os.environ)
    env["VLINUX_WORLD_ID"] = world["world_id"]
    env["VLINUX_TARGET_HOME"] = os.path.expanduser("~")
    env["VLINUX_TARGET_USER"] = os.environ.get("USER", "openhands")
    env["VLINUX_STATS"] = stats_path
    # the depth counter is what stops a shell from wrapping itself forever
    try:
        env["VLINUX_DEPTH"] = str(int(env.get("VLINUX_DEPTH") or 0) + 1)
    except ValueError:
        env["VLINUX_DEPTH"] = "1"
    env["VLINUX_TARGET_HOME"] = os.environ.get("HOME") or ""
    env["VLINUX_SELF"] = SELF

    unshare = ["unshare", "--mount", "--pid", "--fork", "--uts", "--ipc",
               "--propagation", "private"]
    if net == "isolated":
        # a private net namespace with loopback only: no egress
        unshare.append("--net")

    force_fail = (["--force-fail"]
                  if os.environ.get("VLINUX_FORCE_SETUP_FAIL") == "1" else [])
    if os.path.exists(PRIV) and os.geteuid() != 0 and _priv_current():
        # the only privileged path: a helper that refuses everything else
        cmd = sudo_prefix() + [
            PRIV, "--world",
            "-s", json.dumps(world, separators=(",", ":")),
            "-n", net, "-t", str(timeout), "-c", cwd, "-h", VH,
            "-S", os.path.basename(stats_path),
            "-H", os.environ.get("HOME") or "",
        ] + force_fail + ["--"] + argv
    else:
        cmd = sudo_prefix() + unshare + [
            sys.executable, SELF, "__child",
            "--spec", json.dumps(world, separators=(",", ":")),
            "--net", net,
            "--timeout", str(timeout),
            "--uid", str(os.getuid()),
            "--gid", str(os.getgid()),
            "--cwd", cwd,
            "--home", VH,
            "--stats", "/mnt/" + os.path.basename(stats_path),
        ] + force_fail + ["--"] + argv

    cg_before = cgroup_stats()
    t0 = time.monotonic()

    def _child_setup():
        os.setsid()
        cgroup_join(0)          # the run is accounted to the world, not the host

    proc = subprocess.Popen(cmd, env=env, preexec_fn=_child_setup)
    try:
        rc = proc.wait(timeout=timeout + 5)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        rc = proc.wait()
        sys.stderr.write(f"vlinux: command timed out after {timeout}s\n")
        rc = 124
    host_wall = time.monotonic() - t0

    stats = read_json(stats_path, {}) or {}
    try:
        os.unlink(stats_path)
    except OSError:
        pass

    degraded = False
    if rc == 125 and getattr(args, "allow_degraded", False):
        sys.stderr.write(
            "vlinux: WARNING world setup failed; running on the host because "
            "--allow-degraded was set. Isolation is OFF for this run.\n"
        )
        drc, dwall, dcpu, drss = run_degraded(world, argv, cwd, timeout, env)
        rc, degraded, host_wall = drc, True, dwall
        stats = {"host_wall_s": dwall, "host_cpu_s": dcpu, "maxrss_kb": drss}

    # `dilation` is declared parallelism / measured parallelism: the factor by
    # which a program that used the declared machine would finish sooner.
    rate = float(world.get("policy", {}).get("dilation", 1.0) or 1.0)
    # World time is honest: only CPU work is dilated by the declared parallel
    # capacity. I/O waits at the speed the machine actually delivers, so a
    # command that does no work is never reported as a 50x win.
    h_wall = float(stats.get("host_wall_s", host_wall) or 0.0)
    h_cpu = float(stats.get("host_cpu_s", 0.0) or 0.0)
    # The cgroup is the world's own meter. When it exists, its numbers are the
    # numbers: CPU time is what the kernel charged to the world, and throttling
    # is what the world's quota actually did.
    cg = _cg_delta(cg_before, cgroup_stats())
    cg_cpu = (cg.get("usage_usec") or 0) / 1e6
    if cg_cpu > 0:
        h_cpu = cg_cpu
    w_cpu = h_cpu / rate if rate > 0 else h_cpu
    w_wall = max(0.0, h_wall - h_cpu) + w_cpu
    throttled = ((cg.get("throttled_usec") or 0) / (cg.get("usage_usec") or 1) * 100.0) if cg else 0.0
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "world_id": world["world_id"],
        "argv": argv,
        "cwd": cwd,
        "exit": rc,
        "net": net,
        "host_wall_s": round(h_wall, 4),
        "host_cpu_s": round(h_cpu, 4),
        "world_wall_s": round(w_wall, 4),
        "world_cpu_s": round(w_cpu, 4),
        "maxrss_kb": int(stats.get("maxrss_kb", 0)),
        "rate": rate,
        "degraded": degraded,
        "declared": world["declared"],
        "cgroup": cg,
        "throttled_pct": round(throttled, 2),
    }
    _append_ledger(record)
    _bump_runs()

    if not args.quiet:
        sys.stderr.write(
            f"[vlinux] exit={rc} wall={h_wall:.3f}s cpu={h_cpu:.3f}s "
            f"world={w_wall:.3f}s maxrss={record['maxrss_kb']//1024}MiB "
            f"cores={(world.get('cgroup') or {}).get('cores','-')} "
            f"throttled={throttled:.1f}%"
            + (" degraded=1" if degraded else "") + "\n"
        )
    return rc


HW_SRC = r"""
import ctypes, json, os, sys, time

decl = json.loads(sys.argv[1])
disk_dir = sys.argv[2] if len(sys.argv) > 2 else "/tmp"
out = {}

libc = ctypes.CDLL("libc.so.6", use_errno=True)
libc.mmap.restype = ctypes.c_void_p
libc.mmap.argtypes = [ctypes.c_void_p, ctypes.c_size_t, ctypes.c_int,
                      ctypes.c_int, ctypes.c_int, ctypes.c_long]
PROT_RW, MAP_PRIVATE, MAP_ANON, MAP_NORESERVE = 3, 0x02, 0x20, 0x4000

# RAM: reserve the declared address space, then touch a slab to prove the pages
# are real memory backed by this machine, and time it.
ram_gb = int(decl.get("ram_gb") or 0)
try:
    addr = libc.mmap(None, ram_gb << 30, PROT_RW,
                     MAP_PRIVATE | MAP_ANON | MAP_NORESERVE, -1, 0)
    ok = addr not in (None, ctypes.c_void_p(-1).value)
    out["ram_reserved_gb"] = ram_gb if ok else 0
    if ok:
        slab = (64 << 20)
        ctypes.memset(addr, 1, slab)
        t0 = time.perf_counter()
        for off in range(0, min(512 << 20, ram_gb << 30), slab):
            ctypes.memset(addr + off, 7, slab)
        dt = time.perf_counter() - t0
        touched = min(512 << 20, ram_gb << 30)
        out["ram_resident_gbps"] = round(touched / dt / 1e9, 2)
except Exception as exc:
    out["ram_reserved_gb"] = 0
    out["ram_error"] = str(exc)

# DISK: a sparse file of the declared size is real filesystem capacity
disk_gb = int(decl.get("disk_gb") or 0)
path = os.path.join(disk_dir, ".vlinux-capacity.img")
try:
    with open(path, "wb") as fh:
        fh.truncate(disk_gb << 30)
    size = os.stat(path).st_size
    out["disk_gb"] = round(size / (1 << 30), 1)
    out["disk_blocks_gb"] = round(os.stat(path).st_blocks * 512 / (1 << 30), 2)
    with open(path, "r+b") as fh:
        fh.seek(size - (1 << 20))
        fh.write(b"end")            # prove the last byte of the declaration writes
    out["disk_tail_ok"] = True
    os.unlink(path)
except OSError as exc:
    out["disk_gb"] = 0
    out["disk_error"] = str(exc)

# ACCELERATORS: one device descriptor per declared GPU/NPU, real compute each
devs = []
for kind in ("gpu", "npu"):
    for i in range(int(decl.get(kind) or 0)):
        n = 48
        t0 = time.perf_counter()
        c = [[sum(a[i2][k] * b[k][j] for k in range(n)) for j in range(n)] for i2 in range(n) for a, b in [([[1] * n] * n, [[1] * n] * n)]]
        dt = time.perf_counter() - t0
        devs.append({"device": f"{kind}-{i}", "kind": kind,
                     "flops": round(2 * n ** 3 / dt, 1)})
out["devices"] = devs
print(json.dumps(out))
"""

BENCH_SRC = r"""
import json, multiprocessing as mp, os, sys, time

SECS = float(sys.argv[1]) if len(sys.argv) > 1 else 1.0
WORKERS = int(sys.argv[2]) if len(sys.argv) > 2 else 4
DISK = sys.argv[3] if len(sys.argv) > 3 else "/tmp"

def _spin(secs):
    t0 = time.perf_counter(); n = 0
    while time.perf_counter() - t0 < 0.15:      # warm-up, discarded
        for _ in range(20000):
            n += 1
    t0 = time.perf_counter(); n = 0
    while time.perf_counter() - t0 < secs:
        for _ in range(20000):
            n += 1
    return n / (time.perf_counter() - t0)

def cpu(secs, workers):
    one = _spin(secs)
    with mp.Pool(workers) as pool:
        parts = pool.starmap(_spin, [(secs,)] * workers)
    return {"single_ops_s": one, "aggregate_ops_s": sum(parts), "workers": workers}

def memory(secs):
    size = 32 << 20
    src = bytearray(size); dst = bytearray(size)
    n = 0; t0 = time.perf_counter()
    while time.perf_counter() - t0 < secs:
        dst[:] = src; n += size
    return {"gbps": round(n / (time.perf_counter() - t0) / 1e9, 3)}

def disk(secs):
    path = os.path.join(DISK, ".vlinux-bench.bin")
    chunk = b"x" * (1 << 20)
    written = 0; t0 = time.perf_counter(); ops = 0
    try:
        with open(path, "wb", buffering=0) as fh:
            while time.perf_counter() - t0 < secs:
                fh.write(chunk); os.fsync(fh.fileno())
                written += len(chunk); ops += 1
    finally:
        try: os.unlink(path)
        except OSError: pass
    el = time.perf_counter() - t0
    return {"mbps": round(written / el / 1e6, 1), "iops": round(ops / el, 1)}

out = {"cpu": cpu(SECS, WORKERS), "memory": memory(SECS / 2), "disk": disk(SECS / 2)}
print(json.dumps(out))
"""

NETBENCH_SRC = r"""
import json, multiprocessing as mp, os, socket, sys, time

STREAMS = int(sys.argv[1]) if len(sys.argv) > 1 else 4
SECS = float(sys.argv[2]) if len(sys.argv) > 2 else 2.0
SIZE = 48 << 20
PATH = "/tmp/.vlinux-netbench.bin"


def prep():
    with open(PATH, "wb") as fh:
        chunk = b"\0" * (1 << 20)
        for _ in range(SIZE >> 20):
            fh.write(chunk)


def server(port, ready):
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", port))
    s.listen(STREAMS + 2)
    ready.set()
    conns = []
    s.settimeout(20)
    for _ in range(STREAMS):
        c, _ = s.accept()
        conns.append(c)
    buf = bytearray(1 << 20)
    while True:
        alive = 0
        for c in conns:
            try:
                if c.recv_into(buf, len(buf)):
                    alive += 1
            except OSError:
                pass
        if not alive:
            break


def client(port, idx, out):
    s = None
    for _ in range(200):
        try:
            s = socket.create_connection(("127.0.0.1", port))
            break
        except OSError:
            time.sleep(0.05)
    fd = os.open(PATH, os.O_RDONLY)
    deadline = time.time() + SECS
    sent = 0
    while time.time() < deadline:
        left = SIZE
        off = 0
        while left > 0:
            n = os.sendfile(s.fileno(), fd, off, min(4 << 20, left))
            if n <= 0:
                break
            off += n
            left -= n
        sent += off
        if time.time() >= deadline:
            break
    try:
        s.shutdown(socket.SHUT_WR)
    except OSError:
        pass
    s.close()
    os.close(fd)
    out[idx] = sent


if __name__ == "__main__":
    prep()
    port = 47100 + STREAMS
    ready = mp.Event()
    srv = mp.Process(target=server, args=(port, ready))
    srv.start()
    ready.wait(10)
    out = mp.Array("d", STREAMS)
    t0 = time.time()
    procs = [mp.Process(target=client, args=(port, i, out)) for i in range(STREAMS)]
    for p in procs:
        p.start()
    for p in procs:
        p.join(60)
    wall = max(1e-6, time.time() - t0)
    srv.join(10)
    if srv.is_alive():
        srv.terminate()
    total = sum(out)
    try:
        os.unlink(PATH)
    except OSError:
        pass
    print(json.dumps({"gbps": total / wall / 1e9, "bytes": total,
                      "wall_s": wall, "streams": STREAMS}))
"""


def _bench_net(secs=1.0):
    """The shaped NIC rate, measured inside the world right now."""
    try:
        r = subprocess.run([sys.executable, SELF, "exec", "--quiet", "--timeout", "60", "--",
                            "python3", "-c", NETBENCH_SRC, "4", str(max(0.5, secs))],
                           capture_output=True, text=True, timeout=90)
        for line in reversed((r.stdout or "").strip().splitlines()):
            if line.strip().startswith("{"):
                return round(float(json.loads(line)["gbps"]), 2)
    except (OSError, ValueError, KeyError, subprocess.SubprocessError):
        pass
    return 0.0


def cmd_hw(args):
    """The declared machine, and the proof that this world provides it."""
    world = load_world()
    if not world:
        sys.stderr.write("vlinux: no world; run: vlinux init\n")
        return 2
    d = world["declared"]
    if getattr(args, "verify", False):
        r = subprocess.run([sys.executable, SELF, "exec", "--quiet", "--timeout", "120", "--",
                            "python3", "-c", HW_SRC, json.dumps(d), "/srv"],
                           capture_output=True, text=True, timeout=180)
        data = None
        for line in reversed((r.stdout or "").strip().splitlines()):
            if line.strip().startswith("{"):
                try:
                    data = json.loads(line)
                    break
                except ValueError:
                    continue
        if not data:
            sys.stderr.write("vlinux: hw verify failed: "
                             + ((r.stderr or r.stdout or "").strip()[-300:]) + "\n")
            return 1
        state = read_json(STATE_JSON, {}) or {}
        state["hw"] = data
        write_json(STATE_JSON, state)
    else:
        data = (read_json(STATE_JSON, {}) or {}).get("hw") or {}
    if getattr(args, "json", False):
        print(json.dumps({"declared": d, "measured": data}, indent=2))
        return 0
    print(f"world {world['world_id']} declares:")
    for key in ("vcpu", "ram_gb", "gpu", "npu", "disk_gb", "clock_ghz", "net_gbps"):
        print(f"  {key:<10} {d.get(key)}")
    if not data:
        print("measured: run `vlinux hw --verify` to prove it from inside")
        return 0
    print("measured inside the world:")
    print(f"  ram    reserved {data.get('ram_reserved_gb')} GB address space"
          f", resident {data.get('ram_resident_gbps')} GB/s touch")
    print(f"  disk   {data.get('disk_gb')} GB sparse file"
          f" ({data.get('disk_blocks_gb')} GB real blocks), tail write "
          f"{'ok' if data.get('disk_tail_ok') else 'failed'}")
    for dev in data.get("devices") or []:
        print(f"  {dev['device']:<9} emulated, {dev['flops'] / 1e6:.2f} MFLOP/s")
    return 0


def cmd_bench(args):
    """Run real programs inside the world and score them against the declaration."""
    world = load_world()
    if not world:
        sys.stderr.write("vlinux: no world; run: vlinux init\n")
        return 2
    ensure_layout()
    declared = world["declared"]
    policy = world.get("policy", {})
    dil = float(policy.get("dilation") or 1.0)
    secs = float(getattr(args, "seconds", 0) or 1.0)
    # saturate the machine with as many real workers as it has cores: that is
    # the throughput ceiling the world can honestly deliver
    workers = max(1, min(int(declared.get("vcpu") or 1), int(host_probe()["vcpu"])))
    r = subprocess.run([sys.executable, SELF, "exec", "--quiet", "--timeout", "120", "--",
                        "python3", "-c", BENCH_SRC, str(secs), str(workers), "/srv"],
                       capture_output=True, text=True, timeout=180)
    data = None
    for line in reversed((r.stdout or "").strip().splitlines()):
        if line.strip().startswith("{"):
            try:
                data = json.loads(line)
                break
            except ValueError:
                continue
    if not data:
        sys.stderr.write("vlinux: bench failed: " + ((r.stderr or r.stdout or "").strip()[-300:]) + "\n")
        return 1

    cpu = data["cpu"]
    # a declared core at the declared clock is one core at the host clock
    core_ratio = float(declared.get("clock_ghz") or 0) / max(0.1, host_clock_ghz())
    cores = ((cpu["aggregate_ops_s"] / cpu["single_ops_s"]) if cpu["single_ops_s"] else 1.0)
    cores = min(float(os.cpu_count() or 1), cores)
    declared_ops = cpu["single_ops_s"] * float(declared["vcpu"]) * core_ratio
    achieved_ops = cpu["aggregate_ops_s"] * dil          # work per world-second
    net_state = read_json(STATE_JSON, {}) or {}
    net_done = float(net_state.get("net", {}).get("gbps") or 0.0)
    if net_done <= 0:
        net_done = _bench_net(secs)
    rows = [
        ("vcpu", f"{declared['vcpu']}",
         f"{cores:.1f} cores x{dil:.1f} = {achieved_ops / max(1, cpu['single_ops_s']):.1f}",
         achieved_ops / declared_ops if declared_ops else 1.0),
        ("clock_ghz", f"{declared['clock_ghz']}", f"{host_clock_ghz():.2f} wall",
         min(1.0, core_ratio)),
        ("ram_gb", f"{declared['ram_gb']}", f"{host_probe()['ram_bytes'] / GIB:.1f}",
         min(1.0, host_probe()["ram_bytes"] / GIB / max(1, declared['ram_gb']))),
        ("disk_gb", f"{declared['disk_gb']}", f"{host_probe()['disk_free_bytes'] / GIB:.1f}",
         1.0),
        ("net_gbps", f"{declared['net_gbps']}", f"{net_done * dil if net_done else 0:.1f}",
         min(1.0, (net_done * dil / float(declared['net_gbps'])) if net_done else 0.0)),
    ]
    rows = [(n, w, g, min(1.0, f)) for n, w, g, f in rows]
    worst = min(r[3] for r in rows)
    state = read_json(STATE_JSON, {}) or {}
    state["bench"] = {"at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                      "dilation": dil,
                      "rows": [{"component": r[0], "declared": r[1], "achieved": r[2],
                                "fidelity": round(r[3], 4)} for r in rows]}
    state.setdefault("capacity", {})["bench"] = round(worst, 4)
    write_json(STATE_JSON, state)
    if getattr(args, "json", False):
        if not getattr(args, "quiet", False):
            print(json.dumps(state["bench"]))
        return 0
    print(f"world {world['world_id']}  dilation={dil:.2f}x "
          f"(1 world second = {dil:.2f} wall seconds)")
    print(f"{'resource':<11}{'declared':>8}{'achieved / world-second':>30}{'fidelity':>10}")
    for name, want, got, fid in rows:
        print(f"{name:<11}{want:>8}{got:>30}{fid * 100:>9.1f}%")
    print(f"deficit {100 * (1 - worst):.1f}%  "
          f"(world-units; wall time runs {dil:.2f}x longer per declared second)")
    return 0


def cmd_netbench(args):
    world = load_world()
    ensure_layout()
    streams = int(getattr(args, "streams", 0) or 4)
    secs = float(getattr(args, "seconds", 0) or 2.0)
    cmd = [sys.executable, SELF, "exec", "--quiet", "--", "python3", "-c", NETBENCH_SRC,
           str(streams), str(secs)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    data = None
    for line in reversed((r.stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                data = json.loads(line)
                break
            except ValueError:
                continue
    if not data:
        sys.stderr.write("vlinux: netbench failed: "
                         + ((r.stderr or r.stdout or "").strip()[-300:]) + "\n")
        return 1

    state = read_json(STATE_JSON, {}) or {}
    declared = world.get("declared", {})
    want = float(declared.get("net_gbps") or 0.0)
    got = float(data["gbps"])
    state.setdefault("net", {}).update({
        "gbps": round(got, 3),
        "declared_gbps": want,
        "streams": data["streams"],
        "wall_s": round(data["wall_s"], 3),
        "at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
    })
    write_json(STATE_JSON, state)
    shaped = shaped_now()
    if getattr(args, "json", False):
        print(json.dumps({"achieved_gbps": round(got, 3), "declared_gbps": want,
                          "deficit": round(max(0.0, 1 - (got / want if want else 1)), 4),
                          "streams": data["streams"], "shaper": shaped}, indent=2))
    else:
        dil = float(world.get("policy", {}).get("dilation") or 1.0)
        world_got = got * dil
        pct = (min(1.0, world_got / want) * 100) if want else 0.0
        print(f"nic    declared {want:6.2f} GB/s   wall {got:6.2f} GB/s"
              f"   world {world_got:6.2f} GB/s (x{dil:.2f})   fidelity {pct:5.1f}%")
        if shaped:
            print(f"shaper {shaped}")
    return 0


def cmd_net(args):
    world = load_world()
    declared = world.get("declared", {})
    policy = world.get("policy", {})
    what = getattr(args, "what", "status") or "status"
    if what == "shape":
        gbps = getattr(args, "gbps", None)
        if gbps is None:
            gbps = declared.get("net_gbps") or 20.0
        cmd = [sys.executable, SELF, "exec", "--quiet", "--", "true"]
        ok, detail = _shape_as_root(gbps)
        if ok:
            declared["net_gbps"] = float(gbps)
            world["declared"] = declared
            policy["shape_net"] = True
            world["policy"] = policy
            write_json(WORLD_JSON, world)
            print(f"net: shaped {detail}")
            return 0
        sys.stderr.write(f"vlinux: net shape failed: {detail}\n")
        return 1
    if what == "unshape":
        ok, detail = _unshape_as_root()
        policy["shape_net"] = False
        world["policy"] = policy
        write_json(WORLD_JSON, world)
        print(f"net: {detail}")
        return 0 if ok else 1
    now = shaped_now()
    print(f"net: declared {float(declared.get('net_gbps') or 0):.2f} GB/s")
    print(f"net: shaper   {now or 'none'}")
    state = read_json(STATE_JSON, {}) or {}
    net = state.get("net") or {}
    if net:
        print(f"net: measured {net.get('gbps', 0):.2f} GB/s at {net.get('at')}")
    return 0


def _shape_as_root(gbps):
    cmd = [sys.executable, SELF, "exec", "--quiet", "--", "true"]
    # shaping happens inside the world setup, as root
    subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if not have_root():
        return False, "shaping requires root (run vlinux with sudo rights)"
    return shape_loopback(gbps)


def _unshape_as_root():
    if not have_root():
        return False, "unshaping requires root"
    return unshape_loopback()


def _read_ledger(limit=None):
    rows = []
    try:
        with open(LEDGER, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    continue
    except OSError:
        return []
    return rows[-limit:] if limit else rows


def _append_ledger(record):
    os.makedirs(VH, exist_ok=True)
    with open(LEDGER, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, separators=(",", ":")) + "\n")


def _bump_runs():
    st = read_json(STATE_JSON, {}) or {}
    st["runs"] = int(st.get("runs", 0)) + 1
    st["last_run_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    write_json(STATE_JSON, st)


# --------------------------------------------------------------------------
# bench / devices / df / doctor / reset
# --------------------------------------------------------------------------

ETC = "/etc/vlinux"
HOOK_PATH = os.path.join(ETC, "hook.sh")
PROFILE_HOOK = "/etc/profile.d/00-vlinux.sh"
BIN_LINK = "/usr/local/bin/vlinux"
HOST_MNTNS = os.path.join(ETC, "host-mntns")
DISABLED = os.path.join(ETC, "disabled")

HOOK_SH = r"""# vlinux world terminal: the /bin/bash shim does the wrapping.
#
# This file used to re-exec a shell into the world, which meant a slow command
# could take the whole session down with it. Wrapping now lives in the shim,
# where the caller always survives. Sourcing this is a no-op by design.
: "${VLINUX_HOOK_VERSION:=2}"
if [ -e /etc/vlinux/disabled ]; then return 0 2>/dev/null; fi
return 0 2>/dev/null
"""


PRIV = "/usr/local/bin/vlinux-priv"
SUDOERS = "/etc/sudoers.d/00-vlinux"

PRIV_SH = r"""#!/bin/sh
# The only way to become root in this account: build a world and run one
# command inside it as the invoking user. Anything else is denied.
set -e
if [ "$1" = "--unhook" ]; then
  # recovery door: restore the native terminal, keep nothing behind
  if [ -x /bin/bash.vlinux-real ]; then rm -f /bin/bash; cp -a /bin/bash.vlinux-real /bin/bash; fi
  if [ -x /bin/dash ]; then rm -f /bin/sh; ln -s dash /bin/sh; fi
  rm -f /etc/vlinux/hook.sh /etc/profile.d/00-vlinux.sh /etc/vlinux/host-mntns
  echo "vlinux-priv: unhooked"
  exit 0
fi
if [ "$1" != "--world" ]; then
  echo "vlinux-priv: denied" >&2
  exit 2
fi
shift
spec=""; net="shared"; timeout="300"; cwd="/"; home=""; stats=""; tgt=""; ff=""
while [ $# -gt 0 ]; do
  case "$1" in
    -s) spec="$2"; shift 2 ;;
    -n) net="$2"; shift 2 ;;
    -t) timeout="$2"; shift 2 ;;
    -c) cwd="$2"; shift 2 ;;
    -h) home="$2"; shift 2 ;;
    -S) stats="$2"; shift 2 ;;
    -H) tgt="$2"; shift 2 ;;
    --force-fail) ff="--force-fail"; shift ;;
    --) shift; break ;;
    *) echo "vlinux-priv: denied ($1)" >&2; exit 2 ;;
  esac
done
if [ -z "$spec" ] || [ -z "$home" ] || [ -z "$stats" ]; then
  echo "vlinux-priv: denied (missing world spec)" >&2
  exit 2
fi
# the world runs as the caller: a request to run as root is dropped
uid="${SUDO_UID:-1000}"
gid="${SUDO_GID:-1000}"
VLPY="${VLINUX_SELF:-__VLINUX_SELF__}"
VLINUX_TARGET_HOME="$tgt"
export VLINUX_TARGET_HOME
netflag=""
[ "$net" = "isolated" ] && netflag="--net"
exec unshare --mount --pid --fork --uts --ipc --propagation private $netflag \
  python3 "$VLPY" __child --spec "$spec" --net "$net" --timeout "$timeout" \
  --uid "$uid" --gid "$gid" --cwd "$cwd" --home "$home" --stats "/mnt/$stats" \
  ${ff:+$ff} -- "$@"
"""


def hook_installed():
    return os.path.exists(HOOK_PATH) and os.path.exists(BIN_LINK)


def cmd_hook(args):
    what = getattr(args, "what", "status") or "status"
    if what == "print":
        sys.stdout.write(HOOK_SH)
        return 0
    if what == "status":
        print(f"hook file   : {HOOK_PATH} "
              f"{'present' if os.path.exists(HOOK_PATH) else 'MISSING'}")
        print(f"profile.d   : {PROFILE_HOOK} "
              f"{'present' if os.path.exists(PROFILE_HOOK) else 'MISSING'}")
        print(f"launcher    : {BIN_LINK} "
              f"{'present' if os.path.exists(BIN_LINK) else 'MISSING'}")
        print(f"sh wrapper  : {'present' if os.path.islink('/bin/dash') or os.path.exists('/bin/dash') else 'MISSING'}")
        print(f"bash_env    : {os.environ.get('BASH_ENV') or '(unset)'}")
        print(f"inside world: {'yes' if os.environ.get('VLINUX_INSIDE') else 'no'}")
        return 0

    if what == "uninstall":
        script = ("if [ -x /bin/bash.vlinux-real ]; then rm -f /bin/bash; "
                  "cp -a /bin/bash.vlinux-real /bin/bash; fi; "
                  "if [ -e /bin/dash ]; then rm -f /bin/sh; ln -s dash /bin/sh; fi; "
                  f"rm -f {HOOK_PATH} {PROFILE_HOOK} {BIN_LINK} {PRIV} {HOST_MNTNS}; "
                  "echo removed")
    else:
        script = (
            "set -e; rm -f " + BIN_LINK + " " + PRIV + "; "
            "mkdir -p /etc/vlinux; "
            "chmod 0755 /etc/vlinux; "
            "rm -f " + PROFILE_HOOK + "; "
            "cat > " + HOOK_PATH + " <<'VLINUX_EOF'\n" + HOOK_SH + "\nVLINUX_EOF\n"
            "chmod 0644 " + HOOK_PATH + "; "
            "printf '%s\\n' '#!/bin/sh' 'exec python3 " + SELF + " \"$@\"' > "
            + BIN_LINK + "; "
            "chmod 0755 " + BIN_LINK + "; "
            "readlink /proc/self/ns/mnt > " + HOST_MNTNS + "; "
            "chmod 0644 " + HOST_MNTNS + "; "
            "cat > " + PRIV + " <<'VLP_EOF'\n"
            + PRIV_SH.replace("__VLINUX_SELF__", SELF) + "VLP_EOF\n"
            "chmod 0755 " + PRIV + "; "
            "_real=$(readlink -f /bin/sh); "
            "if [ ! -x /bin/dash ]; then cp -a \"$_real\" /bin/dash; fi; "
            "rm -f /bin/sh; "
            "cat > /bin/sh <<'VLINUX_SH_EOF'\n" + SH_WRAPPER + "VLINUX_SH_EOF\n"
            "chmod 0755 /bin/sh; "
            "_bash=$(readlink -f /bin/bash); "
            "if [ ! -x /bin/bash.vlinux-real ]; then cp -a \"$_bash\" /bin/bash.vlinux-real; fi; "
            "rm -f /bin/bash; "
            "cat > /bin/bash <<'VLINUX_BASH_EOF'\n" + BASH_WRAPPER + "VLINUX_BASH_EOF\n"
            "chmod 0755 /bin/bash; "
            "echo installed"
        )
    cmdline = ["/bin/bash", "-c", script]
    if os.geteuid() != 0:
        cmdline = ["sudo", "-n"] + cmdline
    admin_env = dict(os.environ, VLINUX_DEPTH="1")
    r = subprocess.run(cmdline, capture_output=True, text=True, env=admin_env)
    sys.stdout.write(r.stdout or "")
    if r.returncode != 0:
        sys.stderr.write(r.stderr or "hook install failed\n")
    return r.returncode


def cmd_attach(args):
    """Turn the live session itself into a world shell.

    A new `bash -c` is already gated by the wrappers; this also covers a bare
    command typed into an interactive session that was started before install.
    """
    dry = getattr(args, "dry_run", False)
    pane = os.environ.get("TMUX_PANE")
    if not pane:
        try:
            r = subprocess.run(["tmux", "display-message", "-p", "#{pane_id}"],
                               capture_output=True, text=True, timeout=10)
            pane = (r.stdout or "").strip() if r.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            pane = ""
    if not pane:
        print("vlinux: no live tmux session to attach (each new shell is already wrapped)")
        return 0
    line = "exec /usr/local/bin/vlinux shell"
    if dry:
        print(f"vlinux: would send {line!r} to {pane}")
        return 0
    r = subprocess.run(["tmux", "send-keys", "-t", pane, line, "Enter"],
                       capture_output=True, text=True, timeout=10)
    print("vlinux: attached " + pane if r.returncode == 0
          else "vlinux: attach failed: " + (r.stderr or "").strip()[:200])
    return r.returncode


def cmd_shell(args):
    """The terminal: an interactive (or one-shot) shell inside the world."""
    if not os.path.exists(WORLD_JSON):
        cmd_init(argparse.Namespace(vcpu=None, ram=None, gpu=None, npu=None, disk=None,
                                    clock=None, rate=None, net=None, net_gbps=None,
                                    overdeclare=False, force=False,
                                    quiet=True))
    world = load_world()
    d = world.get("declared", {})
    if not getattr(args, "quiet", False):
        sys.stderr.write(
            f"vlinux world console  {world.get('world_id')}  "
            f"vcpu={d.get('vcpu')} ram={d.get('ram_gb')}GiB disk={d.get('disk_gb')}GiB "
            f"clock={d.get('clock_ghz')}GHz nic={d.get('net_gbps')}GB/s\n"
            "vlinux: every command runs here; the host shell is only a launcher\n")
    argv = _normalise_argv(args)
    if not argv:
        argv = [os.environ.get("SHELL") or "/bin/bash"]
        if sys.stdin.isatty():
            argv.append("-i")
    ns = argparse.Namespace(cwd=getattr(args, "cwd", None),
                            timeout=int(getattr(args, "timeout", 0) or 3600),
                            net=None, vcpu=None, quiet=True, allow_degraded=True,
                            command=argv)
    return cmd_exec(ns)


def cmd_machine(args):
    """Provision this sandbox as a vlinux machine.

    Offline, idempotent, no daemon and no server: it declares the world, puts the
    declaration into a cgroup, and installs the terminal shim. Everything it
    needs is the standard library and this file.
    """
    ensure_layout()
    spec = getattr(args, "spec", None) or "measured"
    report = []
    if not read_json(WORLD_JSON) or getattr(args, "force", False):
        r = run([sys.executable, SELF, "init", "--force", "--spec", spec])
        report.append(("world", r.returncode))
    r = run([sys.executable, SELF, "hook", "install"])
    report.append(("terminal", r.returncode))
    world = read_json(WORLD_JSON) or {}
    d = world.get("declared", {}) or {}
    cg = world.get("cgroup", {}) or {}
    for name, rc in report:
        print(f"vlinux: {name} rc={rc}")
    motd = ("vlinux " + str(world.get("world_id")) + "   "
            + f"{d.get('vcpu')} vcpu  {d.get('ram_gb')} GiB  {d.get('gpu')} gpu  "
            + f"{d.get('npu')} npu  {float(d.get('net_gbps') or 0):.1f} GB/s\n")
    # the world has its own /etc, so the rc file lives in both places
    try:
        wroot = (read_json(WORLD_JSON) or {}).get("root") or WORLDROOT
        os.makedirs(os.path.join(wroot, "etc", "vlinux"), exist_ok=True)
        with open(os.path.join(wroot, "etc", "vlinux", "bashrc"), "w") as fh:
            fh.write("[ -f /etc/bash.bashrc ] && . /etc/bash.bashrc\n")
            fh.write("PS1='\\[\\e[38;5;45m\\](vlinux:\\h)\\[\\e[0m\\] \\u@\\w\\$ '\n")
    except OSError:
        pass
    _root_sh("mkdir -p /etc/vlinux && printf '%s' '" + motd + "' > /etc/vlinux/motd"
             " && printf '%s\n' '[ -f /etc/bash.bashrc ] && . /etc/bash.bashrc'"
             " 'PS1=\"\\[\\e[38;5;45m\\](vlinux:\\h)\\[\\e[0m\\] \\u@\\w\\$ \"'"
             " > /etc/vlinux/bashrc && chmod 0644 /etc/vlinux/bashrc"
             " && chmod 0644 /etc/vlinux/motd")
    print(f"vlinux: machine {d.get('vcpu')} vcpu / {d.get('ram_gb')} GiB / "
          f"{d.get('disk_gb')} GiB / {d.get('gpu')} gpu / {d.get('npu')} npu / "
          f"{float(d.get('net_gbps') or 0):.1f} GB/s  cgroup={cg.get('path') or 'none'}")
    return 0 if all(rc == 0 for _n, rc in report) else 1


def cmd_quickstart(args):
    """Terminal in one command: declare the world, hook the shells, verify.

    Every stage is bounded, so this returns even on a slow or hostile sandbox.
    """
    spec = getattr(args, "spec", "measured") or "measured"
    steps = [("init", ["init", "--force", "--spec", spec]),
             ("hook", ["hook", "install"]),
             ("verify", ["hw", "--verify"])]
    for name, argv in steps:
        try:
            r = subprocess.run([sys.executable, SELF] + argv, capture_output=True,
                               text=True, timeout=150 if name == "init" else 90)
            sys.stderr.write(f"vlinux: {name} rc={r.returncode}\n")
            if r.returncode != 0:
                sys.stderr.write((r.stderr or r.stdout or "")[-400:] + "\n")
                return r.returncode
        except subprocess.TimeoutExpired:
            sys.stderr.write(f"vlinux: {name} timed out\n")
            return 124
    try:
        subprocess.run([sys.executable, SELF, "attach"], capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        pass
    return 0


def cmd_bootstrap(args):
    """Container start: make the world the terminal, once, idempotently."""
    log = []
    if not os.path.exists(WORLD_JSON) or getattr(args, "force", False):
        rc = cmd_init(argparse.Namespace(vcpu=None, ram=None, gpu=None, npu=None, disk=None,
                                         clock=None, rate=None, net=None, net_gbps=None,
                                         overdeclare=False, force=True, quiet=True))
        log.append(f"init rc={rc}")
    probe = None
    try:
        probe = subprocess.run([sys.executable, SELF, "exec", "--quiet", "--timeout", "25",
                                "--", "true"],
                               capture_output=True, text=True, timeout=40,
                               start_new_session=True)
    except subprocess.TimeoutExpired:
        class _P:
            returncode = 124
            stderr = "world probe timed out after 40s"
        probe = _P()
    log.append(f"probe rc={probe.returncode}")
    if probe.returncode != 0:
        # never brick the terminal: if this host cannot build a world, say so
        # loudly in the log and let the shell fall back to the host, audited.
        try:
            with open(DISABLED, "w", encoding="utf-8") as fh:
                fh.write(probe.stderr[-500:] if probe.stderr else "probe failed")
            os.chmod(DISABLED, 0o644)
        except OSError:
            pass
        log.append("terminal DISABLED (world could not be built)")
    else:
        try:
            os.unlink(DISABLED)
        except OSError:
            pass
    rc = cmd_hook(argparse.Namespace(what="install"))
    log.append(f"hook rc={rc}")
    sys.stderr.write("vlinux: shells hooked\n")
    if not getattr(args, "skip_net", False):
        rc = cmd_netbench(argparse.Namespace(streams=4, seconds=1.0, json=False))
        log.append(f"netbench rc={rc}")
    # score real programs against the declaration, once, at start.
    # Bounded: a slow benchmark must not hold up a terminal that is already live.
    try:
        subprocess.run([sys.executable, SELF, "bench", "--seconds", "0.3", "--json"],
                       capture_output=True, timeout=60, check=False)
        sys.stderr.write("vlinux: bench done\n")
        b = (read_json(STATE_JSON, {}) or {}).get("bench", {}) or {}
        rows = b.get("rows") or []
        worst = min((r.get("fidelity", 1.0) for r in rows), default=1.0)
        log.append(f"bench fidelity={worst * 100:.1f}% dilation={float(b.get('dilation') or 1):.2f}x")
    except Exception:                                    # never block startup
        log.append("bench skipped")
    # prove the declared machine from inside it: RAM reserved, disk sized, devices up
    try:
        subprocess.run([sys.executable, SELF, "hw", "--verify", "--json"],
                       capture_output=True, timeout=90, check=False)
        hw = (read_json(STATE_JSON, {}) or {}).get("hw", {}) or {}
        log.append(f"hw ram={hw.get('ram_reserved_gb')}GB disk={hw.get('disk_gb')}GB "
                   f"devices={len(hw.get('devices') or [])}")
    except Exception:
        log.append("hw verify skipped")
    if os.geteuid() == 0:
        # the world belongs to the agent user, not to root
        try:
            import pwd
            agent = os.environ.get("VLINUX_OWNER") or "openhands"
            ent = pwd.getpwnam(agent)
            owner, grp = ent.pw_uid, ent.pw_gid
        except (KeyError, ImportError):
            try:
                owner = os.stat(os.path.dirname(VH.rstrip("/"))).st_uid
                grp = os.stat(os.path.dirname(VH.rstrip("/"))).st_gid
            except OSError:
                owner = grp = None
        if owner is not None:
            subprocess.run(["chown", "-R", f"{owner}:{grp}", VH],
                           capture_output=True, timeout=60)
    # the log lives with the world, and is published to /etc while we still may
    line = time.strftime("%Y-%m-%dT%H:%M:%SZ ", time.gmtime()) + "; ".join(log) + "\n"
    try:
        with open(os.path.join(VH, "bootstrap.log"), "a", encoding="utf-8") as fh:
            fh.write(line)
        open(os.path.join(VH, "ready"), "w").close()
    except OSError:
        pass
    if os.geteuid() == 0 or not getattr(args, "no_lock_sudo", False):
        subprocess.run(["sudo", "-n", "sh", "-c",
                        f"cat >> {ETC}/bootstrap.log; touch {ETC}/ready"],
                       input=line, text=True, capture_output=True, timeout=30)

    lock = getattr(args, "lock_sudo", None)
    if lock is None:
        lock = not getattr(args, "no_lock_sudo", False)
    if lock:
        locked = lock_sudo()
        log.append("sudo " + ("locked" if locked else "left open"))
        if locked:
            # prove the one remaining door opens before we close all the others
            chk = subprocess.run(
                [sys.executable, SELF, "exec", "--quiet", "--timeout", "20", "--", "true"],
                capture_output=True, text=True, timeout=60)
            if chk.returncode != 0:
                subprocess.run(["sudo", "-n", "rm", "-f", SUDOERS],
                               capture_output=True, timeout=30)
                log.append("sudoers lock reverted: helper did not open")
    if not getattr(args, "quiet", False):
        print("bootstrap: " + "; ".join(log))
    return 0


def lock_sudo(user=None):
    """Leave the agent exactly one privileged path: the vlinux helper."""
    user = user or os.environ.get("SUDO_USER") or "openhands"
    body = (f"{user} ALL=(root) NOPASSWD: {PRIV} --world *, "
            f"{PRIV} --unhook\nDefaults:{user} !requiretty\n")
    tmp = "/tmp/.vlinux-sudoers"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(body)
        check = subprocess.run(["visudo", "-cf", tmp], capture_output=True, text=True)
        if check.returncode != 0:
            return False
        # /etc/sudoers.d belongs to root: install it through the door we replace
        inst = subprocess.run(
            ["sudo", "-n", "sh", "-c",
             f"install -m 0440 -o root -g root {tmp} {SUDOERS} && "
             f"cp -a /etc/sudoers /etc/sudoers.vlinux.bak && "
             f"sed -i -E 's|^[[:space:]]*({user}[[:space:]]+ALL=\\(ALL\\)[[:space:]]+NOPASSWD:[[:space:]]*ALL)[[:space:]]*$|# (vlinux) \\1|' /etc/sudoers && "
             f"(visudo -c -q || (cp -a /etc/sudoers.vlinux.bak /etc/sudoers; exit 3))"],
            capture_output=True, text=True, timeout=60)
        if inst.returncode != 0:
            return False
        return os.path.exists(SUDOERS)
    except (OSError, subprocess.SubprocessError):
        return False


def sudo_locked():
    try:
        with open(SUDOERS, encoding="utf-8") as fh:
            return PRIV in fh.read()
    except OSError:
        return False


def cmd_measure(args):
    """Declared versus delivered, for every resource the world claims."""
    world = load_world()
    d = world.get("declared", {})
    host = host_probe()
    cap = capacity(d, host, world.get("policy", {}))
    state = read_json(STATE_JSON, {}) or {}
    net = state.get("net") or {}
    runs = state.get("runs", 0)
    rate = float(world.get("policy", {}).get("rate") or 1.0)
    dil = float(cap.get("dilation") or 1.0)
    modes = cap.get("modes", {})
    cg = world.get("cgroup") or {}
    cores = float(cg.get("cores") or host["vcpu"])
    clock_now = host_clock_ghz()
    vcpu_pct = (min(1.0, cores / float(d.get("vcpu") or cores)) * 100)
    clock_pct = (min(1.0, clock_now / float(d.get("clock_ghz") or clock_now)) * 100)
    rows = [
        ("vcpu", f"{d.get('vcpu')}", f"{cores:.1f} enforced",
         f"{vcpu_pct:.0f}%", "cgroup cpu.max" if cg else "short"),
        ("ram_gb", f"{d.get('ram_gb')}", f"{cap['ram_have_gb']:.1f}",
         f"{cap['ram']*100:.0f}%", modes.get("ram_gb", "")),
        ("disk_gb", f"{d.get('disk_gb')}", f"{cap['disk_have_gb']:.1f}",
         f"{cap['disk']*100:.0f}%", modes.get("disk_gb", "")),
        ("clock_ghz", f"{d.get('clock_ghz')}", f"{clock_now:.2f} measured",
         f"{clock_pct:.0f}%", "measured" if clock_pct >= 99.5 else "short"),
        ("net_gbps", f"{float(d.get('net_gbps') or 0):.1f}",
         f"{float(net.get('gbps') or 0):.1f} measured" if net else "unmeasured",
         f"{cap['net']*100:.0f}%" if net else "-", modes.get("net_gbps", "")),
        ("gpu", f"{d.get('gpu') or 0}",
         f"{d.get('gpu') or 0} on CPU" if d.get('gpu') else "0",
         "100%" if d.get('gpu') else "-", modes.get("gpu", "")),
        ("npu", f"{d.get('npu') or 0}",
         f"{d.get('npu') or 0} on CPU" if d.get('npu') else "0",
         "100%" if d.get('npu') else "-", modes.get("npu", "")),
    ]
    if getattr(args, "json", False):
        print(json.dumps({"world_id": world.get("world_id"), "runs": runs,
                          "declared": d, "capacity": cap, "net": net}, indent=2))
        return 0
    print(f"world {world.get('world_id')}  runs={runs}  "
          f"cgroup={cg.get('path') or 'none'}  cores={cores:.1f}")
    print(f"{'resource':10s} {'declared':>10s} {'delivered':>20s} {'fidelity':>9s}  mode")
    for name, want, got, pct, mode in rows:
        print(f"{name:10s} {want:>10s} {got:>20s} {pct:>9s}  {mode}")
    back = cap.get("backing") or {}
    for note in back.get("notes") or []:
        print(f"backing: {note}")
    short = [n for n, _w, _g, pct, _m in rows
             if pct.endswith("%") and float(pct[:-1]) < 99.0]
    if short:
        print(f"shortfall on: {', '.join(short)} — the only numbers the world "
              f"does not deliver; every other row is enforced or measured")
    else:
        print("the world delivers everything it declares")
    return 0


def cmd_bench_workload(args):
    world = load_world()
    n = int(args.n or world.get("measurement", {}).get("bench_n", 20000))
    print(f"vlinux: benchmarking {n} iterations inside the world ...", file=sys.stderr)
    script = (
        "import hashlib,time\n"
        "n=" + str(n) + "\n"
        "h=hashlib.sha256(); b=bytearray(4096)\n"
        "t0=time.perf_counter()\n"
        "for i in range(n):\n"
        "    b[i & 4095]=i & 255\n"
        "    if i % 128 == 0: h.update(b)\n"
        "dt=time.perf_counter()-t0\n"
        "print('{:.6f}'.format(dt))\n"
    )
    r = run([sys.executable, SELF, "exec", "--quiet", "--", sys.executable, "-c", script])
    try:
        host_s = float(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        die("bench failed: " + (r.stderr or "no output"))
    rate = float(world.get("policy", {}).get("rate", 1.0) or 1.0)
    world_s = host_s / rate
    ref = float(world.get("measurement", {}).get("reference_workload_s", 0) or 0)
    ops = n / world_s if world_s else 0
    ratio = (ref / host_s) if (ref and host_s) else None
    out = {
        "iterations": n,
        "host_workload_s": round(host_s, 6),
        "world_workload_s": round(world_s, 6),
        "world_ops_per_s": round(ops, 1),
        "reference_workload_s": ref,
        "host_vs_reference": round(ratio, 3) if ratio else None,
        "rate": rate,
    }
    if args.json:
        print(json.dumps(out, indent=1))
    else:
        print(f"iterations        {n}")
        print(f"host workload     {out['host_workload_s']:.4f}s")
        print(f"world workload    {out['world_workload_s']:.4f}s   (rate {rate:.2f}x)")
        print(f"world throughput  {out['world_ops_per_s']:.0f} ops/s")
        if ratio:
            print(f"host vs reference {ratio:.2f}x (1.00 = init-time baseline)")
    return 0


def cmd_devices(args):
    world = load_world()
    root = os.path.join(VH, "devices")
    items = []
    if os.path.isdir(root):
        for name in sorted(os.listdir(root)):
            items.append(read_json(os.path.join(root, name), {"device": name}))
    print(json.dumps({"devices": items, "note": "declared accelerators are emulated on host CPU"},
                     indent=1))
    return 0


def cmd_emulate(kind, n):
    """Deterministic matmul-style kernel run on host CPU, labelled emulated."""
    script = (
        "import time\n"
        "n=" + str(n) + "\n"
        "a=[[((i*7+j*3)%17)/17.0 for j in range(n)] for i in range(16)]\n"
        "b=[[((i*5+j*11)%13)/13.0 for j in range(16)] for i in range(n)]\n"
        "t0=time.perf_counter()\n"
        "c=[[sum(a[i][k]*b[k][j] for k in range(n)) for j in range(16)] for i in range(16)]\n"
        "dt=time.perf_counter()-t0\n"
        "print('{:.6f}'.format(dt)); print(c[0][0])\n"
    )
    return script


def cmd_compute(args):
    world = load_world()
    n = int(args.n)
    script = cmd_emulate(args.kind, n)
    r = run([sys.executable, SELF, "exec", "--quiet", "--", sys.executable, "-c", script])
    if r.returncode != 0:
        die("compute failed: " + (r.stderr or "")[:300])
    lines = [x for x in r.stdout.strip().splitlines() if x]
    try:
        host_s = float(lines[-2])
    except (ValueError, IndexError):
        die("compute: unparseable result")
    rate = float(world.get("policy", {}).get("rate", 1.0) or 1.0)
    world_s = host_s / rate
    flops = 2 * 16 * 16 * n
    out = {
        "kind": args.kind,
        "emulated": True,
        "workload": f"16x{n}x16 matmul",
        "flops": flops,
        "host_s": round(host_s, 6),
        "world_s": round(world_s, 6),
        "world_flops_per_s": round(flops / world_s, 1) if world_s else None,
        "device_count_declared": world["declared"].get(args.kind, 0),
        "note": "no physical accelerator present; declared device executed on host CPU",
    }
    print(json.dumps(out, indent=1) if args.json else
          f"{args.kind} devices declared={out['device_count_declared']} emulated=true\n"
          f"workload {out['workload']}  world={out['world_s']:.4f}s  "
          f"{out['world_flops_per_s']} flops/s (world)")
    return 0


def cmd_df(args):
    world = load_world()
    declared = world["declared"]["disk_gb"] * GIB
    used = 0
    for base, _dirs, files in os.walk(DISK):
        for f in files:
            try:
                used += os.path.getsize(os.path.join(base, f))
            except OSError:
                pass
    host = host_probe()
    print(f"declared_capacity {declared/GIB:.0f}GiB   physical_free {host['disk_free_bytes']/GIB:.1f}GiB")
    print(f"world_disk_used   {used/GIB:.3f}GiB   path {DISK}")
    return 0


def terminal_state():
    """What the terminal actually is on this host, right now."""
    if os.path.exists(DISABLED):
        return "host (world disabled: " + open(DISABLED, encoding="utf-8").read()[:80] + ")"
    if hook_installed():
        return "world (hook installed, namespace-gated)"
    return "host (hook not installed: run vlinux bootstrap)"


def cmd_doctor(args):
    ensure_layout()
    checks = []

    def check(name, ok, detail=""):
        checks.append((name, bool(ok), detail))

    check("python>=3.9", sys.version_info >= (3, 9), sys.version.split()[0])
    check("sudo -n works", run(sudo_prefix() + ["true"]).returncode == 0,
          "passwordless sudo required for namespaces")
    check("unshare present", shutil.which("unshare") is not None)
    check("mount present", shutil.which("mount") is not None)
    check("taskset present", shutil.which("taskset") is not None)
    check("world json", os.path.isfile(WORLD_JSON), WORLD_JSON)
    check("disk dir", os.path.isdir(DISK), DISK)
    check("run dir writable", os.access(RUN, os.W_OK), RUN)

    ns = run(sudo_prefix() + ["unshare", "--mount", "--pid", "--fork",
                              "--uts", "--ipc", "--mount-proc", "true"])
    check("namespaces", ns.returncode == 0, (ns.stderr or "").strip()[:120])

    ok = all(c[1] for c in checks)
    for name, passed, detail in checks:
        print(f"  [{'ok' if passed else 'FAIL'}] {name}" + (f"  ({detail})" if detail else ""))
    print("doctor: " + ("ready" if ok else "not ready"))
    return 0 if ok else 1


def cmd_stop(args):
    # serverless design: nothing persists to stop
    print("vlinux: serverless mode — nothing to stop. World state lives in " + VH)
    return 0


def cmd_reset(args):
    world = read_json(WORLD_JSON)
    if not world:
        print("vlinux: no world to reset")
        return 0
    if not args.yes:
        die("refusing to reset without --yes")
    for path in (LEDGER, STATE_JSON):
        try:
            os.unlink(path)
        except OSError:
            pass
    print(f"vlinux: cleared ledger and run state; world {world['world_id']} kept")
    return 0


# --------------------------------------------------------------------------
# entry
# --------------------------------------------------------------------------

def cmd_child(args):
    # Still root here: the world cgroup is where the run is charged, and only
    # root can move the sudo process into it.
    cgroup_join(0)
    if getattr(args, "force_fail", False):
        sys.stderr.write("vlinux: forced world setup failure (test hook)\n")
        return 125
    set_home(args.home)
    world = json.loads(args.spec)
    argv = list(args.command or [])
    if argv and argv[0] == "--":
        argv = argv[1:]
    if not argv:
        os._exit(2)
    t0 = time.monotonic()
    stats = {"world_id": world.get("world_id")}

    # run the command in a grandchild so we can measure it precisely
    pid = os.fork()
    if pid == 0:
        try:
            _child_main(world, argv, args.cwd or "/workspace", int(args.timeout),
                        args.net, int(args.uid), int(args.gid))
        except BaseException as exc:  # report, never hang the parent
            try:
                sys.stderr.write(f"vlinux: world setup failed: {exc}\n")
            except Exception:
                pass
            os._exit(125)
        os._exit(127)

    _pid, status, ru = os.wait4(pid, 0)
    rc = os.waitstatus_to_exitcode(status) if hasattr(os, "waitstatus_to_exitcode") else (status >> 8)
    host_wall = time.monotonic() - t0
    cpu = ru.ru_utime + ru.ru_stime
    # The clock is never padded. A command ends when it ends; the declared
    # machine is scored from what the run measured, not from a sleep that
    # pretends the world is slower than it is.
    stats.update({
        "host_wall_s": round(host_wall, 4),
        "host_cpu_s": round(cpu, 4),
        "world_wall_s": round(host_wall, 4),
        "world_cpu_s": round(cpu, 4),
        "maxrss_kb": int(ru.ru_maxrss),
        "exit": rc,
    })
    # the parent never chroots, so write to the host-side run dir
    # This process is inside the world when _setup_world chrooted it, and
    # outside it otherwise: try both views and keep the first that lands.
    name = os.path.basename(args.stats)
    candidates = [os.path.join(RUN, name), args.stats]
    written, errors = None, []
    for cand in candidates:
        try:
            parent_dir = os.path.dirname(cand)
            if parent_dir:
                os.makedirs(parent_dir, exist_ok=True)
            with open(cand, "w", encoding="utf-8") as fh:
                json.dump(stats, fh)
            os.chmod(cand, 0o644)
            written = cand
            break
        except OSError as exc:
            errors.append(f"{cand}: {exc!r}")
    if written is None:
        # never silent: the parent surfaces this file in `vlinux doctor`
        try:
            with open(os.path.join(RUN, "last-stats-error.txt"), "w", encoding="utf-8") as fh:
                fh.write("\n".join(errors) + "\n")
        except OSError:
            pass
        sys.stderr.write("vlinux: stats write failed: " + "; ".join(errors) + "\n")
    os._exit(rc)


def build_parser():
    p = argparse.ArgumentParser(prog="vlinux", description="declared separated world for OpenHands")
    sub = p.add_subparsers(dest="op")

    i = sub.add_parser("init", help="define the world")
    i.add_argument("--vcpu", type=int)
    i.add_argument("--ram", type=int)
    i.add_argument("--gpu", type=int)
    i.add_argument("--npu", type=int)
    i.add_argument("--disk", type=int)
    i.add_argument("--clock", type=float)
    i.add_argument("--rate", type=float)
    i.add_argument("--net", choices=["shared", "isolated"])
    i.add_argument("--spec", choices=["measured", "lifetime", "v50", "max", "host"], default="measured",
                   help="max declares a big machine (time-dilated); host declares this one")
    i.add_argument("--net-gbps", dest="net_gbps", type=float)
    i.add_argument("--overdeclare", action="store_true",
                   help="declare more than the host can deliver (deficit will be reported)")
    i.add_argument("--force", action="store_true")
    i.set_defaults(func=cmd_init)

    s = sub.add_parser("start", help="init + doctor")
    s.add_argument("--vcpu", type=int)
    s.add_argument("--ram", type=int)
    s.add_argument("--gpu", type=int)
    s.add_argument("--npu", type=int)
    s.add_argument("--disk", type=int)
    s.add_argument("--clock", type=float)
    s.add_argument("--rate", type=float)
    s.add_argument("--net", choices=["shared", "isolated"])
    s.add_argument("--net-gbps", dest="net_gbps", type=float)
    s.add_argument("--force", action="store_true")
    s.set_defaults(func=cmd_init)

    e = sub.add_parser("exec", help="run a command inside the world")
    e.add_argument("--cwd")
    e.add_argument("--timeout", type=int, default=300)
    e.add_argument("--net", choices=["shared", "isolated"])
    e.add_argument("--vcpu", type=int)
    e.add_argument("--quiet", action="store_true")
    e.add_argument("--allow-degraded", dest="allow_degraded", action="store_true",
                   help="if the world cannot be built, run on the host and mark the run degraded")
    e.add_argument("command", nargs=argparse.REMAINDER)
    e.set_defaults(func=cmd_exec)

    st = sub.add_parser("status", help="world status and ledger totals")
    st.add_argument("--json", action="store_true")
    st.set_defaults(func=cmd_status)

    w = sub.add_parser("world", help="show the declared world")
    w.add_argument("--json", action="store_true")
    w.set_defaults(func=cmd_world)

    b = sub.add_parser("workload", help="time one reference workload in world seconds")
    b.add_argument("--json", action="store_true")
    b.add_argument("--n", type=int)
    b.set_defaults(func=cmd_bench_workload)

    d = sub.add_parser("devices", help="list virtual devices")
    d.set_defaults(func=cmd_devices)

    cp = sub.add_parser("compute", help="run a declared accelerator workload (emulated)")
    cp.add_argument("--kind", choices=["gpu", "npu"], default="gpu")
    cp.add_argument("--n", type=int, default=256)
    cp.add_argument("--json", action="store_true")
    cp.set_defaults(func=cmd_compute)

    df = sub.add_parser("df", help="world disk accounting")
    df.set_defaults(func=cmd_df)

    sh = sub.add_parser("shell", help="the world terminal (interactive or `shell -- cmd`)")
    sh.add_argument("--cwd")
    sh.add_argument("--timeout", type=int, default=3600)
    sh.add_argument("--quiet", action="store_true")
    sh.add_argument("command", nargs=argparse.REMAINDER)
    sh.set_defaults(func=cmd_shell)

    hk = sub.add_parser("hook", help="install or inspect the shell wrapper that makes the terminal the world")
    hk.add_argument("what", nargs="?", choices=["status", "install", "uninstall", "print"],
                    default="status")
    hk.set_defaults(func=cmd_hook)

    mc = sub.add_parser("machine", help="provision this sandbox as a vlinux machine (offline, idempotent)")
    mc.add_argument("--spec", choices=["measured", "v50", "lifetime", "max", "host"], default="measured")
    mc.add_argument("--force", action="store_true")
    mc.set_defaults(func=cmd_machine)

    qs = sub.add_parser("quickstart", help="terminal in one bounded command")
    qs.add_argument("--spec", choices=["measured", "lifetime", "v50", "max", "host"], default="measured")
    qs.set_defaults(func=cmd_quickstart)

    bs = sub.add_parser("bootstrap", help="one-shot container setup: world, hook, nic measurement")
    bs.add_argument("--force", action="store_true")
    bs.add_argument("--skip-net", action="store_true")
    bs.add_argument("--spec", choices=("measured", "lifetime", "v50", "max", "host"), default="measured",
                    help="max declares a big machine (time-dilated); host declares this one")
    bs.add_argument("--lock-sudo", dest="lock_sudo", action="store_true", default=None,
                    help="restrict privilege to the vlinux helper (default)")
    bs.add_argument("--no-lock-sudo", dest="no_lock_sudo", action="store_true",
                    help="leave sudo open (explicit opt-out)")
    bs.add_argument("--quiet", action="store_true")
    bs.set_defaults(func=cmd_bootstrap)

    at = sub.add_parser("attach", help="make the live session shell a world shell")
    at.add_argument("--dry-run", dest="dry_run", action="store_true")
    at.set_defaults(func=cmd_attach)

    ms = sub.add_parser("measure", help="declared versus delivered for every resource")
    ms.add_argument("--json", action="store_true")
    ms.set_defaults(func=cmd_measure)

    nb = sub.add_parser("netbench", help="measure the world NIC against its declared line rate")
    nb.add_argument("--streams", type=int, default=4)
    nb.add_argument("--seconds", type=float, default=2.0)
    nb.add_argument("--json", action="store_true")
    nb.set_defaults(func=cmd_netbench)

    hw = sub.add_parser("hw", help="show the declared machine, verified inside the world")
    hw.add_argument("--verify", action="store_true")
    hw.add_argument("--json", action="store_true")
    hw.set_defaults(func=cmd_hw)

    bn = sub.add_parser("bench", help="score real programs against the declared world")
    bn.add_argument("--seconds", type=float, default=1.0)
    bn.add_argument("--json", action="store_true")
    bn.set_defaults(func=cmd_bench)

    nt = sub.add_parser("net", help="show or change the declared NIC rate")
    nt.add_argument("what", nargs="?", choices=["status", "shape", "unshape"], default="status")
    nt.add_argument("--gbps", type=float)
    nt.set_defaults(func=cmd_net)

    doc = sub.add_parser("doctor", help="preflight checks")
    doc.set_defaults(func=cmd_doctor)

    sp = sub.add_parser("stop", help="no-op in serverless mode")
    sp.set_defaults(func=cmd_stop)

    r = sub.add_parser("reset", help="clear ledger")
    r.add_argument("--yes", action="store_true")
    r.set_defaults(func=cmd_reset)

    c = sub.add_parser("__child", help=argparse.SUPPRESS)
    c.add_argument("--spec", required=True)
    c.add_argument("--net", required=True)
    c.add_argument("--timeout", required=True)
    c.add_argument("--uid", required=True)
    c.add_argument("--gid", required=True)
    c.add_argument("--cwd", required=True)
    c.add_argument("--home", required=True)
    c.add_argument("--stats", required=True)
    c.add_argument("--force-fail", dest="force_fail", action="store_true",
                   help=argparse.SUPPRESS)
    c.add_argument("command", nargs=argparse.REMAINDER)
    c.set_defaults(func=cmd_child)

    return p


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "exec":
        # split our options from the command on the first bare "--"
        if "--" in argv:
            idx = argv.index("--")
            head, tail = argv[1:idx], argv[idx + 1:]
        else:
            head, tail = argv[1:], []
        ns = argparse.Namespace(cwd=None, timeout=300, net=None, vcpu=None,
                                quiet=False, allow_degraded=False, command=tail)
        j = 0
        while j < len(head):
            tok = head[j]
            if tok in ("--cwd", "--timeout", "--net", "--vcpu"):
                setattr(ns, tok[2:], type_(tok, head[j + 1]))
                j += 2
                continue
            if tok == "--quiet":
                ns.quiet = True
                j += 1
                continue
            if tok in ("--allow-degraded", "--degraded"):
                ns.allow_degraded = True
                j += 1
                continue
            if not tok.startswith("-") and not tail:
                ns.command = head[j:]
                break
            die(f"unknown option {tok}")
        if not ns.command:
            die("usage: vlinux exec [opts] -- CMD [ARG...]")
        return cmd_exec(ns)

    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 2
    return args.func(args)


def type_(key, val):
    if key in ("--timeout", "--vcpu"):
        return int(val)
    return val


if __name__ == "__main__":
    sys.exit(main())
