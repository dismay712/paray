"""Measure default packet-up throughput or run a memory-limited duplex soak."""

import argparse
from concurrent.futures import ThreadPoolExecutor, wait
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
from statistics import median
import subprocess
import tempfile
import threading
import uuid

from clash_smoke import client_proxy, client_settings, unpack
from xhttp_smoke import docker, server_image

MIB = 1024 * 1024


class Origin(BaseHTTPRequestHandler):
    """Stream both ways without buffering an entire transfer in memory."""

    def do_PUT(self):
        remaining = int(self.headers["Content-Length"])
        digest = hashlib.sha256()
        while remaining:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                self.send_error(400)
                return
            digest.update(chunk)
            remaining -= len(chunk)
        self.send_response(200)
        self.send_header("Content-Length", str(digest.digest_size))
        self.end_headers()
        self.wfile.write(digest.digest())

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Length", str(self.server.payload.stat().st_size))
        self.end_headers()
        with self.server.payload.open("rb") as data:
            shutil.copyfileobj(data, self.wfile)


def transfer(directory, socks_port, origin_port, payload, digest, upload, soak):
    direction = "upload" if upload else "download"
    output = directory / direction
    # No retries. Include the SOCKS connection and the origin's response in elapsed time.
    elapsed = float(subprocess.check_output([
        "curl", "-q", "--silent", "--show-error", "--fail", "--max-time", "300" if soak else "120",
        "--noproxy", "", "--proxy", f"socks5h://127.0.0.1:{socks_port}",
        *(["--limit-rate", "1M"] if soak else []),
        *(["--header", "Expect:", "--upload-file", payload] if upload else []),
        "--output", output, "--write-out", "%{time_total}",
        f"http://127.0.0.1:{origin_port}/{direction}",
    ]))
    with output.open("rb") as stream:
        actual = stream.read() if upload else hashlib.file_digest(stream, "sha256").digest()
    if actual != digest:
        raise RuntimeError(f"{direction} SHA-256 mismatch")
    size = payload.stat().st_size / MIB
    print(f"{direction} {size:g} MiB in {elapsed:.3f}s ({size / elapsed:.2f} MiB/s) SHA-256 OK",
          flush=True)
    return elapsed


def sample(container, limit):
    # Read the actual cgroup v2 limits and counters, including any OOM hidden by s6.
    raw = docker("exec", container, "sh", "-ec", """
        cd /sys/fs/cgroup
        for name in memory.max memory.swap.max memory.current memory.peak cpu.max; do
            echo "$name=$(cat "$name")"
        done
        awk '{print $1 "=" $2}' memory.events
        paray-status
        healthcheck
    """)
    values = dict(line.split("=", 1) for line in raw.splitlines() if "=" in line)
    print("SAMPLE", json.dumps(values), flush=True)
    quota, period = values["cpu.max"].split()
    if (int(values["memory.max"]) != limit * MIB or int(values["memory.swap.max"]) != 0
            or int(quota) != int(period)):
        raise RuntimeError("Container limits were not enforced")
    if any(int(values[key]) for key in ("oom", "oom_kill", "xray_exits")):
        raise RuntimeError("OOM or Xray restart during transfer")
    return values


def soak_test(container, limit, run):
    start = sample(container, limit)
    with ThreadPoolExecutor(max_workers=2) as pool:
        up, down = [pool.submit(run, upload) for upload in (True, False)]
        while wait([up, down], timeout=10).not_done:
            sample(container, limit)
        end = sample(container, limit)
        elapsed = [up.result(), down.result()]
    if min(elapsed) < 180:
        raise RuntimeError(f"Shorter than 180 seconds: {elapsed}")
    if docker("inspect", "-f", "{{.State.Running}} {{.State.OOMKilled}} {{.RestartCount}}",
              container) != "true false 0":
        raise RuntimeError("Container stopped, restarted or OOM killed")
    return {
        "upload_s": round(elapsed[0], 2), "download_s": round(elapsed[1], 2),
        "start_mib": round(int(start["memory.current"]) / MIB, 2),
        "end_mib": round(int(end["memory.current"]) / MIB, 2),
        "peak_mib": round(int(end["memory.peak"]) / MIB, 2),
        "peak_rss_mib": round(int(end["peak_rss_kib"]) / 1024, 2),
        "oom": int(end["oom"]), "oom_kill": int(end["oom_kill"]),
        "max_events": int(end["max"]), "xray_exits": int(end["xray_exits"]),
    }


