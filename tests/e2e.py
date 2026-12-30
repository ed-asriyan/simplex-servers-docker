#!/usr/bin/env python3
"""End-to-end test of a deployment compose file.

Brings up <server>/<compose file> together with tests/compose.ci*.yml (Pebble
instead of Let's Encrypt, Yggdrasil peering with the test host), reads the
SIMPLEX_ADDRESS lines printed by the `addresses` service and, in parallel:

  * runs `/_server test 1 <address>` in the SimpleX Chat CLI for every
    smp/xftp address (and, for SMP, every published port);
  * opens every `info` address in headless Chromium and checks the page.

For SMP it then changes .env, applies it with `docker compose up -d` and checks
access to the /admin page of every `info` address: with a password only, and
with a password and a page token (see ADMIN_STAGES).

For the chat relay (clearnet only) a local SMP server replaces both Pebble and
the preset SMP servers (tests/compose.ci.relay.yml), and the checks are:

  * `/_relay test 1 <address>` in the SimpleX Chat CLI;
  * a channel created via the relay delivers a message to a subscriber;
  * after RELAY_NAME and RELAY_SMP_SERVERS are changed in .env, the relay has the
    new name, the same address, still delivers messages in the same channel, and
    creates queues for a new channel on the new SMP server;
  * after RELAY_SMP_SERVERS is removed, the relay keeps the same servers.

Requirements on the host: docker compose, simplex-chat CLI, Python Playwright
with Chromium (except for the relay), the server domain resolving to 127.0.0.1
(see --addr), and for the Yggdrasil variant: yggdrasil binary, root (or passwordless sudo) and IPv6.

Usage:
  tests/e2e.py --server smp --variant clearnet
  tests/e2e.py --server xftp --variant yggdrasil --artifacts out/
  tests/e2e.py --server relay --variant clearnet
"""

from __future__ import annotations

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
TESTS = REPO / "tests"
# Single source of truth for the Pebble version (kept up to date by Dependabot).
PEBBLE_IMAGE = re.search(r"^\s*image:\s*(\S*/pebble:\S+)", (TESTS / "compose.ci.yml").read_text(), re.M)[1]
COMPOSE_FILES = {
    "clearnet": "docker-compose.yml",
    "yggdrasil": "docker-compose.clearnet-yggdrasil.yml",
}
YGG_LISTEN_PORT = 12345
# Port a client uses when the address has none.
DEFAULT_PORTS = {"smp": "5223", "xftp": "443"}
ADDRESS_RE = re.compile(r"^SIMPLEX_ADDRESS (\S+) (\S+) (\S+)$")
ADMIN_PASSWORD = "e2e-admin-password"
ADMIN_TOKEN = "e2e-admin-page-token"
# .env settings of the SMP /admin page -> queries to open it with and whether it must open (or be a 404).
ADMIN_STAGES = [
    ("password", {"SMP_CFG__WEB__admin_password": ADMIN_PASSWORD}, [("", True)]),
    (
        "password-and-token",
        {"SMP_CFG__WEB__admin_password": ADMIN_PASSWORD, "SMP_CFG__WEB__admin_page_token": ADMIN_TOKEN},
        [("", False), ("?token=wrong-admin-page-token", False), (f"?token={ADMIN_TOKEN}", True)],
    ),
]
RELAY_NAMES = ["E2E Relay", "Renamed E2E Relay"]
# The second SMP server of the relay test, see compose.ci.relay.yml.
SMP2_HOST = "smp2.test"
SMP2_PORT = 5224
SERVER_URI_RE = re.compile(r"^(?P<proto>smp|xftp)://(?P<fp>[^@]+)@(?P<host>\[[^\]]+\]|[^:]+)(?::(?P<port>\d+))?$")


def log(msg: str) -> None:
    print(msg, flush=True)


def run(cmd: list[str], **kw) -> subprocess.CompletedProcess:
    kw.setdefault("check", True)
    kw.setdefault("text", True)
    return subprocess.run(cmd, **kw)


def as_root(cmd: list[str]) -> list[str]:
    return cmd if os.geteuid() == 0 else ["sudo", "-n", *cmd]


@dataclass(frozen=True)
class Address:
    network: str
    kind: str
    value: str


@dataclass
class Result:
    name: str
    ok: bool
    detail: str


