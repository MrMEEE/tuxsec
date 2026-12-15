# TuxSec KVM Test Environment

A single Python script (`testenv.py`) that spins up a disposable three-VM lab
on your local KVM/libvirt host to develop and test TuxSec end-to-end:

| VM               | Role                              | IP               |
|-------------------|-----------------------------------|------------------|
| `tuxsec-server`   | API server + Web UI + MariaDB + Valkey (Redis-compatible) | `192.168.200.10` |
| `tuxsec-client1`  | Agent (`tuxsec-rootd` + `tuxsec-agent`) + firewalld | `192.168.200.11` |
| `tuxsec-client2`  | Agent (`tuxsec-rootd` + `tuxsec-agent`) + firewalld | `192.168.200.12` |

All three VMs are built from the official **CentOS Stream 10 GenericCloud**
qcow2 image, provisioned headlessly with cloud-init, and live on their own
isolated, NAT'd libvirt network (`tuxsecnet`, `192.168.200.0/24`) so they
won't collide with anything else on your machine.

The code you're working on in this repo is deployed with `rsync` over SSH,
and the agent VMs use an **editable pip install** (`pip install -e .`), so
after the first provisioning run, a code change just needs a sync + service
restart — no reinstall, no rebuild.

Everything is driven by `testenv.py` (stdlib only, no extra Python packages
to install) using subcommands: `up`, `down`, `status`, `sync`, `ssh`. The
only other files are cloud-init/systemd *templates* (plain data, not
scripts) under `cloud-init/` and `systemd/`.

## 1. Prerequisites (on your host, not inside a VM)

- Python 3.9+ (stdlib only - no pip install needed for `testenv.py` itself)
- KVM/libvirt: `virt-install`, `virsh`, `qemu-img`
- `rsync`, `openssh-clients`
- `acl` (provides `setfacl`) - lets `testenv.py` automatically grant the
  QEMU process user access to your repo under `qemu:///system` (see note
  below); not strictly required, but you'll hit a permission error without it
- A cloud-init ISO builder: `cloud-image-utils` (`cloud-localds`) **or**
  `genisoimage`/`mkisofs`/`xorriso`
- Enough free disk space (~3 GB for the base image + thin-provisioned space
  for the three VM disks, though actual usage stays low thanks to qcow2
  backing files)
- Permission to talk to libvirt (member of the `libvirt` group, or run with
  `sudo`, or set `TUXSEC_LIBVIRT_URI=qemu:///session`)

Fedora/RHEL/CentOS host:
```bash
sudo dnf install virt-install libvirt qemu-img cloud-utils rsync openssh-clients acl
sudo usermod -aG libvirt "$USER"   # log out/in afterwards
```

Debian/Ubuntu host:
```bash
sudo apt install virtinst libvirt-daemon-system qemu-utils cloud-image-utils rsync openssh-client acl
sudo usermod -aG libvirt "$USER"
```

> **Why `acl`?** With the default `qemu:///system` connection, QEMU itself
> runs as a dedicated system user (`qemu` on Fedora/RHEL/CentOS,
> `libvirt-qemu` on Debian/Ubuntu) — not as you. If this repo lives under
> your home directory, that user can't open the VM disk images there unless
> it's explicitly granted access. `testenv.py up` does this automatically
> with `setfacl` (no `sudo` needed, since you already own the directories),
> so no manual chmod/sudo of your home directory is required. If `setfacl`
> isn't installed, `up` prints a warning and you may see
> `virt-install ... Permission denied` opening the disk — install `acl` and
> re-run, or use `TUXSEC_LIBVIRT_URI=qemu:///session` (runs QEMU as you, at
> the cost of some sandboxing/host networking features).


## 2. Bring the environment up

```bash
cd testenv
./testenv.py up
```

This downloads the base image (once), creates the `tuxsecnet` network, boots
all three VMs with static IPs via cloud-init, waits for them to come up,
rsyncs this repository to `/opt/tuxsec` on each, and provisions them:

- **Server**: MariaDB + Valkey installed and started, Python venv created,
  `requirements.txt` installed, Django migrations run, a default
  **admin/admin** superuser created, and `tuxsec-api` / `tuxsec-web` /
  `tuxsec-syncd` systemd services installed and started.
- **Clients**: Python venv created, the repo installed with
  `pip install -e .` (editable — see below), `agent/agent.yaml` written with
  `mode: pull` pointing at the server, and `tuxsec-rootd` / `tuxsec-agent`
  systemd services installed.