def measure(args, arch, command, node, root, origin, user_id, digest, delay):
    directory = root / f"delay-{delay}"
    directory.mkdir()
    limit = args.memory_mib
    limits = ["--memory", f"{limit}m", "--memory-swap", f"{limit}m", "--cpus", "1"] if limit else []
    size_mib = origin.payload.stat().st_size // MIB
    rounds = 1 if limit else 3
    with server_image(args.image, directory, origin.server_port, user_id, *limits) as container, \
            client_proxy(command, directory, user_id, node, delay_ms=delay) as port:
        def run(upload):
            return transfer(directory, port, origin.server_port, origin.payload, digest,
                            upload, bool(limit))

        if limit:
            metrics = soak_test(container, limit, run)
        else:
            # Run one direction at a time. The soak's rate cap never applies here.
            metrics = {}
            for upload, label in [(True, "up_mib_s"), (False, "down_mib_s")]:
                metrics[label] = round(median(size_mib / run(upload) for _ in range(rounds)), 2)

    stats = json.loads((directory / "bridge.json").read_text())
    required = origin.payload.stat().st_size * rounds
    if (stats["gets"] < 2 * rounds or stats["posts"] < rounds
            or min(stats["bytes"], stats["downBytes"]) < required):
        raise RuntimeError(f"Missing proxied traffic: {stats}")
    result = {"client": args.client, "arch": arch, "delay_ms": delay, "limit_mib": limit,
              "size_mib": size_mib, "rounds": rounds, **metrics, **stats}
    print("BENCH", json.dumps(result), flush=True)
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a") as out:
            print(f"### {args.client} / {arch} · packet-up · {delay} ms POST delay\n", file=out)
            if limit:
                print(f"- {limit} MiB / 1 CPU / no swap · {size_mib} MiB each way · "
                      f"↑ {metrics['upload_s']} s · ↓ {metrics['download_s']} s\n"
                      f"- Peak container {metrics['peak_mib']} MiB · peak Xray RSS "
                      f"{metrics['peak_rss_mib']} MiB · no OOM or restarts", file=out)
            else:
                print(f"- Median of {rounds} × {size_mib} MiB · ↑ {metrics['up_mib_s']} MiB/s "
                      f"· ↓ {metrics['down_mib_s']} MiB/s", file=out)
            print(f"- {stats['posts']} POSTs · largest body {stats['maxPost']} B · SHA-256 OK\n",
                  file=out)


def main():
    clients, arch, node = client_settings()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image")
    parser.add_argument("client", choices=clients)
    parser.add_argument("--memory-mib", type=int, choices=[64, 128],
                        help="Run the 192 MiB per direction soak under this cap")
    parser.add_argument("--cache", type=Path)
    args = parser.parse_args()
    if "sc-max-each-post-bytes" in node["xhttp-opts"]:
        raise ValueError("Benchmark requires the client's default POST size")
    with tempfile.TemporaryDirectory() as tmp, ThreadingHTTPServer(("127.0.0.1", 0), Origin) as origin:
        root = Path(tmp).resolve()
        cache = args.cache or root
        cache.mkdir(parents=True, exist_ok=True)
        command = unpack(clients[args.client][arch], root, cache)
        user_id = str(uuid.uuid4())
        origin.payload = root / "payload"
        digest = hashlib.sha256()
        with origin.payload.open("wb") as output:
            for _ in range(192 if args.memory_mib else 32):
                chunk = os.urandom(MIB)
                output.write(chunk)
                digest.update(chunk)
        threading.Thread(target=origin.serve_forever, daemon=True).start()
        try:
            for delay in ([0] if args.memory_mib else [0, 100]):
                measure(args, arch, command, node, root, origin, user_id, digest.digest(), delay)
        finally:
            origin.shutdown()


if __name__ == "__main__":
    main()