class Deployment:
    def __init__(self, server: str, variant: str, addr: str, workdir: Path, artifacts: Path):
        self.server = server
        self.variant = variant
        self.addr = addr
        self.workdir = workdir
        self.artifacts = artifacts
        self.project = f"e2e-{server}-{variant}"
        self.compose_file = COMPOSE_FILES[variant]
        self.env = dict(os.environ)
        self.ygg_client: subprocess.Popen | None = None

    # --- setup -----------------------------------------------------------

    def compose(self, *args: str, **kw) -> subprocess.CompletedProcess:
        override = "compose.ci.relay.yml" if self.server == "relay" else "compose.ci.yml"
        files = ["-f", str(self.workdir / self.compose_file), "-f", str(TESTS / override)]
        if self.variant == "yggdrasil":
            files += ["-f", str(TESTS / "compose.ci.yggdrasil.yml")]
        return run(["docker", "compose", "-p", self.project, *files, *args], env=self.env, **kw)

    def prepare(self) -> None:
        src = REPO / self.server
        self.workdir.mkdir(parents=True, exist_ok=True)
        shutil.copy(src / self.compose_file, self.workdir / self.compose_file)

        if self.server == "relay":
            shutil.copy(src / ".env", self.workdir / ".env")
            self.env["E2E_SMP_ADDR"] = self.addr
            self.set_env({"RELAY_NAME": RELAY_NAMES[0]})
            self.set_env({"RELAY_SMP_SERVERS": self.start_smp_server("smp-server", self.addr)})
            return

        overrides = {
            f"{self.server.upper()}_ADDR": self.addr,
            "ACME_CA": "https://pebble:14000/dir",
        }
        if self.variant == "yggdrasil":
            overrides["YGG_PRIV_KEY"] = ygg_genconf()["PrivateKey"]
            overrides["YGG_PEERS"] = f"tcp://host.docker.internal:{YGG_LISTEN_PORT}"
        shutil.copy(src / ".env", self.workdir / ".env")
        self.set_env(overrides)

        # Caddy must trust Pebble's HTTPS endpoint: take Pebble's root from its image.
        ca = self.workdir / "pebble.minica.pem"
        run(["docker", "pull", "-q", PEBBLE_IMAGE], stdout=subprocess.DEVNULL)
        cid = run(["docker", "create", PEBBLE_IMAGE], capture_output=True).stdout.strip()
        try:
            run(["docker", "cp", f"{cid}:/test/certs/pebble.minica.pem", str(ca)])
        finally:
            run(["docker", "rm", cid], stdout=subprocess.DEVNULL)
        self.env["PEBBLE_ROOT_CA"] = str(ca)

    def start_smp_server(self, service: str, host: str, timeout: int = 60) -> str:
        """Start a local SMP server of the relay test and return its address."""
        self.compose("up", "-d", "--quiet-pull", service)
        deadline = time.monotonic() + timeout
        while True:
            p = self.compose("exec", "-T", service, "cat", "/etc/opt/simplex/fingerprint",
                             check=False, capture_output=True)
            if p.returncode == 0 and p.stdout.strip():
                return f"smp://{p.stdout.strip()}@{host}"
            if time.monotonic() > deadline:
                raise RuntimeError(f"SMP server did not start: {p.stderr.strip()}")
            time.sleep(1)

    def set_env(self, overrides: dict[str, str]) -> None:
        path = self.workdir / ".env"
        lines = [line for line in path.read_text().splitlines() if line.split("=", 1)[0].strip() not in overrides]
        lines += [f"{k}={v}" for k, v in overrides.items()]
        path.write_text("\n".join(lines) + "\n")

    def read_env(self) -> dict[str, str]:
        return dict(line.split("=", 1) for line in (self.workdir / ".env").read_text().splitlines()
                    if "=" in line and not line.lstrip().startswith("#"))

    def start_ygg_client(self) -> None:
        conf = ygg_genconf()
        conf.update(
            Listen=[f"tcp://0.0.0.0:{YGG_LISTEN_PORT}"],
            Peers=[],
            MulticastInterfaces=[],
            AdminListen="none",
            IfName="ygg-e2e",
        )
        path = self.workdir / "yggdrasil-client.json"
        path.write_text(json.dumps(conf))
        log_file = open(self.artifacts / "yggdrasil-client.log", "w")
        self.ygg_client = subprocess.Popen(
            as_root(["yggdrasil", "-useconffile", str(path)]), stdout=log_file, stderr=subprocess.STDOUT
        )
        address = run(["yggdrasil", "-useconffile", str(path), "-address"], capture_output=True).stdout.strip()
        log(f"Yggdrasil test node: {address}, listening on :{YGG_LISTEN_PORT}")

    def up(self) -> None:
        log(f"Starting {self.server}/{self.compose_file} (project {self.project})")
        self.compose("up", "-d", "--quiet-pull")

    def wait_addresses(self, timeout: int = 300) -> list[Address]:
        log("Waiting for the addresses service")
        cid = self.compose("ps", "-a", "-q", "addresses", capture_output=True).stdout.strip()
        code = run(["docker", "wait", cid], capture_output=True, timeout=timeout).stdout.strip()
        if code != "0":
            raise RuntimeError(f"addresses service exited with code {code}")

        logs = self.compose("logs", "--no-log-prefix", "--no-color", "addresses", capture_output=True).stdout
        from_logs = [line for line in logs.splitlines() if line.startswith("SIMPLEX_ADDRESS ")]
        from_file = (self.workdir / "addresses.txt").read_text().splitlines()
        if from_logs != from_file:
            raise RuntimeError(f"addresses.txt differs from logs:\n{from_file}\n{from_logs}")

        addresses = []
        for line in from_file:
            m = ADDRESS_RE.match(line)
            if not m:
                raise RuntimeError(f"malformed address line: {line!r}")
            addresses.append(Address(*m.groups()))
        for a in addresses:
            log(f"  {a.network:9} {a.kind:4} {a.value}")

        networks = ["clearnet"] + (["yggdrasil"] if self.variant == "yggdrasil" else [])
        expected = {(n, k) for n in networks for k in ((self.server,) if self.server == "relay" else (self.server, "info"))}
        got = {(a.network, a.kind) for a in addresses}
        if got != expected or len(addresses) != len(expected):
            raise RuntimeError(f"expected addresses {sorted(expected)}, got {sorted(got)}")
        return addresses

    def dump_logs(self, stage: str = "") -> None:
        suffix = f"-{stage}".replace(" ", "-") if stage else ""
        out = self.compose("logs", "--no-color", "--timestamps", check=False, capture_output=True)
        (self.artifacts / f"compose{suffix}.log").write_text(out.stdout + out.stderr)
        ps = self.compose("ps", "-a", check=False, capture_output=True)
        (self.artifacts / f"compose-ps{suffix}.txt").write_text(ps.stdout + ps.stderr)

    def down(self) -> None:
        self.compose("down", "-v", "--remove-orphans", check=False, capture_output=True)
        if self.ygg_client:
            run(as_root(["kill", str(self.ygg_client.pid)]), check=False)
            try:
                self.ygg_client.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass


