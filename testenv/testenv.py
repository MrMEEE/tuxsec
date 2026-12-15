#!/usr/bin/env python3
"""
TuxSec KVM test environment manager.

Spins up a disposable lab of 1 server + 2 clients on local KVM/libvirt,
all based on the CentOS Stream 10 GenericCloud qcow2 image, and provides a
fast rsync-based workflow for pushing local code changes to the VMs.

Usage:
    testenv.py up                         create/start + provision all VMs
    testenv.py down [--purge]             power off the VMs (keeps domains,
                                           disks, network, base image); with
                                           --purge, fully wipe the VMs/disks/
                                           network and reset known_hosts
    testenv.py status                     VM state, SSH reachability, services
    testenv.py sync [NAME ...] [--provision] [--watch]
                                           push local code changes (+ restart
                                           services, or re-run provisioning)
    testenv.py ssh NAME [-- CMD ...]      SSH shell / run a command on a VM

Run with -h on any subcommand for details. All tunables (VM names/IPs/sizes,
network, image URL, deploy path, SSH user) are defined as constants near the
top of this file.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from string import Template

# --------------------------------------------------------------------------
# Configuration - edit these before the first `up` if you want different
# resource sizes, a different libvirt URI, etc.
# --------------------------------------------------------------------------

TESTENV_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTENV_DIR.parent

# Override with TUXSEC_STATE_DIR if something outside this script keeps
# clearing files under the repo's hidden testenv/.state directory (seen in
# practice on some managed/AD-joined workstations: AV/EDR or a roaming
# profile sync quarantining or pruning hidden dot-directories, SSH private
# keys, or large binary files like the qcow2/ISO images). Pointing this at a
# path outside your home directory / profile sync scope works around that.
STATE_DIR = Path(os.environ.get("TUXSEC_STATE_DIR", str(TESTENV_DIR / ".state"))).resolve()
IMAGES_DIR = STATE_DIR / "images"
DISKS_DIR = STATE_DIR / "disks"
SEEDS_DIR = STATE_DIR / "seeds"
SSH_DIR = STATE_DIR / "ssh"

LIBVIRT_URI = os.environ.get("TUXSEC_LIBVIRT_URI", "qemu:///system")

NETWORK_NAME = "tuxsecnet"
NETWORK_PREFIX = "192.168.200"
NETWORK_GATEWAY = f"{NETWORK_PREFIX}.1"
NETWORK_NETMASK = "255.255.255.0"
NETWORK_DHCP_START = f"{NETWORK_PREFIX}.50"
NETWORK_DHCP_END = f"{NETWORK_PREFIX}.199"

CENTOS_IMAGE_URL = (
    "https://cloud.centos.org/centos/10-stream/x86_64/images/"
    "CentOS-Stream-GenericCloud-10-latest.x86_64.qcow2"
)
BASE_IMAGE = IMAGES_DIR / "CentOS-Stream-GenericCloud-10.qcow2"
# Real GenericCloud qcow2 images are several hundred MB to a few GB; anything
# much smaller is almost certainly a truncated download or a CDN error page.
MIN_BASE_IMAGE_BYTES = 300 * 1024 * 1024

SSH_USER = "tuxsecdev"
SSH_KEY = SSH_DIR / "id_tuxsectest"
KNOWN_HOSTS = SSH_DIR / "known_hosts"
DEPLOY_PATH = "/opt/tuxsec"

API_PORT = 8000
WEB_PORT = 8001

SERVER_NAME = "tuxsec-server"
VMS = {
    "tuxsec-server": dict(
        ip=f"{NETWORK_PREFIX}.10", mac="52:54:00:aa:00:10",
        role="server", ram=2048, vcpus=2, disk="20G",
    ),
    "tuxsec-client1": dict(
        ip=f"{NETWORK_PREFIX}.11", mac="52:54:00:aa:00:11",
        role="client", ram=1024, vcpus=1, disk="10G",
    ),
    "tuxsec-client2": dict(
        ip=f"{NETWORK_PREFIX}.12", mac="52:54:00:aa:00:12",
        role="client", ram=1024, vcpus=1, disk="10G",
    ),
}
SERVER_IP = VMS[SERVER_NAME]["ip"]

RSYNC_EXCLUDES = [
    ".git/", ".venv/", "__pycache__/", "*.pyc",
    "testenv/.state/", "web_ui/logs/", "*.db",
]

# --------------------------------------------------------------------------
# Remote provisioning scripts (run on the VM via `ssh ... sudo bash -s`).
# Tokens of the form @@NAME@@ are substituted by Python before sending;
# everything else (including $(...) and ${...}) is plain bash, left alone.
# --------------------------------------------------------------------------

SERVER_PROVISION_SCRIPT = """\
set -euo pipefail
DEPLOY_PATH="@@DEPLOY_PATH@@"
APP_USER="@@APP_USER@@"
DB_NAME="@@DB_NAME@@"
DB_USER="@@DB_USER@@"
DB_PASSWORD="@@DB_PASSWORD@@"

echo "==> Setting up MariaDB"
systemctl enable --now mariadb
mysql -u root <<SQL
CREATE DATABASE IF NOT EXISTS ${DB_NAME} CHARACTER SET utf8mb4;
CREATE USER IF NOT EXISTS '${DB_USER}'@'localhost' IDENTIFIED BY '${DB_PASSWORD}';
GRANT ALL PRIVILEGES ON ${DB_NAME}.* TO '${DB_USER}'@'localhost';
FLUSH PRIVILEGES;
SQL

echo "==> Setting up Valkey (Redis-compatible, used as REDIS_URL)"
systemctl enable --now valkey

echo "==> Opening firewalld ports for the API server and Web UI"
firewall-cmd --permanent --add-port=@@API_PORT@@/tcp >/dev/null
firewall-cmd --permanent --add-port=@@WEB_PORT@@/tcp >/dev/null
firewall-cmd --reload >/dev/null