At the end it prints the Web UI/API URLs and SSH shortcuts. Re-running
`./testenv.py up` later is safe — it skips VMs/network that already exist
and just re-syncs and re-provisions.

> Agents won't fully come online until they're **registered** in the Web UI
> (to obtain an `agent_id`/`api_key`). After registering an agent there, SSH
> in, edit `/opt/tuxsec/agent/agent.yaml` on that client, and run
> `sudo systemctl restart tuxsec-agent`.

## 3. The dev loop: get code changes onto the VMs

After editing files locally, run:

```bash
./testenv.py sync
```

This rsyncs the repo to all three VMs (excluding `.git`, `.venv`,
`__pycache__`, databases, logs) and restarts only the relevant services
(`tuxsec-api`/`tuxsec-web`/`tuxsec-syncd` on the server,
`tuxsec-rootd`/`tuxsec-agent` on the clients). Typical turnaround is a couple
of seconds.

Useful variants:

```bash
./testenv.py sync tuxsec-server          # only sync+restart one VM
./testenv.py sync --provision            # re-run full provisioning (after
                                          # changing requirements.txt, adding
                                          # a systemd unit, etc.)
./testenv.py sync --watch                # auto-sync whenever a local file
                                          # changes (pure Python polling,
                                          # no extra tools needed)
```

For the fastest inner loop, run `./testenv.py sync --watch` in a terminal
while you edit — every save gets pushed and the services restarted
automatically.

## 4. Everyday commands

```bash
./testenv.py status                       # VM state, SSH reachability, service status
./testenv.py ssh tuxsec-server             # SSH shell on a VM
./testenv.py ssh tuxsec-client1 -- journalctl -u tuxsec-agent -f
./testenv.py down                          # power off the 3 VMs (keeps domains, disks,
                                            # network, base image, SSH keys - `up` just
                                            # restarts them, no reprovisioning)
./testenv.py down --purge                  # fully undefine the VMs and remove their disks/
                                            # seed ISOs and the network, and reset
                                            # known_hosts (recreated VMs get new SSH host
                                            # keys). Keeps the base image and SSH keypair.
```

Direct `virsh`/`ssh` access also works, e.g.:
```bash
virsh --connect qemu:///system console tuxsec-server   # serial console if SSH is unreachable
ssh -i testenv/.state/ssh/id_tuxsectest tuxsecdev@192.168.200.10
```

## 5. Configuration

Everything (VM names/IPs/sizes, network, image URL, deploy path, SSH user)
lives in the constants near the top of [`testenv.py`](./testenv.py) — edit
it before the first `./testenv.py up` if you want different resource sizes,
a different `qemu:///session` libvirt URI, etc.

By default all downloaded/generated state (the base image, VM disks, seed
ISOs, and the dedicated SSH keypair) lives under `testenv/.state`, inside
your home directory / repo checkout. If you find that directory's contents
keep disappearing between runs (re-downloading the base image every time,
"VM already defined, skipping creation" followed by a missing-disk/seed
error, or SSH suddenly failing because the keypair is gone) even though
you never ran `down --purge` or deleted anything yourself, something
*outside* this script is clearing it - commonly real-time AV/EDR scanning
or quarantining hidden dot-directories containing large binaries and
unencrypted private keys, or a roaming-profile/quota cleanup policy on
managed/AD-joined workstations. Point `testenv/.state` somewhere that
process doesn't touch with:

```bash
export TUXSEC_STATE_DIR=/var/tmp/tuxsec-testenv-state   # or any local, non-synced path
./testenv.py up
```

(worth checking with your IT/security team too, since the underlying cause
is outside this script's control).

## Notes / limitations

- This setup favors **fast iteration over production hardening**: all
  services (except `tuxsec-rootd`, which must be root) run as a single
  `tuxsecdev` user, Django runs via `manage.py runserver`, and a default
  `admin/admin` superuser is created. Don't reuse this configuration outside
  a throwaway lab.
- The Web UI's `DATABASES` setting defaults to MariaDB (`tuxsec`/`tuxsec`/
  `tuxsec_password`@`localhost`), which is exactly what's provisioned on the
  server VM, so no `.env` overrides are needed there. The FastAPI API server
  is configured via a generated `/opt/tuxsec/.env` to use SQLite + the
  Valkey instance as its Redis-compatible queue.