def ygg_genconf() -> dict:
    return json.loads(run(["yggdrasil", "-genconf", "-json"], capture_output=True).stdout)


def server_variants(uri: str, published_ports: list[str]) -> list[str]:
    """The address as printed, plus an explicit-port variant for every other published port."""
    m = SERVER_URI_RE.match(uri)
    if not m:
        raise RuntimeError(f"malformed server address: {uri!r}")
    port = m["port"] or DEFAULT_PORTS[m["proto"]]
    uris = [uri]
    for other in published_ports:
        if other != port:
            uris.append(f"{m['proto']}://{m['fp']}@{m['host']}:{other}")
    return uris


def check_server(cli: str, uri: str, dbdir: Path, deadline: float) -> Result:
    """`/_server test 1 <uri>` in the SimpleX Chat CLI, retried until it passes or the deadline."""
    name = f"server test {uri}"
    db = dbdir / re.sub(r"[^A-Za-z0-9]+", "_", uri)[-80:]
    db.mkdir(parents=True, exist_ok=True)
    last = ""
    attempt = 0
    while True:
        attempt += 1
        p = run(
            [cli, "-d", str(db / "chat"), "--user-display-name", "e2e", "-e", f"/_server test 1 {uri}", "-t", "1"],
            check=False, capture_output=True, timeout=180,
        )
        out = (p.stdout + p.stderr).strip()
        lines = [line for line in out.splitlines() if "server test" in line]
        last = lines[-1] if lines else out[-500:]
        if re.search(r"\b(SMP|XFTP) server test passed\b", out):
            return Result(name, True, f"{last} (attempt {attempt})")
        if time.monotonic() > deadline:
            return Result(name, False, last)
        time.sleep(5)