echo "==> Creating Python virtualenv"
if [ ! -d "${DEPLOY_PATH}/.venv" ]; then
    sudo -u "${APP_USER}" python3 -m venv "${DEPLOY_PATH}/.venv"
fi
sudo -u "${APP_USER}" "${DEPLOY_PATH}/.venv/bin/pip" install --upgrade pip -q
# The root requirements.txt doesn't cover everything each component needs
# (e.g. mysqlclient, needed by web_ui's MariaDB backend, only lives in
# web_ui/requirements.txt) - install all three so nothing is missing.
sudo -u "${APP_USER}" "${DEPLOY_PATH}/.venv/bin/pip" install -q -r "${DEPLOY_PATH}/requirements.txt"
sudo -u "${APP_USER}" "${DEPLOY_PATH}/.venv/bin/pip" install -q -r "${DEPLOY_PATH}/api_server/requirements.txt"
sudo -u "${APP_USER}" "${DEPLOY_PATH}/.venv/bin/pip" install -q -r "${DEPLOY_PATH}/web_ui/requirements.txt"

echo "==> Writing api_server .env (SQLite DB, Valkey/Redis for the queue)"
if [ ! -f "${DEPLOY_PATH}/.env" ]; then
    SECRET_KEY=$(openssl rand -hex 32)
    API_SECRET_KEY=$(openssl rand -hex 32)
    cat > "${DEPLOY_PATH}/.env" <<ENV
DATABASE_URL=sqlite:///./tuxsec.db
REDIS_URL=redis://localhost:6379/0
SECRET_KEY=${SECRET_KEY}
API_SECRET_KEY=${API_SECRET_KEY}
API_HOST=0.0.0.0
API_PORT=@@API_PORT@@
LOG_LEVEL=INFO
ENV
    chown "${APP_USER}:${APP_USER}" "${DEPLOY_PATH}/.env"
fi

echo "==> Running Django migrations (Web UI uses the MariaDB DB created above)"
sudo -u "${APP_USER}" "${DEPLOY_PATH}/.venv/bin/python" "${DEPLOY_PATH}/web_ui/manage.py" migrate --noinput

if ! sudo -u "${APP_USER}" "${DEPLOY_PATH}/.venv/bin/python" "${DEPLOY_PATH}/web_ui/manage.py" shell -c \\
    "from django.contrib.auth import get_user_model; import sys; sys.exit(0 if get_user_model().objects.filter(is_superuser=True).exists() else 1)" 2>/dev/null; then
    echo "==> Creating default Django superuser admin/admin (TEST ENVIRONMENT ONLY)"
    sudo -u "${APP_USER}" env DJANGO_SUPERUSER_USERNAME=admin DJANGO_SUPERUSER_PASSWORD=admin DJANGO_SUPERUSER_EMAIL=admin@tuxsec.test \\
        "${DEPLOY_PATH}/.venv/bin/python" "${DEPLOY_PATH}/web_ui/manage.py" createsuperuser --noinput
fi

echo "==> Installing systemd units"
cat > /etc/systemd/system/tuxsec-api.service <<'UNIT'
@@API_UNIT@@
UNIT
cat > /etc/systemd/system/tuxsec-web.service <<'UNIT'
@@WEB_UNIT@@
UNIT
cat > /etc/systemd/system/tuxsec-syncd.service <<'UNIT'
@@SYNCD_UNIT@@
UNIT
systemctl daemon-reload
systemctl enable --now tuxsec-api tuxsec-web tuxsec-syncd
systemctl restart tuxsec-api tuxsec-web tuxsec-syncd

echo "==> Server provisioning complete"
"""

CLIENT_PROVISION_SCRIPT = """\
set -euo pipefail
DEPLOY_PATH="@@DEPLOY_PATH@@"
APP_USER="@@APP_USER@@"
SERVER_URL="@@SERVER_URL@@"

echo "==> Creating TuxSec runtime directories"
mkdir -p /etc/tuxsec/certs /var/run/tuxsec /var/log/tuxsec
chown "${APP_USER}:${APP_USER}" /var/log/tuxsec

echo "==> Creating Python virtualenv"
if [ ! -d "${DEPLOY_PATH}/.venv" ]; then
    sudo -u "${APP_USER}" python3 -m venv "${DEPLOY_PATH}/.venv"
fi
sudo -u "${APP_USER}" "${DEPLOY_PATH}/.venv/bin/pip" install --upgrade pip -q
# Editable install: the tuxsec-rootd/tuxsec-agent/tuxsec-cli console scripts
# import directly from the rsynced source tree, so a code sync + service
# restart is all a change needs - no reinstall.
sudo -u "${APP_USER}" "${DEPLOY_PATH}/.venv/bin/pip" install -q -e "${DEPLOY_PATH}"
sudo -u "${APP_USER}" "${DEPLOY_PATH}/.venv/bin/pip" install -q -r "${DEPLOY_PATH}/agent/requirements.txt"

echo "==> Writing default agent.yaml (mode: pull) if not already present"
if [ ! -f "${DEPLOY_PATH}/agent/agent.yaml" ]; then
    cat > "${DEPLOY_PATH}/agent/agent.yaml" <<YAML
mode: pull
server_url: ${SERVER_URL}
agent_id: null  # set after registering this agent in the Web UI
api_key: null   # set after registering this agent in the Web UI
poll_interval: 15
listen_host: 0.0.0.0
listen_port: 8443
ssl_cert: /etc/tuxsec/certs/agent.crt
ssl_key: /etc/tuxsec/certs/agent.key
ca_cert: /etc/tuxsec/certs/ca.crt
log_level: INFO
log_file: /var/log/tuxsec/agent.log
rootd_socket: /var/run/tuxsec/rootd.sock
YAML
    chown "${APP_USER}:${APP_USER}" "${DEPLOY_PATH}/agent/agent.yaml"
fi

