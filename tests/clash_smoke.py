"""Test the pinned Mihomo binary and FlClash's bundled Linux Concord cores."""
import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from copy import deepcopy
import gzip
import hashlib
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import platform
import re
import shutil
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import uuid

import yaml

from tls_ingress import ingress
from xhttp_smoke import Echo, server_image, transfer


def unpack(asset, directory, cache):
    url = asset["url"]
    archive = cache / url.rsplit("/", 1)[1]
    if not archive.exists():
        subprocess.run(["curl", "--fail", "--silent", "--show-error", "--location",
                        "--proto", "=https", "--proto-redir", "=https", "--retry", "3",
                        "--max-time", "120", url, "-o", archive], check=True)
    with archive.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != asset["sha256"]:
            raise RuntimeError(f"SHA-256 mismatch: {archive.name}")
    binary = directory / "core"
    if archive.suffix == ".gz":
        with gzip.open(archive) as src, binary.open("wb") as dst:
            shutil.copyfileobj(src, dst)
        args = ["-f"]
    elif archive.suffix == ".deb":
        package = directory / "package"
        # Extract, never install or execute the package's maintainer scripts.
        subprocess.run(["dpkg-deb", "-x", archive, package], check=True)
        core, = [p for p in package.rglob("FlClashCore") if p.is_file() and not p.is_symlink()]
        shutil.copyfile(core, binary)
        args = ["run", "-c"]
    else:
        raise ValueError(archive.name)
    binary.chmod(0o700)
    print(f"Verified {archive.name}  sha256={asset['sha256']}", flush=True)
    return [binary, *args]


def client_profile(node, directory, user_id, tls_port, socks_port, long):
    proxy = deepcopy(node)
    der = ssl.PEM_cert_to_DER_cert((directory / "cert.pem").read_text())
    proxy.update(server="127.0.0.1", port=tls_port, uuid=user_id,
                 fingerprint=hashlib.sha256(der).hexdigest())
    if long:
        proxy["xhttp-opts"]["sc-max-each-post-bytes"] = "4096"
    return {
        "mixed-port": socks_port, "bind-address": "127.0.0.1", "allow-lan": False,
        "mode": "rule", "log-level": "info", "dns": {"enable": False},
        "geo-auto-update": False, "proxies": [proxy], "rules": ["MATCH," + proxy["name"]],
    }


@contextmanager
def client_proxy(command, directory, user_id, node, *, delay_ms, long=False):
    home = directory / "home"
    home.mkdir()
    profile = directory / "profile.yaml"
    log = directory / "client.log"
    with ingress(directory, node["servername"], h1_origin=True, delay_ms=delay_ms) as port:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            socks_port = sock.getsockname()[1]
        cfg = client_profile(node, directory, user_id, port, socks_port, long)
        profile.write_text(yaml.safe_dump(cfg, sort_keys=False))
        # Keep runner credentials out of third-party client processes.
        env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"}
        with log.open("wb") as output, subprocess.Popen(
                [*command, profile, "-d", home], cwd=directory, env=env,
                stdout=output, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL) as proc:
            try:
                for _ in range(150):
                    if proc.poll() is not None:
                        raise RuntimeError(f"client exited with {proc.returncode}")
                    try:
                        with socket.create_connection(("127.0.0.1", socks_port), timeout=.2):
                            break
                    except OSError:
                        time.sleep(.1)
                else:
                    raise RuntimeError("local proxy did not start")
                yield socks_port
                if proc.poll() is not None:
                    raise RuntimeError(f"client exited with {proc.returncode}")
            except Exception:
                print(directory.name, log.read_text(errors="replace")[-3000:], flush=True)
                raise
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()


def test_client(name, asset, root, cache, origin_port, user_id, node, long):
    directory = root / name
    directory.mkdir()
    command = unpack(asset, directory, cache)
    with client_proxy(command, directory, user_id, node,
                      delay_ms=100 if long else 0, long=long) as socks_port:
        start = time.monotonic()
        # Some packet-up clients wait for every delayed POST response.
        size = transfer(directory, socks_port, origin_port, long, long_timeout=600)
        elapsed = time.monotonic() - start
    stats = json.loads((directory / "bridge.json").read_text())
    # A direct connection to the local echo server could otherwise pass integrity checks.
    if not stats["gets"] or stats["bytes"] < size or stats["posts"] < (size // 4096 if long else 1):
        raise RuntimeError(f"incomplete XHTTP traffic: {stats}")
    print(f"PASS {name} {size} bytes in {elapsed:.1f}s ({size / 1024 / elapsed:.1f} KiB/s) "
          f"GET={stats['gets']} POST={stats['posts']} via_h2={stats['bytes']}", flush=True)


def client_settings():
    clients = json.loads(Path(__file__).with_name("clients.lock.json").read_text())
    arch = {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()]
    examples = re.findall(r"^```yaml\n(.*?)\n```$", Path("README.md").read_text(), re.M | re.S)
    node, = [p for p in yaml.safe_load(examples[0]) if p["name"] == "Cloudflare-Tunnel"]
    return clients, arch, node


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    parser.add_argument("--long", action="store_true")
    parser.add_argument("--cache", type=Path, help="Directory for verified release archives")
    args = parser.parse_args()
    clients, arch, node = client_settings()
    with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Echo) as origin:
        root = Path(tmp).resolve()
        cache = args.cache or root
        cache.mkdir(parents=True, exist_ok=True)
        user_id = str(uuid.uuid4())
        threading.Thread(target=origin.serve_forever, daemon=True).start()
        try:
            with server_image(args.image, root, origin.server_port, user_id), \
                    ThreadPoolExecutor(max_workers=len(clients)) as pool:
                jobs = {pool.submit(test_client, name, assets[arch], root, cache, origin.server_port,
                                    user_id, node, args.long): name for name, assets in clients.items()}
                failures = []
                for job in as_completed(jobs):
                    if job.exception():
                        failures.append(jobs[job])
                        print(f"FAIL {jobs[job]}: {job.exception()}", flush=True)
                if failures:
                    raise RuntimeError(f"Failed clients: {', '.join(failures)}")
        finally:
            origin.shutdown()


if __name__ == "__main__":
    main()