class ChatClient:
    """A SimpleX Chat CLI profile that uses only the given SMP server."""

    def __init__(self, cli: str, name: str, smp: str, dbdir: Path, deadline: float):
        self.cli, self.name, self.smp, self.deadline = cli, name, smp, deadline
        self.db = dbdir / name
        dbdir.mkdir(parents=True, exist_ok=True)

    def run(self, command: str, wait: int = 0) -> str:
        """Run a command and stay online for `wait` seconds after it."""
        p = run(
            [self.cli, "-d", str(self.db), "--user-display-name", self.name, "-s", self.smp,
             "-e", command, "-t", str(wait), "--execute-log", "all"],
            check=False, capture_output=True, timeout=180,
        )
        return (p.stdout + p.stderr).strip()

    def run_until(self, command: str, pattern: str, wait: int = 0) -> re.Match:
        """Repeat a command until its output matches the pattern, or fail at the deadline."""
        while True:
            out = self.run(command, wait)
            m = re.search(pattern, out, re.M)
            if m:
                return m
            if time.monotonic() > self.deadline:
                raise RuntimeError(f"{self.name}: {command!r}: no {pattern!r} in output: {out[-500:]}")
            time.sleep(1)


class RelayCheck:
    """An owner with channels that use the relay, and a subscriber of these channels."""

    def __init__(self, cli: str, address: str, smp: str, dbdir: Path, deadline: float):
        self.address = address
        self.channels = 0
        self.owner = ChatClient(cli, "owner", smp, dbdir, deadline)
        self.subscriber = ChatClient(cli, "subscriber", smp, dbdir, deadline)

    def set_deadline(self, deadline: float) -> None:
        self.owner.deadline = self.subscriber.deadline = deadline

    def check(self, name: str, func, *args) -> Result:
        try:
            return Result(name, True, func(*args))
        except Exception as e:  # noqa: BLE001 - report any client error
            return Result(name, False, f"{type(e).__name__}: {e}")

    def test_relay(self, relay_name: str) -> str:
        return self.owner.run_until(
            f"/_relay test 1 {self.address}", rf"^relay test passed, profile: '{re.escape(relay_name)}'$"
        )[0]

    def create_channel(self) -> str:
        self.channels += 1
        channel = f"#e2e{self.channels}"
        self.owner.run_until(f"/relays name=e2e {self.address}", r"^ok$")
        # The CLI does not print relay IDs.
        with sqlite3.connect(f"{self.owner.db}_chat.db") as db:
            relay_id = db.execute("SELECT chat_relay_id FROM chat_relays WHERE address LIKE ?",
                                  (f"%{self.address.split('#')[1].split('?')[0]}%",)).fetchone()[0]
        self.owner.run_until(f"/public group relays={relay_id} {channel}", rf"^group {channel} is created", wait=2)
        self.owner.run_until(f"/_get relays #{self.channels}", r"relay id \d+: (accepted|active)", wait=2)
        link = self.owner.run_until(f"/show link {channel}", r"^https://\S+$")[0]
        self.subscriber.run_until(f"/c {link}", rf"^{channel}: connection started", wait=2)
        self.subscriber.run_until(f"/tail {channel} 10", r"connected$", wait=2)
        return link

    def deliver(self, text: str, channel: str = "#e2e1") -> str:
        self.owner.run_until(f"{channel} {text}", rf"{channel} {re.escape(text)}$", wait=2)
        return self.subscriber.run_until(
            f"/tail {channel} 10", rf"^.*{channel}> {re.escape(text)}.*$", wait=2
        )[0].strip()