echo "==> Installing systemd units"
cat > /etc/systemd/system/tuxsec-rootd.service <<'UNIT'
@@ROOTD_UNIT@@
UNIT
cat > /etc/systemd/system/tuxsec-agent.service <<'UNIT'
@@AGENT_UNIT@@
UNIT
systemctl daemon-reload
systemctl enable --now tuxsec-rootd
systemctl enable tuxsec-agent
systemctl restart tuxsec-rootd
systemctl restart tuxsec-agent || true

echo "==> Client provisioning complete"
echo "    Register this agent in the Web UI, then set agent_id/api_key in"
echo "    ${DEPLOY_PATH}/agent/agent.yaml and run: systemctl restart tuxsec-agent"
"""

# --------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------


def log(msg: str) -> None:
    print(f"\033[0;34m==>\033[0m {msg}")


def ok(msg: str) -> None:
    print(f"\033[0;32m✓\033[0m {msg}")


def warn(msg: str) -> None:
    print(f"\033[1;33m⚠\033[0m {msg}")


def die(msg: str) -> None:
    print(f"\033[0;31m✗ {msg}\033[0m", file=sys.stderr)
    sys.exit(1)


def require_cmd(cmd: str, hint: str) -> None:
    if shutil.which(cmd) is None:
        die(f"Missing required tool: {cmd}. {hint}")


def run(cmd: list[str], check: bool = True, capture: bool = False, input_text: str | None = None,
        timeout: float | None = None):
    try:
        return subprocess.run(
            cmd,
            check=check,
            text=True,
            input=input_text,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as e:
        return subprocess.CompletedProcess(cmd, returncode=124, stdout=e.stdout or "",
                                            stderr=(e.stderr or "") + f"\n[timed out after {timeout}s]")


def virsh(*args: str, check: bool = True, capture: bool = False):
    return run(["virsh", "--connect", LIBVIRT_URI, *args], check=check, capture=capture)


def vm_exists(name: str) -> bool:
    return virsh("dominfo", name, check=False, capture=True).returncode == 0


def vm_running(name: str) -> bool:
    res = virsh("domstate", name, check=False, capture=True)
    return res.returncode == 0 and res.stdout.strip() == "running"


def ssh_opts() -> list[str]:
    return [
        "-o", f"UserKnownHostsFile={KNOWN_HOSTS}",
        "-o", "StrictHostKeyChecking=accept-new",
        "-o", "ConnectTimeout=5",
        # Go straight to our dedicated keypair. Without this, SSH clients on
        # Kerberos/AD-joined hosts default to trying gssapi-with-mic first,
        # which can hang for a long time against a throwaway VM with no
        # matching Kerberos realm - ConnectTimeout doesn't help here since
        # that only bounds the initial TCP connect, not post-connect auth.
        "-o", "PreferredAuthentications=publickey",
        "-o", "GSSAPIAuthentication=no",
        "-i", str(SSH_KEY),
    ]


def ensure_ssh_key() -> None:
    SSH_DIR.mkdir(parents=True, exist_ok=True)
    if not SSH_KEY.exists():
        log("Generating dedicated SSH keypair for the test environment")
        run(["ssh-keygen", "-t", "ed25519", "-f", str(SSH_KEY), "-N", "", "-C", "tuxsec-testenv"], capture=True)
    KNOWN_HOSTS.touch()


def require_ssh_key() -> None:
    """Fail clearly (instead of a raw rsync/ssh traceback) if our dedicated
    keypair is missing - e.g. because testenv/.state was wiped by something
    outside this script (AV/EDR, a cleanup job, manual deletion, etc.).

    Regenerating a *new* keypair would NOT fix access to VMs that already
    exist: their authorized_keys was baked in via cloud-init from the old
    (now gone) public key, and a fresh keypair can never match it. The only
    way forward at that point is to rebuild the VMs so cloud-init embeds the
    newly generated key.
    """
    if not SSH_KEY.exists():
        die(f"SSH keypair not found at {SSH_KEY} (testenv/.state may have been cleared). "
            "A newly generated key would not match what's already baked into any existing "
            "VMs, so this can't be fixed in place - run './testenv.py down --purge' (safe "
            "even if files are already gone) followed by './testenv.py up' to rebuild cleanly.")


def forget_known_host(ip: str) -> None:
    """Remove any cached host key for `ip` from our known_hosts file.

    Needed whenever a VM's disk is (re)created from scratch: cloud-init
    generates brand new SSH host keys on first boot, so a stale entry from a
    previous VM at the same IP would otherwise make every later connection
    fail with a scary (but correct) "REMOTE HOST IDENTIFICATION HAS CHANGED"
    error, since StrictHostKeyChecking=accept-new only auto-trusts *unknown*
    hosts, not ones whose key just changed.
    """
    if KNOWN_HOSTS.exists() and shutil.which("ssh-keygen"):
        run(["ssh-keygen", "-R", ip, "-f", str(KNOWN_HOSTS)], check=False, capture=True)


def ssh_run(name: str, command: str, input_text: str | None = None, check: bool = True):
    ip = VMS[name]["ip"]
    return run(
        ["ssh", *ssh_opts(), f"{SSH_USER}@{ip}", command],
        check=check, capture=False, input_text=input_text,
    )


def ssh_test(name: str) -> tuple[bool, str]:
    """Return (success, stderr) - stderr lets callers surface *why* a failed
    attempt failed (auth rejected vs. connection refused vs. timed out)."""
    ip = VMS[name]["ip"]
    res = run(["ssh", "-o", "BatchMode=yes", *ssh_opts(), f"{SSH_USER}@{ip}", "true"],
              check=False, capture=True, timeout=15)
    return res.returncode == 0, (res.stderr or "").strip()


def rsync_push(name: str) -> None:
    ip = VMS[name]["ip"]
    cmd = ["rsync", "-az", "--delete", "-e", "ssh " + " ".join(ssh_opts())]
    for pattern in RSYNC_EXCLUDES:
        cmd += [f"--exclude={pattern}"]
    cmd += [f"{REPO_ROOT}/", f"{SSH_USER}@{ip}:{DEPLOY_PATH}/"]
    run(cmd)


def wait_for_vm_ready(name: str) -> None:
    ip = VMS[name]["ip"]
    log(f"Waiting for {name} ({ip}) to answer SSH...")
    last_err = ""
    for attempt in range(90):
        success, last_err = ssh_test(name)
        if success:
            print()
            break
        print(".", end="", flush=True)
        # Surface the actual failure once early on, instead of staying
        # silent for up to 15 minutes before an unexplained timeout.
        if attempt == 3 and last_err:
            print()
            warn(f"Still failing to reach {name}, last error: {last_err}")
        time.sleep(10)
    else:
        print()
        die(f"{name} did not become reachable over SSH after 15 minutes"
            + (f" (last error: {last_err})" if last_err else "") + ". "
            f"Try: virsh --connect {LIBVIRT_URI} console {name}")
    ok(f"{name} is reachable over SSH")
    log(f"Waiting for cloud-init to finish on {name}...")
    ssh_run(name, "sudo cloud-init status --wait >/dev/null 2>&1 || true")
    ok(f"{name} cloud-init finished")


def render(template_path: Path, mapping: dict) -> str:
    return Template(template_path.read_text()).substitute(mapping)


def make_seed_iso(iso_path: Path, user_data: Path, meta_data: Path, net_config: Path) -> None:
    if shutil.which("cloud-localds"):
        run(["cloud-localds", f"--network-config={net_config}", str(iso_path), str(user_data), str(meta_data)])
    elif shutil.which("genisoimage"):
        run(["genisoimage", "-output", str(iso_path), "-volid", "cidata", "-joliet", "-rock",
             str(user_data), str(meta_data), str(net_config)], capture=True)
    elif shutil.which("mkisofs"):
        run(["mkisofs", "-output", str(iso_path), "-volid", "cidata", "-joliet", "-rock",
             str(user_data), str(meta_data), str(net_config)], capture=True)
    elif shutil.which("xorriso"):
        run(["xorriso", "-as", "genisoimage", "-output", str(iso_path), "-volid", "cidata", "-joliet", "-rock",
             str(user_data), str(meta_data), str(net_config)], capture=True)
    else:
        die("No ISO builder found. Install one of: cloud-image-utils (cloud-localds), genisoimage, mkisofs, xorriso.")


def download_base_image() -> None:
    if BASE_IMAGE.exists():
        size = BASE_IMAGE.stat().st_size
        if size >= MIN_BASE_IMAGE_BYTES:
            ok(f"Base image already downloaded: {BASE_IMAGE} ({size // 1_000_000} MB)")
            return
        warn(f"Cached base image is only {size // 1_000_000} MB - that's too small to be a real "
             "GenericCloud image (a previous download likely got truncated or blocked). Re-downloading.")
        BASE_IMAGE.unlink()
    else:
        # Spell out *why* we're downloading when the file isn't there at all,
        # since this exact path has recurred before due to something outside
        # this script clearing files under testenv/.state between runs.
        # Listing the parent directory's actual contents pins down whether
        # the file is genuinely gone vs. present under an unexpected name.
        if IMAGES_DIR.exists():
            siblings = sorted(p.name for p in IMAGES_DIR.iterdir())
            warn(f"No base image found at {BASE_IMAGE}. Contents of {IMAGES_DIR}: "
                 f"{siblings if siblings else '(empty)'}")
        else:
            warn(f"No base image found at {BASE_IMAGE} ({IMAGES_DIR} doesn't exist either). "
                 f"If this keeps happening across separate 'up' runs, something outside this "
                 f"script is clearing testenv/.state - consider setting TUXSEC_STATE_DIR to a "
                 f"location outside your home directory / profile sync scope.")

    log("Downloading CentOS Stream 10 GenericCloud image (this only happens once)...")
    tmp = BASE_IMAGE.with_suffix(".part")
    tmp.unlink(missing_ok=True)

    # A browser-like User-Agent avoids some CDNs throttling/blocking the
    # default "Python-urllib/x.y" UA, which can otherwise return a small
    # error/placeholder page instead of the actual image.
    req = urllib.request.Request(CENTOS_IMAGE_URL, headers={"User-Agent": "Mozilla/5.0 (tuxsec-testenv)"})
    try:
        with urllib.request.urlopen(req) as resp, open(tmp, "wb") as out:
            total = int(resp.headers.get("Content-Length") or 0)
            downloaded = 0
            last_pct = -1
            while True:
                chunk = resp.read(1024 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                downloaded += len(chunk)
                if total:
                    pct = downloaded * 100 // total
                    if pct != last_pct:
                        print(f"\r    {pct:3d}% ({downloaded // 1_000_000} / {total // 1_000_000} MB)",
                              end="", flush=True)
                        last_pct = pct
    except Exception:
        tmp.unlink(missing_ok=True)
        raise
    print()

    size = tmp.stat().st_size
    if total and size != total:
        tmp.unlink(missing_ok=True)
        die(f"Download incomplete: got {size // 1_000_000} MB but expected {total // 1_000_000} MB from "
            f"{CENTOS_IMAGE_URL}. Check your network connection and re-run.")
    if size < MIN_BASE_IMAGE_BYTES:
        tmp.unlink(missing_ok=True)
        die(f"Downloaded file is only {size // 1_000_000} MB - too small to be a real GenericCloud image. "
            f"The URL may be returning an error/placeholder page instead of the image: {CENTOS_IMAGE_URL}")

    tmp.rename(BASE_IMAGE)
    ok(f"Base image saved to {BASE_IMAGE} ({size // 1_000_000} MB)")


def qemu_process_user() -> str:
    """Name of the system user QEMU actually runs as under qemu:///system
    (varies by distro: 'qemu' on Fedora/RHEL/CentOS, 'libvirt-qemu' on Debian/Ubuntu)."""
    for candidate in ("qemu", "libvirt-qemu"):
        if run(["getent", "passwd", candidate], check=False, capture=True).returncode == 0:
            return candidate
    return "qemu"


def grant_qemu_access() -> None:
    """Grant the QEMU process user traversal/read access to the directories
    holding VM disks, the base image and seed ISOs, via POSIX ACLs.

    Under qemu:///system, QEMU runs as a dedicated system user (not you), so
    without this it can't open files under your home directory even though
    you own them - virt-install fails with "Permission denied" reading the
    disk. No sudo is needed: you already own these directories, so you can
    grant ACLs on them yourself.
    """
    if LIBVIRT_URI != "qemu:///system":
        return  # qemu:///session runs QEMU as you - nothing to do
    if not shutil.which("setfacl"):
        warn("setfacl not found (package 'acl'). If virt-install reports "
             "'Permission denied' opening a VM disk, install acl and re-run, "
             "or set TUXSEC_LIBVIRT_URI=qemu:///session instead.")
        return

    user = qemu_process_user()
    ancestors = []
    d = STATE_DIR
    while True:
        ancestors.append(d)
        # Stop once we reach a directory already traversable by anyone (e.g.
        # most of /var/tmp, /tmp), the repo's own parent, or the filesystem
        # root - whichever comes first. This keeps the walk short and avoids
        # pointlessly granting ACLs all the way up to "/" when STATE_DIR has
        # been relocated (via TUXSEC_STATE_DIR) outside the repo.
        try:
            world_traversable = bool(d.stat().st_mode & 0o001)
        except OSError:
            world_traversable = False
        if world_traversable or d == REPO_ROOT.parent or d.parent == d:
            break
        d = d.parent
    for d in reversed(ancestors):
        run(["setfacl", "-m", f"u:{user}:x", str(d)], check=False, capture=True)
    for d in (IMAGES_DIR, DISKS_DIR, SEEDS_DIR):
        run(["setfacl", "-R", "-m", f"u:{user}:rx", str(d)], check=False, capture=True)
        run(["setfacl", "-d", "-m", f"u:{user}:rx", str(d)], check=False, capture=True)
    ok(f"Granted '{user}' traversal/read access to {STATE_DIR} (POSIX ACL, no sudo needed)")


def reclaim_base_image_access() -> None:
    """Re-grant our own host user read access to the shared base image.

    libvirt's DAC security driver has 'dynamic_ownership' enabled by default:
    the moment the *first* VM boots, it chown()s every file in that VM's disk
    backing chain - including this shared base image - to the qemu runtime
    user (and tightens the mode, dropping "other" read). From then on, *our
    own* `qemu-img create -b <base image>` calls for the remaining VMs are
    locked out of a file we no longer own, even though we're still the one
    running the command (not QEMU itself).

    A POSIX ACL grant survives that chown (ownership and ACLs are
    independent), so re-asserting a named-user entry for ourselves before
    every `qemu-img create` keeps us readable regardless of how many times
    libvirt has reclaimed ownership in between.
    """
    if not shutil.which("setfacl") or not BASE_IMAGE.exists():
        return
    run(["setfacl", "-m", f"u:{os.getuid()}:r", str(BASE_IMAGE)], check=False, capture=True)




def ensure_network() -> None:
    if virsh("net-info", NETWORK_NAME, check=False, capture=True).returncode == 0:
        ok(f"libvirt network '{NETWORK_NAME}' already exists")
        return
    log(f"Defining isolated libvirt network '{NETWORK_NAME}' ({NETWORK_PREFIX}.0/24)")
    net_xml = STATE_DIR / "network.xml"
    net_xml.write_text(f"""<network>
  <name>{NETWORK_NAME}</name>
  <forward mode='nat'/>
  <bridge name='virbr-tuxsec' stp='on' delay='0'/>
  <ip address='{NETWORK_GATEWAY}' netmask='{NETWORK_NETMASK}'>
    <dhcp>
      <range start='{NETWORK_DHCP_START}' end='{NETWORK_DHCP_END}'/>
    </dhcp>
  </ip>
