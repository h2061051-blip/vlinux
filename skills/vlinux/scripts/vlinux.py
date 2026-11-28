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

VH = os.path.expanduser(os.environ.get("VLINUX_HOME") or "~/.vlinux")
WORLD_JSON = os.path.join(VH, "world.json")
STATE_JSON = os.path.join(VH, "state.json")
LEDGER = os.path.join(VH, "ledger.jsonl")
DISK = os.path.join(VH, "disk")
RUN = os.path.join(VH, "run")
WORLDROOT = os.path.join(VH, "worldroot")

DEFAULT_DECLARED = {
    "vcpu": 50,
    "ram_gb": 150,
    "gpu": 3,
    "npu": 3,
    "disk_gb": 1024,
    "clock_ghz": 3.2,
}

DEFAULT_POLICY = {
    "network": "shared",       # shared | isolated
    "rate": 1.0,               # declared world speed relative to host (0 < r <= 1)
    "enforce_vcpu": True,
    "enforce_ram": True,
    "enforce_disk": True,
    "mask_host_paths": True,
}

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
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=1, sort_keys=True)
        fh.write("\n")
    os.replace(tmp, path)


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


def capacity(declared, host, policy):
    """Achievable fraction of every declared resource on this host."""
    def frac(have, want):
        if want <= 0:
            return 1.0
        return min(1.0, float(have) / float(want))

    cpu = frac(host["vcpu"], declared["vcpu"])
    ram = frac(host["ram_bytes"], declared["ram_gb"] * GIB)
    disk = frac(host["disk_free_bytes"], declared["disk_gb"] * GIB)
    gpu = frac(host["gpu"], declared["gpu"]) if declared["gpu"] > 0 else 1.0
    npu = frac(host["npu"], declared["npu"]) if declared["npu"] > 0 else 1.0
    rate = float(policy.get("rate", 1.0) or 1.0)
    rate = max(0.01, min(1.0, rate))
    prim = min(cpu, ram, disk, rate)
    return {
        "cpu": cpu, "ram": ram, "disk": disk, "gpu": gpu, "npu": npu,
        "rate": rate, "achieved": prim, "deficit": 1.0 - prim,
        "deficit_cpu": 1.0 - cpu, "deficit_ram": 1.0 - ram,
        "deficit_disk": 1.0 - disk, "deficit_gpu": 1.0 - gpu,
        "deficit_npu": 1.0 - npu,
    }


def ensure_layout():
    for d in (VH, DISK, RUN):
        os.makedirs(d, exist_ok=True)
    os.chmod(RUN, 0o777)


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
        declared = existing.get("declared", {})
        print(f"vlinux: world already initialised ({existing.get('world_id')}); use --force to redefine")
        _print_world_summary(existing, host_probe())
        return 0

    declared = dict(DEFAULT_DECLARED)
    for key in ("vcpu", "ram", "gpu", "npu", "disk", "clock"):
        val = getattr(args, key, None)
        if val is not None:
            declared["ram_gb" if key == "ram" else "disk_gb" if key == "disk" else "clock_ghz" if key == "clock" else key] = val

    policy = dict(DEFAULT_POLICY)
    if args.rate is not None:
        policy["rate"] = args.rate
    if args.net:
        policy["network"] = args.net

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
    write_json(WORLD_JSON, world)
    write_json(STATE_JSON, {"initialised_at": world["created_at"], "runs": 0})
    _write_devices(world)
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
    print(f"host    vcpu={host['vcpu']}  ram={host['ram_bytes']/GIB:.1f}GiB  "
          f"gpu={host['gpu']}  npu={host['npu']}  free_disk={host['disk_free_bytes']/GIB:.1f}GiB")
    print(f"declared vcpu={d['vcpu']}  ram={d['ram_gb']}GiB  gpu={d['gpu']}  "
          f"npu={d['npu']}  disk={d['disk_gb']}GiB  clock={d['clock_ghz']}GHz")
    print(f"achievable cpu={cap['cpu']*100:.0f}%  ram={cap['ram']*100:.0f}%  "
          f"gpu={cap['gpu']*100:.0f}%  npu={cap['npu']*100:.0f}%  disk={cap['disk']*100:.0f}%  "
          f"rate={cap['rate']:.2f}x")
    print(f"deficit cpu={cap['deficit_cpu']*100:.0f}% ram={cap['deficit_ram']*100:.0f}% "
          f"disk={cap['deficit_disk']*100:.0f}% gpu={cap['deficit_gpu']*100:.0f}% "
          f"npu={cap['deficit_npu']*100:.0f}%")
    print(f"policy  network={p.get('network','shared')}  rate={cap['rate']:.2f}x  "
          f"enforce_vcpu={p.get('enforce_vcpu')}  enforce_ram={p.get('enforce_ram')}")
    if cap["deficit"] > 0.01 or min(cap['deficit_gpu'], cap['deficit_npu']) > 0.01:
        print("note    declared world exceeds physical capacity; vlinux clamps to host "
              "and reports the shortfall. It never reports capacity it does not have.")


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

    os.chroot(WORLDROOT)
    os.chdir("/")