def check_relay(dep: Deployment, cli: str, addresses: list[Address], timeout: int) -> list[Result]:
    address = addresses[0].value
    smp = dep.read_env()["RELAY_SMP_SERVERS"]
    relay = RelayCheck(cli, address, smp, dep.workdir / "cli", time.monotonic() + timeout)
    results = [
        relay.check(f"relay test {address}", relay.test_relay, RELAY_NAMES[0]),
        relay.check("create and join a channel", relay.create_channel),
        relay.check("deliver a message", relay.deliver, "message 1"),
    ]

    def apply_env(stage: str, settings: dict[str, str]) -> None:
        dep.dump_logs(f"before-{stage}")  # changed .env recreates the containers, with their logs
        dep.set_env(settings)
        dep.up()
        same = dep.wait_addresses() == addresses
        results.append(Result(f"{stage}: same address", same, address if same else "address changed"))
        relay.set_deadline(time.monotonic() + timeout)

    def smp2_queues() -> int:
        # Clients use only the first server, so all queues on the second one are created by the relay.
        log = "/var/opt/simplex/smp-server-store.log"
        out = dep.compose("exec", "-T", "smp-server-2", "cat", log, capture_output=True).stdout
        return sum(line.startswith("CREATE ") for line in out.splitlines())

    def check_new_queues() -> str:
        before = smp2_queues()
        relay.create_channel()
        relay.deliver("message in a new channel", "#e2e2")
        after = smp2_queues()
        if after <= before:
            raise RuntimeError(f"queues on {SMP2_HOST}: {before} before the new channel, {after} after it")
        return f"{before} -> {after} queues on {SMP2_HOST}"

    def check_same_servers() -> str:
        out = dep.compose("exec", "-T", "relay", "simplex-chat", "-d", "/var/opt/simplex-relay/relay",
                          "-t", "0", "-e", "/smp", capture_output=True).stdout
        servers = [line.strip() for line in out.splitlines() if line.strip().startswith("smp://")]
        enabled = [line for line in servers if not line.endswith("disabled)")]
        if enabled != [smp2]:
            raise RuntimeError(f"expected {[smp2]}, got {enabled}")
        return smp2

    smp2 = f"{dep.start_smp_server('smp-server-2', SMP2_HOST)}:{SMP2_PORT}"
    stage = "new name and SMP server"
    apply_env(stage, {"RELAY_NAME": RELAY_NAMES[1], "RELAY_SMP_SERVERS": smp2})
    results += [
        relay.check(f"{stage}: relay test", relay.test_relay, RELAY_NAMES[1]),
        relay.check(f"{stage}: deliver a message in the old channel", relay.deliver, "message 2"),
        relay.check(f"{stage}: new channel uses the new server", check_new_queues),
    ]

    stage = "no SMP servers"
    apply_env(stage, {"RELAY_SMP_SERVERS": ""})
    results += [
        relay.check(f"{stage}: relay test", relay.test_relay, RELAY_NAMES[1]),
        relay.check(f"{stage}: deliver a message in the old channel", relay.deliver, "message 3"),
        # The last one: this CLI takes over the subscriptions of the running relay.
        relay.check(f"{stage}: same servers", check_same_servers),
    ]
    return results


def check_info_page(url: str, marker: str, shots: Path, deadline: float) -> Result:
    """Open the information page in headless Chromium; it must show `marker` (the source code link)."""
    from playwright.sync_api import sync_playwright

    name = f"info page {url}"
    shot = shots / (re.sub(r"[^A-Za-z0-9]+", "_", url).strip("_") + ".png")
    last = ""
    with sync_playwright() as pw:
        # Connect directly even if the environment sets an HTTP(S) proxy.
        browser = pw.chromium.launch(args=["--no-proxy-server"])
        try:
            # Pebble certificates are not publicly trusted.
            page = browser.new_page(ignore_https_errors=True)
            while True:
                try:
                    resp = page.goto(url, wait_until="load", timeout=30_000)
                    status = resp.status if resp else None
                    text = page.inner_text("body")
                    page.screenshot(path=str(shot), full_page=True)
                    if status == 200 and marker in page.content():
                        title = page.title()
                        return Result(name, True, f"HTTP {status}, title {title!r}, {len(text)} chars")
                    last = f"HTTP {status}, {marker!r} not found on the page"
                except Exception as e:  # noqa: BLE001 - report any navigation error
                    last = str(e).splitlines()[0]
                if time.monotonic() > deadline:
                    return Result(name, False, last)
                time.sleep(5)
        finally:
            browser.close()