</network>
""")
    virsh("net-define", str(net_xml))
    virsh("net-autostart", NETWORK_NAME)
    virsh("net-start", NETWORK_NAME)
    ok(f"Network '{NETWORK_NAME}' created and started")


def pick_os_variant() -> str | None:
    variant = "centos-stream10"
    if shutil.which("osinfo-query"):
        res = run(["osinfo-query", "os", f"short-id={variant}"], check=False, capture=True)
        if res.returncode != 0:
            warn(f"osinfo-db on this host doesn't know about '{variant}' yet; "
                 "virt-install will fall back to generic detection")
            return None
    return variant


def build_seed_iso(name: str) -> Path:
    """(Re)build the cloud-init NoCloud seed ISO for `name` from the current
    templates/config and our SSH public key, and return its path.

    Everything that goes into this ISO is fully deterministic (derived from
    VMS/SSH_KEY, not from any state unique to a previous build), so it's safe
    to regenerate at any time - including to recover a seed ISO that went
    missing after a VM's first boot. cloud-init records the instance-id it
    already processed, so re-presenting the same seed on a later boot is a
    no-op rather than re-running first-boot setup.
    """
    vm = VMS[name]
    log(f"Building cloud-init seed for {name} ({vm['ip']})")
    if vm["role"] == "server":
        packages = "\n".join(f"  - {p}" for p in [
            "python3", "python3-pip", "python3-devel", "gcc", "git", "rsync",
            "firewalld", "chrony", "mariadb-server", "mariadb-devel", "valkey",
            "pkgconf-pkg-config",
        ])
        extra_runcmd = "  - [ systemctl, enable, --now, mariadb ]\n  - [ systemctl, enable, --now, valkey ]"
    else:
        packages = "\n".join(f"  - {p}" for p in [
            "python3", "python3-pip", "python3-devel", "gcc", "git", "rsync", "firewalld", "chrony",
        ])
        extra_runcmd = ""

    workdir = SEEDS_DIR / name
    workdir.mkdir(parents=True, exist_ok=True)
    ssh_pubkey = (SSH_KEY.with_suffix(".pub")).read_text().strip()

    (workdir / "user-data").write_text(render(TESTENV_DIR / "cloud-init" / "user-data.yaml.tmpl", dict(
        VM_NAME=name, SSH_USER=SSH_USER, SSH_PUBKEY=ssh_pubkey, DEPLOY_PATH=DEPLOY_PATH,
        PACKAGES_YAML=packages, EXTRA_RUNCMD_YAML=extra_runcmd,
    )))
    (workdir / "meta-data").write_text(render(TESTENV_DIR / "cloud-init" / "meta-data.tmpl", dict(VM_NAME=name)))
    (workdir / "network-config").write_text(render(TESTENV_DIR / "cloud-init" / "network-config.yaml.tmpl", dict(
        VM_MAC=vm["mac"], VM_IP=vm["ip"], NETWORK_GATEWAY=NETWORK_GATEWAY,
    )))

    seed_iso = SEEDS_DIR / f"{name}-seed.iso"
    make_seed_iso(seed_iso, workdir / "user-data", workdir / "meta-data", workdir / "network-config")
    return seed_iso


def ensure_vm_storage(name: str) -> None:
    """Verify the disk/seed ISO files an already-defined domain points at
    still exist, recovering what's safely recoverable.

    Something outside this script has been known to clear files under
    testenv/.state between runs (see history of "Permission denied"/missing
    file issues) while leaving the libvirt domain definition itself intact -
    `vm_exists()` then reports the VM as already defined and create_vm()
    skips rebuilding its storage, so `virsh start` later fails trying to
    attach a backing file that's gone.

    - A missing seed ISO is always safe to regenerate (see build_seed_iso).
    - A missing disk is NOT recoverable in place: it holds the VM's actual
      installed/configured root filesystem, which can't be reconstructed
      from the base image. In that case we fail with clear guidance instead
      of a raw virsh error, since the only way forward is a full rebuild.
    """
    disk = DISKS_DIR / f"{name}.qcow2"
    seed_iso = SEEDS_DIR / f"{name}-seed.iso"

    if not disk.exists():
        die(f"VM '{name}' is defined in libvirt, but its disk ({disk}) is missing - "
            "something cleared testenv/.state without going through this script. "
            "This can't be recovered in place (the disk holds the VM's actual "
            "filesystem). Run './testenv.py down --purge' followed by './testenv.py up' "
            "to rebuild cleanly.")

    if not seed_iso.exists():
        warn(f"VM '{name}' is defined, but its cloud-init seed ISO ({seed_iso}) is missing. "
             "Regenerating it (safe - cloud-init won't re-run first-boot setup).")
        build_seed_iso(name)


def create_vm(name: str) -> None:
    vm = VMS[name]
    if vm_exists(name):
        ok(f"VM '{name}' already defined, skipping creation")
        ensure_vm_storage(name)
        return

    forget_known_host(vm["ip"])

    log(f"Creating disk for {name} (backed by base image, {vm['disk']})")
    disk = DISKS_DIR / f"{name}.qcow2"
    reclaim_base_image_access()
    run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "qcow2", "-b", str(BASE_IMAGE), str(disk), vm["disk"]])

    seed_iso = build_seed_iso(name)

    log(f"Installing VM '{name}' (role={vm['role']}, ram={vm['ram']}MB, vcpus={vm['vcpus']})")
    os_variant = pick_os_variant()
    variant_args = ["--os-variant", os_variant] if os_variant else ["--osinfo", "detect=on,require=off"]

    res = run([
        "virt-install",
        "--connect", LIBVIRT_URI,
        "--name", name,
        "--memory", str(vm["ram"]),
        "--vcpus", str(vm["vcpus"]),
        "--cpu", "host-passthrough",
        *variant_args,
        "--disk", f"path={disk},format=qcow2,bus=virtio",
        "--disk", f"path={seed_iso},device=cdrom",
        "--network", f"network={NETWORK_NAME},model=virtio,mac={vm['mac']}",
        "--graphics", "none",
        "--console", "pty,target_type=serial",
        "--import",
        "--noautoconsole",
    ], check=False)
    if res.returncode != 0:
        die(f"virt-install failed for {name}. Check 'virsh --connect {LIBVIRT_URI} list --all' and your libvirt permissions.")
    ok(f"VM '{name}' defined and started")


def provision_vm(name: str) -> None:
    vm = VMS[name]
    if vm["role"] == "server":
        api_unit = render(TESTENV_DIR / "systemd" / "tuxsec-api.service.tmpl",
                           dict(SSH_USER=SSH_USER, DEPLOY_PATH=DEPLOY_PATH))
        web_unit = render(TESTENV_DIR / "systemd" / "tuxsec-web.service.tmpl",
                           dict(SSH_USER=SSH_USER, DEPLOY_PATH=DEPLOY_PATH, WEB_PORT=WEB_PORT))
        syncd_unit = render(TESTENV_DIR / "systemd" / "tuxsec-syncd.service.tmpl",
                             dict(SSH_USER=SSH_USER, DEPLOY_PATH=DEPLOY_PATH))
        script = (SERVER_PROVISION_SCRIPT
                  .replace("@@DEPLOY_PATH@@", DEPLOY_PATH)
                  .replace("@@APP_USER@@", SSH_USER)
                  .replace("@@DB_NAME@@", "tuxsec")
                  .replace("@@DB_USER@@", "tuxsec")
                  .replace("@@DB_PASSWORD@@", "tuxsec_password")
                  .replace("@@API_PORT@@", str(API_PORT))
                  .replace("@@WEB_PORT@@", str(WEB_PORT))
                  .replace("@@API_UNIT@@", api_unit)
                  .replace("@@WEB_UNIT@@", web_unit)
                  .replace("@@SYNCD_UNIT@@", syncd_unit))
        log(f"[{name}] running server provisioning (MariaDB, Valkey, venv, migrations, systemd units)")
    else:
        rootd_unit = render(TESTENV_DIR / "systemd" / "tuxsec-rootd.service.tmpl", dict(DEPLOY_PATH=DEPLOY_PATH))
        agent_unit = render(TESTENV_DIR / "systemd" / "tuxsec-agent.service.tmpl",
                             dict(SSH_USER=SSH_USER, DEPLOY_PATH=DEPLOY_PATH))
        script = (CLIENT_PROVISION_SCRIPT
                  .replace("@@DEPLOY_PATH@@", DEPLOY_PATH)
                  .replace("@@APP_USER@@", SSH_USER)
                  .replace("@@SERVER_URL@@", f"http://{SERVER_IP}:{API_PORT}")
                  .replace("@@ROOTD_UNIT@@", rootd_unit)
                  .replace("@@AGENT_UNIT@@", agent_unit))
        log(f"[{name}] running client provisioning (venv, tuxsec-rootd/tuxsec-agent units)")

    ssh_run(name, "sudo bash -s", input_text=script)
    ok(f"[{name}] provisioned")


def restart_services(name: str) -> None:
    if VMS[name]["role"] == "server":
        log(f"[{name}] restarting tuxsec-api, tuxsec-web, tuxsec-syncd")
        ssh_run(name, "sudo systemctl restart tuxsec-api tuxsec-web tuxsec-syncd")
    else:
        log(f"[{name}] restarting tuxsec-rootd, tuxsec-agent")
        ssh_run(name, "sudo systemctl restart tuxsec-rootd tuxsec-agent")


# --------------------------------------------------------------------------
# Subcommands
# --------------------------------------------------------------------------

def cmd_up(args: argparse.Namespace) -> None:
    for cmd, hint in [
        ("virt-install", "Install libvirt + virtinst (e.g. 'sudo dnf install virt-install libvirt' "
                          "or 'sudo apt install virtinst libvirt-daemon-system')"),
        ("virsh", "Install libvirt-client"),
        ("qemu-img", "Install qemu-img (package qemu-img / qemu-utils)"),
        ("rsync", "Install rsync"),
        ("ssh", "Install openssh-clients"),
        ("ssh-keygen", "Install openssh-clients"),
    ]:
        require_cmd(cmd, hint)

    for d in (IMAGES_DIR, DISKS_DIR, SEEDS_DIR):
        d.mkdir(parents=True, exist_ok=True)
    ensure_ssh_key()
    grant_qemu_access()

    download_base_image()
    ensure_network()

    for name in VMS:
        create_vm(name)

    for name in VMS:
        if not vm_running(name):
            virsh("start", name)
        wait_for_vm_ready(name)

    log("Deploying code and provisioning services (first run can take a few minutes)")
    for name in VMS:
        log(f"[{name}] rsyncing repository to {DEPLOY_PATH}")
        rsync_push(name)
        provision_vm(name)

    print()
    ok("Test environment is up")
    print()
    print(f"  Web UI:     http://{SERVER_IP}:{WEB_PORT}  (login: admin / admin)")
    print(f"  API server: http://{SERVER_IP}:{API_PORT}")
    print(f"  Server SSH: ssh -i {SSH_KEY} {SSH_USER}@{SERVER_IP}")
    print(f"  Clients:    {VMS['tuxsec-client1']['ip']}  {VMS['tuxsec-client2']['ip']}")
    print()
    print("  Quick access: ./testenv.py ssh tuxsec-server | tuxsec-client1 | tuxsec-client2")
    print("  After editing code:        ./testenv.py sync")
    print("  Register agents in the Web UI, then edit agent.yaml on each client and:")
    print("    ./testenv.py ssh tuxsec-client1 -- sudo systemctl restart tuxsec-agent")


def cmd_down(args: argparse.Namespace) -> None:
    require_cmd("virsh", "Install libvirt-client")

    if not args.purge:
        # Plain `down`: just power the VMs off. Keep domain definitions and
        # disks intact so a later `up` can simply restart them (no
        # re-provisioning, no re-downloading the base image).
        for name in VMS:
            if not vm_exists(name):
                warn(f"VM '{name}' does not exist, skipping")
                continue
            if vm_running(name):
                log(f"Shutting down VM '{name}'")
                virsh("shutdown", name, check=False)
            else:
                ok(f"VM '{name}' already stopped")

        deadline = time.time() + 60
        for name in VMS:
            while vm_exists(name) and vm_running(name) and time.time() < deadline:
                time.sleep(2)
            if vm_exists(name) and vm_running(name):
                warn(f"VM '{name}' didn't shut down cleanly in time, forcing power-off")
                virsh("destroy", name, check=False)
            elif vm_exists(name):
                ok(f"VM '{name}' is stopped")

        ok("VMs powered off. Definitions, disks, network, base image and SSH keys are all kept.")
        print("   Use './testenv.py up' to start them again (no reprovisioning needed), or")
        print("   './testenv.py down --purge' to fully wipe the VMs and start clean.")
        return

    # --purge: fully wipe the VMs, their disks/seed ISOs and the network, and
    # reset known_hosts (recreated VMs get fresh SSH host keys, so stale
    # entries would otherwise trigger a MITM warning on the next `up`).
    # The downloaded base image and our own SSH keypair are deliberately
    # kept - neither needs to change just because the VMs are being rebuilt.
    for name in VMS:
        if vm_exists(name):
            log(f"Destroying VM '{name}'")
            if vm_running(name):
                virsh("destroy", name, check=False)
            for extra in (["--nvram", "--remove-all-storage"], ["--nvram"], []):
                if virsh("undefine", name, *extra, check=False).returncode == 0:
                    break
            ok(f"VM '{name}' removed")
        else:
            warn(f"VM '{name}' does not exist, skipping")
        (DISKS_DIR / f"{name}.qcow2").unlink(missing_ok=True)
        (SEEDS_DIR / f"{name}-seed.iso").unlink(missing_ok=True)
        shutil.rmtree(SEEDS_DIR / name, ignore_errors=True)

    if virsh("net-info", NETWORK_NAME, check=False, capture=True).returncode == 0:
        log(f"Removing libvirt network '{NETWORK_NAME}'")
        virsh("net-destroy", NETWORK_NAME, check=False)
        virsh("net-undefine", NETWORK_NAME, check=False)

    if KNOWN_HOSTS.exists():
        log("Resetting known_hosts (recreated VMs will have new SSH host keys)")
        KNOWN_HOSTS.unlink()
    SSH_DIR.mkdir(parents=True, exist_ok=True)
    KNOWN_HOSTS.touch()

    ok("Purge complete. Base image and SSH keypair kept for a fast ./testenv.py up next time.")


def cmd_status(args: argparse.Namespace) -> None:
    require_cmd("virsh", "Install libvirt-client")
    print(f"{'NAME':<16} {'IP':<16} {'STATE':<12} {'SSH':<6} SERVICES")
    for name, vm in VMS.items():
        if not vm_exists(name):
            print(f"{name:<16} {vm['ip']:<16} {'not-created':<12} {'-':<6} -")
            continue
        state = virsh("domstate", name, check=False, capture=True).stdout.strip() or "unknown"
        ssh_ok = "down"
        services = "-"
        if state == "running" and ssh_test(name)[0]:
            ssh_ok = "up"
            units = "tuxsec-api tuxsec-web tuxsec-syncd" if vm["role"] == "server" else "tuxsec-rootd tuxsec-agent"
            res = ssh_run(name, f"systemctl is-active {units} 2>/dev/null | paste -sd, -", check=False)
            services = (res.stdout or "?").strip() if res.stdout else "?"
        print(f"{name:<16} {vm['ip']:<16} {state:<12} {ssh_ok:<6} {services}")
    print()
    print(f"Web UI:     http://{SERVER_IP}:{WEB_PORT}")
    print(f"API server: http://{SERVER_IP}:{API_PORT}")


def _snapshot_repo() -> dict[str, float]:
    ignore_dirs = {".git", ".venv", "__pycache__", "node_modules"}
    snap: dict[str, float] = {}
    for root, dirs, files in os.walk(REPO_ROOT):
        dirs[:] = [d for d in dirs if d not in ignore_dirs]
        if "testenv/.state" in root or f"{os.sep}.state" in root:
            continue
        for f in files:
            if f.endswith((".pyc", ".db")):
                continue
            path = os.path.join(root, f)
            try:
                snap[path] = os.path.getmtime(path)
            except OSError:
                pass
    return snap


def cmd_sync(args: argparse.Namespace) -> None:
    require_cmd("virsh", "Install libvirt-client")
    require_cmd("rsync", "Install rsync")
    require_ssh_key()
    targets = args.names or list(VMS)
    for name in targets:
        if name not in VMS:
            die(f"Unknown VM '{name}'. Valid names: {', '.join(VMS)}")

    def sync_once() -> None:
        for name in targets:
            if not vm_exists(name):
                die(f"VM '{name}' does not exist. Run './testenv.py up' first.")
            if not vm_running(name):
                die(f"VM '{name}' is not running (virsh start {name}).")
            log(f"[{name}] rsyncing repository...")
            rsync_push(name)
            if args.provision:
                provision_vm(name)
            else:
                restart_services(name)
            ok(f"[{name}] synced")

    sync_once()

    if args.watch:
        log(f"Watching {REPO_ROOT} for changes (Ctrl+C to stop)...")
        last = _snapshot_repo()
        try:
            while True:
                time.sleep(1.5)
                current = _snapshot_repo()
                if current != last:
                    last = current
                    sync_once()
        except KeyboardInterrupt:
            print()
            ok("Stopped watching")


def cmd_ssh(args: argparse.Namespace) -> None:
    if args.name not in VMS:
        die(f"Unknown VM '{args.name}'. Valid names: {', '.join(VMS)}")
    require_ssh_key()
    ip = VMS[args.name]["ip"]
    cmd = ["ssh", *ssh_opts(), f"{SSH_USER}@{ip}", *args.command]
    os.execvp("ssh", cmd)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="action", required=True)

    sub.add_parser("up", help="Create/start and provision all VMs").set_defaults(func=cmd_up)

    p_down = sub.add_parser("down", help="Power off the VMs (use --purge to fully wipe and rebuild)")
    p_down.add_argument("--purge", action="store_true",
                         help="Fully undefine the VMs, remove their disks/seed ISOs and the network, "
                              "and reset known_hosts. Keeps the downloaded base image and SSH keypair.")
    p_down.set_defaults(func=cmd_down)

    sub.add_parser("status", help="Show VM state, SSH reachability and service status").set_defaults(func=cmd_status)

    p_sync = sub.add_parser("sync", help="Push local code changes to the VM(s) and restart services")
    p_sync.add_argument("names", nargs="*", help=f"VM(s) to sync (default: all - {', '.join(VMS)})")
    p_sync.add_argument("--provision", action="store_true", help="Re-run full provisioning instead of just restarting services")
    p_sync.add_argument("--watch", action="store_true", help="Keep syncing automatically whenever a local file changes")
    p_sync.set_defaults(func=cmd_sync)

    p_ssh = sub.add_parser("ssh", help="SSH into a VM, or run a command on it")
    p_ssh.add_argument("name", choices=list(VMS))
    p_ssh.add_argument("command", nargs=argparse.REMAINDER, help="Optional: -- <command to run remotely>")
    p_ssh.set_defaults(func=cmd_ssh)

    args = parser.parse_args()
    if getattr(args, "command", None) and args.command and args.command[0] == "--":
        args.command = args.command[1:]
    args.func(args)


if __name__ == "__main__":
    main()