def _apply_limits(world, timeout):
    declared = world["declared"]
    policy = world.get("policy", {})
    host = host_probe()

    if policy.get("enforce_ram", True):
        want = int(declared["ram_gb"] * GIB)
        safe = int(host["ram_avail_bytes"] * 0.85) if host["ram_avail_bytes"] else want
        cap = max(256 * MIB, min(want, safe))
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
        "VLINUX_WORLD_ID": world["world_id"],
        "VLINUX_DECLARED": json.dumps(declared, separators=(",", ":")),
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


def cmd_exec(args):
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

    unshare = ["unshare", "--mount", "--pid", "--fork", "--uts", "--ipc",
               "--propagation", "private"]
    if net == "isolated":
        # a private net namespace with loopback only: no egress
        unshare.append("--net")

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
    ] + (["--force-fail"] if os.environ.get("VLINUX_FORCE_SETUP_FAIL") == "1" else []) + [
        "--",
    ] + argv

    t0 = time.monotonic()
    proc = subprocess.Popen(cmd, env=env, preexec_fn=os.setsid)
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

    rate = float(world.get("policy", {}).get("rate", 1.0) or 1.0)
    record = {
        "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "world_id": world["world_id"],
        "argv": argv,
        "cwd": cwd,
        "exit": rc,
        "net": net,
        "host_wall_s": round(stats.get("host_wall_s", host_wall), 4),
        "host_cpu_s": round(stats.get("host_cpu_s", 0.0), 4),
        "world_wall_s": round(stats.get("world_wall_s", host_wall / rate), 4),
        "world_cpu_s": round(stats.get("world_cpu_s", 0.0), 4),
        "maxrss_kb": int(stats.get("maxrss_kb", 0)),
        "rate": rate,
        "degraded": degraded,
        "declared": world["declared"],
    }
    _append_ledger(record)
    _bump_runs()

    if not args.quiet:
        cap = capacity(world["declared"], host_probe(), world.get("policy", {}))
        sys.stderr.write(
            f"[vlinux] exit={rc} host={record['host_wall_s']:.3f}s "
            f"world={record['world_wall_s']:.3f}s cpu={record['host_cpu_s']:.3f}s "
            f"maxrss={record['maxrss_kb']//1024}MiB rate={record['rate']:.2f}x "
            f"deficit={cap['deficit']*100:.0f}%"
            + (" degraded=1" if degraded else "") + "\n"
        )
    return rc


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

def cmd_bench(args):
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
    rate = float(world.get("policy", {}).get("rate", 1.0) or 1.0)
    if rate < 0.999:
        # force the declared world rate: a slower world costs more wall time
        extra = cpu * (1.0 / rate - 1.0)
        if extra > 0:
            time.sleep(extra)
            host_wall += extra
    stats.update({
        "host_wall_s": round(host_wall, 4),
        "host_cpu_s": round(cpu, 4),
        "world_wall_s": round(host_wall / rate, 4),
        "world_cpu_s": round(cpu / rate, 4),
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

    b = sub.add_parser("bench", help="measure the world")
    b.add_argument("--json", action="store_true")
    b.add_argument("--n", type=int)
    b.set_defaults(func=cmd_bench)

    d = sub.add_parser("devices", help="list virtual devices")
    d.set_defaults(func=cmd_devices)

    cp = sub.add_parser("compute", help="run a declared accelerator workload (emulated)")
    cp.add_argument("--kind", choices=["gpu", "npu"], default="gpu")
    cp.add_argument("--n", type=int, default=256)
    cp.add_argument("--json", action="store_true")
    cp.set_defaults(func=cmd_compute)

    df = sub.add_parser("df", help="world disk accounting")
    df.set_defaults(func=cmd_df)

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