def check_admin_page(url: str, stage: str, opens: bool, shots: Path, deadline: float) -> Result:
    """Open the SMP /admin page in headless Chromium: it must accept the password, or be a 404 if not `opens`."""
    from playwright.sync_api import sync_playwright

    name = f"admin page {url} ({stage}, must {'open' if opens else 'be 404'})"
    shot = shots / (re.sub(r"[^A-Za-z0-9]+", "_", f"{stage}_{url}").strip("_") + ".png")
    last = ""
    with sync_playwright() as pw:
        browser = pw.chromium.launch(args=["--no-proxy-server"])
        try:
            while True:
                # A new page has its own session storage, so every attempt starts logged out.
                page = browser.new_page(ignore_https_errors=True)
                try:
                    resp = page.goto(url, wait_until="load", timeout=30_000)
                    status = resp.status if resp else None
                    if status == 200 and opens:
                        page.locator("#admin input[type=password]").fill(ADMIN_PASSWORD, timeout=10_000)
                        page.get_by_role("button", name="Log in").click()
                        page.get_by_role("button", name="Log out").wait_for(timeout=10_000)
                        page.screenshot(path=str(shot), full_page=True)
                        return Result(name, True, f"HTTP {status}, logged in")
                    page.screenshot(path=str(shot), full_page=True)
                    if status == 404 and not opens:
                        return Result(name, True, f"HTTP {status}")
                    last = f"HTTP {status}"
                except Exception as e:  # noqa: BLE001 - report any navigation error
                    last = str(e).splitlines()[0]
                finally:
                    page.close()
                if time.monotonic() > deadline:
                    return Result(name, False, last)
                time.sleep(5)
        finally:
            browser.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--server", choices=["smp", "xftp", "relay"], required=True)
    ap.add_argument("--variant", choices=sorted(COMPOSE_FILES), required=True)
    ap.add_argument("--addr", help="server domain, must resolve to 127.0.0.1 "
                    "(default: <server>.test; for the relay, the domain of its local SMP server: smp.test)")
    ap.add_argument("--cli", default=os.environ.get("SIMPLEX_CHAT_CLI", "simplex-chat"), help="simplex-chat CLI binary")
    ap.add_argument("--workdir", type=Path, help="deployment directory (default: temporary)")
    ap.add_argument("--artifacts", type=Path, help="logs and screenshots (default: <workdir>/artifacts)")
    ap.add_argument("--timeout", type=int, default=180, help="seconds for every check to pass")
    ap.add_argument("--keep", action="store_true", help="do not tear the deployment down")
    args = ap.parse_args()

    if not (REPO / args.server / COMPOSE_FILES[args.variant]).exists():
        ap.error(f"{args.server} has no {args.variant} variant")

    addr = args.addr or ("smp.test" if args.server == "relay" else f"{args.server}.test")
    workdir = args.workdir or Path(tempfile.mkdtemp(prefix=f"e2e-{args.server}-{args.variant}-"))
    artifacts = args.artifacts or workdir / "artifacts"
    artifacts.mkdir(parents=True, exist_ok=True)

    try:
        resolved = socket.gethostbyname(addr)
    except OSError:
        resolved = None
    if resolved != "127.0.0.1":
        log(f"{addr} must resolve to 127.0.0.1 (got {resolved}); add it to /etc/hosts")
        return 2
    if not shutil.which(args.cli):
        log(f"simplex-chat CLI not found: {args.cli}")
        return 2

    dep = Deployment(args.server, args.variant, addr, workdir, artifacts)
    results: list[Result] = []
    try:
        dep.prepare()
        if args.variant == "yggdrasil":
            dep.start_ygg_client()
        dep.up()
        addresses = dep.wait_addresses()

        if args.server == "relay":
            results = check_relay(dep, args.cli, addresses, args.timeout)
        else:
            env = dep.read_env()
            ports = [env["SMP_PORT_TRANSPORT"], env["SMP_PORT_HTTPS"]] if args.server == "smp" else [env["XFTP_PORT_HTTPS"]]
            marker = env[f"{args.server.upper()}_CFG__INFORMATION__source_code"]

            deadline = time.monotonic() + args.timeout
            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                futures = []
                for a in addresses:
                    if a.kind == args.server:
                        for uri in server_variants(a.value, ports):
                            futures.append(pool.submit(check_server, args.cli, uri, workdir / "cli", deadline))
                    elif a.kind == "info":
                        futures.append(pool.submit(check_info_page, a.value, marker, artifacts, deadline))
                results = [f.result() for f in futures]

        if args.server == "smp":
            stage = "default"
            for next_stage, settings, checks in ADMIN_STAGES:
                dep.dump_logs(stage)  # changed .env recreates the containers, with their logs
                stage = next_stage
                dep.set_env(settings)
                dep.up()
                deadline = time.monotonic() + args.timeout
                with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
                    futures = [
                        pool.submit(check_admin_page, f"{a.value}admin{query}", stage, opens, artifacts, deadline)
                        for a in addresses if a.kind == "info"
                        for query, opens in checks
                    ]
                    results += [f.result() for f in futures]
    except Exception as e:  # noqa: BLE001 - any setup failure fails the run
        results.append(Result("setup", False, f"{type(e).__name__}: {e}"))
    finally:
        dep.dump_logs()
        if not args.keep:
            dep.down()

    log("")
    for r in results:
        log(f"{'PASS' if r.ok else 'FAIL'}  {r.name}: {r.detail}")
    ok = bool(results) and all(r.ok for r in results)
    log(f"\n{'OK' if ok else 'FAILED'}: {sum(r.ok for r in results)}/{len(results)} checks passed; artifacts in {artifacts}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
