# vlinux troubleshooting

## `doctor` reports `sudo -n works` as FAIL

The world needs passwordless sudo to create namespaces. Check:

```bash
sudo -n true && echo ok
```

If it prompts, the sandbox does not grant passwordless sudo and vlinux cannot
build a world in this image. Report the failure; do not bypass it.

## `world setup failed: mount ... does not exist`

A expected mount point (`/workspace`, `/srv`, `/mnt`, `/tmp`, `/dev/shm`) is
missing from the image. List them:

```bash
ls -d /workspace /srv /mnt /tmp /dev/shm
```

The world skips optional surfaces but requires `/workspace` and `/tmp`.

## `world setup failed: unshare failed: Operation not permitted`

The container forbids namespace creation. Confirm:

```bash
sudo unshare --mount --pid --fork true
```

## Command exits 125

World setup failed before the command ran. The exact mount or namespace error
is printed on stderr. Nothing was executed.

## Command exits 127

`exec` failed to find the binary. Use an absolute path or check `PATH` inside
the world:

```bash
vlinux exec -- sh -c 'echo $PATH'
```

## Command exits 124

Timeout. Raise it:

```bash
vlinux exec --timeout 1800 -- make
```

## Network fails inside the world

The default is `--net shared`, which keeps host egress. If you passed
`--net isolated`, only loopback exists by design.

## Files written by the world look wrong to the platform

The world runs as your uid. It does not run as root. If a file is owned by
`root`, the command was run outside vlinux.

## `vlinux df` shows less physical space than declared

Declared disk is thin: the world reports the declared capacity, while writes
stop at physical free space. The gap is intentional and always reported.

## The world cannot be built at all

`doctor` fails on `sudo -n works` or `namespaces` means the image forbids
world construction. Report it, then use the single auditable exception:

```bash
vlinux exec --allow-degraded -- CMD
```

The run executes on the host, prints `Isolation is OFF`, and writes
`degraded: true` to the ledger. It is a reported exception, not a silent
fallback, and it exists so a capability regression cannot lock the account out
of its own terminal.
