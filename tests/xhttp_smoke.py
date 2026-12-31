"""Run on Linux with Docker, curl, OpenSSL, and the image supplied on the command line."""

import argparse
from contextlib import contextmanager
import hashlib
import json
import os
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import re
import socket
import subprocess
import tempfile
import threading
import time
import uuid

from tls_ingress import ingress


class Echo(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        if self.path == "/digest":
            body = hashlib.sha256(body).digest()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


@contextmanager
def server_image(image, directory, origin_port, user_id, *mounts):
    server = json.loads(Path("config.json").read_text())
    server["inbounds"][0]["listen"] = "127.0.0.1"
    # Both the router and Freedom block private destinations for VLESS.
    # Allow only the echo service in the temporary test configuration.
    echo_target = {"network": "tcp", "ip": ["127.0.0.1/32"], "port": str(origin_port)}
    server["routing"]["rules"].insert(0, {
        "type": "field", **echo_target, "outboundTag": "direct",
    })
    direct = next(out for out in server["outbounds"] if out["tag"] == "direct")
    direct.setdefault("settings", {}).setdefault("firewall", []).insert(0, {
        "action": "allow", **echo_target,
    })
    server_file = directory / "server.json"
    server_file.write_text(json.dumps(server))
    # These synthetic bind mounts must be readable even under a restrictive host umask.
    server_file.chmod(0o644)

    container = docker("run", "-d", "--network", "host", "-e", f"WEBJS_UUID={user_id}",
                       "-v", f"{server_file}:/etc/paray/config.json:ro",
                       *mounts, image)
    try:
        for _ in range(30):
            if subprocess.run(["docker", "exec", container, "healthcheck"],
                              stderr=subprocess.DEVNULL).returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("Xray did not become healthy")

        uid = docker("exec", container, "id", "-u")
        if uid == "0":
            raise RuntimeError("Server must run as a non-root user")
        for service in ("cloudflared", "komari"):
            state = docker("exec", container, "s6-svstat", "-o", "up,wantedup",
                           f"/tmp/paray-{uid}/service/{service}")
            if state != "false false":
                raise RuntimeError(f"{service} should be down with restart disabled: {state}")

        yield container
        status = docker("exec", container, "paray-status")
        if "xray_exits=0" not in status or "peak_rss_kib=" not in status:
            raise RuntimeError(status)
        print(status, flush=True)
    except Exception:
        subprocess.run(["docker", "logs", container])
        subprocess.run(["docker", "exec", container, "paray-status"])
        raise
    finally:
        docker("rm", "-f", container)


def transfer(directory, socks_port, origin_port, long, long_timeout=180):
    payload = os.urandom((10 if long else 2) * 1024 * 1024)
    path = "digest" if long else "echo"
    expected = hashlib.sha256(payload).digest() if long else payload
    limits = ["--max-time", str(long_timeout), "--limit-rate", "100K"] if long else ["--max-time", "30"]
    upload = directory / "upload.bin"
    upload.write_bytes(payload)
    response = subprocess.check_output([
        "curl", "--silent", "--show-error", "--fail", *limits,
        "--retry", "5", "--retry-delay", "1", "--retry-connrefused", "--retry-max-time", "10",
        "--noproxy", "", "--proxy", f"socks5h://127.0.0.1:{socks_port}",
        "--header", "Expect:", "--data-binary", f"@{upload}",
        f"http://127.0.0.1:{origin_port}/{path}",
    ])
    if response != expected:
        raise RuntimeError("XHTTP payload verification failed")
    return len(payload)


def test_image(image, directory, origin_port, client, tls_port, args):
    user_id = str(uuid.uuid4())
    outbound = client["outbounds"][0]
    outbound["streamSettings"]["tlsSettings"]["useSystemCA"] = True
    if args.long:
        # Exercise repeated XMUX rotation regardless of curl's write size.
        # 10 MiB / 4 KiB = at least 2560 POSTs. Only the test client changes.
        outbound["streamSettings"]["xhttpSettings"]["scMaxEachPostBytes"] = 4096
    outbound["settings"].update(address="127.0.0.1", port=tls_port, id=user_id, encryption="none")
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        socks_port = sock.getsockname()[1]
    client["inbounds"] = [{"listen": "127.0.0.1", "port": socks_port, "protocol": "socks"}]
    client_file = directory / "client.json"
    client_file.write_text(json.dumps(client))
    client_file.chmod(0o644)
    (directory / "cert.pem").chmod(0o644)
    limits = []
    if args.paas:
        limits = ["--user", "23456:23456", "--cap-drop", "ALL",
                  "--security-opt", "no-new-privileges", "--read-only",
                  "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,mode=1777"]

    peer = None
    with server_image(image, directory, origin_port, user_id, *limits,
                      "-v", f"{client_file}:/etc/paray/client.json:ro",
                      "-v", f"{directory / 'cert.pem'}:/etc/paray/ca.pem:ro") as container:
        if args.client_image:
            peer = docker("run", "-d", "--pull=never", "--network", "host",
                          "-e", "SSL_CERT_FILE=/tmp/ca.pem",
                          "-v", f"{client_file}:/tmp/client.json:ro",
                          "-v", f"{directory / 'cert.pem'}:/tmp/ca.pem:ro",
                          "--entrypoint", "/usr/local/bin/xray", args.client_image,
                          "run", "-config", "/tmp/client.json")
        else:
            docker("exec", "-d", "-e", "SSL_CERT_FILE=/etc/paray/ca.pem", container, "sh", "-c",
                   "exec xray run -config /etc/paray/client.json >/tmp/client.log 2>&1")
        try:
            transfer(directory, socks_port, origin_port, args.long)
            print(outbound["streamSettings"]["tlsSettings"]["serverName"], flush=True)
        except Exception:
            if peer:
                subprocess.run(["docker", "logs", peer])
            else:
                subprocess.run(["docker", "exec", container, "cat", "/tmp/client.log"])
            raise
        finally:
            if peer:
                docker("rm", "-f", peer)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", help="Server image, also the default client")
    parser.add_argument("--client-image", help="Use another local paray image for the client")
    parser.add_argument("--paas", action="store_true",
                        help="Run the server with an arbitrary UID, no capabilities and read-only root")
    parser.add_argument("--h1-origin", action="store_true",
                        help="Use the Tunnel example through a local h2 to HTTP/1.1 bridge (Node.js 22+)")
    parser.add_argument("--long", action="store_true",
                        help="Upload 10 MiB at 100 KiB/s with 4 KiB POSTs and verify SHA-256")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp, HTTPServer(("127.0.0.1", 0), Echo) as origin:
        threading.Thread(target=origin.serve_forever, daemon=True).start()
        try:
            examples = re.findall(r"^```json\n(.*?)\n```$", Path("README.md").read_text(), re.M | re.S)
            if len(examples) != 2:
                raise RuntimeError("Expected both README client examples")
            for example in (examples[1:] if args.h1_origin else examples):
                client = json.loads(example)
                hostname = client["outbounds"][0]["settings"]["address"]
                with ingress(Path(tmp), hostname, h1_origin=args.h1_origin,
                             delay_ms=100 if args.long else 0) as tls_port:
                    test_image(args.image, Path(tmp), origin.server_port, client, tls_port, args)
        finally:
            origin.shutdown()
