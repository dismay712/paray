"""Check immutable build inputs locally. Optionally report new releases in CI."""

import json
from pathlib import Path
import re
import sys
from urllib.request import urlopen


def fetch(url):
    with urlopen(url, timeout=20) as result:
        return json.load(result)


def check(condition, message):
    if not condition:
        raise ValueError(message)


def main():
    lock = json.loads(Path("versions.lock.json").read_text())
    dockerfile = Path("Dockerfile").read_text().splitlines()
    for name, arg in (("alpine", "ALPINE_IMAGE"), ("golang", "GO_IMAGE")):
        image = lock[name]
        check(re.fullmatch(r"[^@]+@sha256:[a-f0-9]{64}", image), name)
        check(f"ARG {arg}={image}" in dockerfile, f"{name} differs from Dockerfile")

    versions = lock["versions"]
    sources = {
        "xray": "XTLS/Xray-core",
        "komari": "komari-monitor/komari-agent",
        "cloudflared": "cloudflare/cloudflared",
    }
    check(re.fullmatch(r"[a-f0-9]{40}", versions["geoip_commit"]), "GeoIP commit")
    check(re.fullmatch(r"[a-f0-9]{40}", versions["aports_commit"]), "aports commit")
    for name in (*sources, "geoip", "aports", "busybox"):
        assets = lock["assets"][name]
        arches = {"amd64", "arm64"} if name == "cloudflared" else {"any"}
        check(set(assets) == arches, f"{name} architectures")
        for arch, asset in assets.items():
            if name == "geoip":
                url = ("https://raw.githubusercontent.com/Loyalsoldier/geoip/"
                       f"{versions['geoip_commit']}/geoip-only-cn-private.dat")
            elif name == "aports":
                url = f"https://codeload.github.com/alpinelinux/aports/tar.gz/{versions['aports_commit']}"
            elif name == "busybox":
                version = versions[name].split("-r")[0]
                url = f"https://distfiles.alpinelinux.org/distfiles/v3.24/busybox-{version}.tar.bz2"
            elif name == "cloudflared":
                url = (f"https://github.com/{sources[name]}/releases/download/"
                       f"{versions[name]}/cloudflared-linux-{arch}")
            else:
                url = f"https://codeload.github.com/{sources[name]}/tar.gz/refs/tags/{versions[name]}"
            check(asset["url"] == url, f"{name} URL")
            check(re.fullmatch(r"[a-f0-9]{64}", asset["sha256"]), f"{name} SHA-256")

    if "--upstream" in sys.argv:
        api = "https://api.github.com/repos/"
        for name, repo in sources.items():
            latest = fetch(f"{api}{repo}/releases/latest")["tag_name"]
            if versions[name] != latest:
                print(f"::warning::{name} {versions[name]} → {latest}. Review patches before upgrading.")
        geo = fetch(api + "Loyalsoldier/geoip/commits?path=geoip-only-cn-private.dat&sha=release&per_page=1")
        if versions["geoip_commit"] != geo[0]["sha"]:
            print(f"::notice::GeoIP update available at {geo[0]['sha']}")


if __name__ == "__main__":
    main()
