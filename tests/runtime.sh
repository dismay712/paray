#!/bin/sh
# All service credentials are synthetic. No test here needs external networking.
set -eu
image=${1:?image}
variant=${2:?full or lite}
uuid=11111111-1111-4444-5555-111144444444

test "$(docker image inspect -f '{{.Config.User}}' "$image")" = 10001:10001
isolated_run() {
    docker run --network none --cap-drop ALL --security-opt no-new-privileges \
        --read-only --tmpfs /tmp:rw,noexec,nosuid,nodev,mode=1777 \
        -e WEBJS_UUID="$uuid" "$@"
}
check_config() {
    isolated_run --rm -i --entrypoint /bin/sh "$@" "$image" -eu
}
reject() {
    if check_config "$@" <<'CHECK'
/usr/local/libexec/paray-config
CHECK
    then echo "Invalid configuration was accepted" >&2; exit 1; fi
}

# An explicit root override must exit, even when a valid UUID is present.
(
    container=$(isolated_run -d --user 0:0 "$image")
    trap 'docker rm -f "$container" >/dev/null' EXIT
    test "$(timeout 10 docker wait "$container")" = 1
)
check_config <<'CHECK'
mkdir -m 700 /tmp/other
ln -s /tmp/other "/tmp/paray-$(id -u)"
if /usr/local/libexec/paray-config; then exit 1; fi
test ! -e /tmp/other/config.json
CHECK

reject -e XRAY_LOG_LEVEL=debug
reject -e TUNNEL_TRANSPORT_PROTOCOL=bad
reject -e WEBJS_UUID_FILE=/dev/null
reject -e KOMARI_TOKEN=sample
reject -e KOMARI_REMOTE_CONTROL=invalid
reject -e KOMARI_TOKEN=sample -e KOMARI_ENDPOINT=http://example.invalid
if [ "$variant" = full ]; then
    check_config -e KOMARI_TOKEN=sample -e KOMARI_ENDPOINT=https://example.invalid \
        -e KOMARI_REMOTE_CONTROL=true <<'CHECK'
/usr/local/libexec/paray-config
jq -e '.disable_web_ssh == false and .disable_auto_update == true' "/tmp/paray-$(id -u)/komari.json"
CHECK
else
    reject -e KOMARI_TOKEN=sample -e KOMARI_ENDPOINT=https://example.invalid
fi

check_config --user 23456:23456 -e VARIANT="$variant" -e XRAY_LOG_LEVEL=warning <<'CHECK'
if [ "$VARIANT" = full ]; then
    export KOMARI_TOKEN=sample KOMARI_ENDPOINT=https://example.invalid
else
    test ! -e /usr/local/bin/komari-agent
fi
umask 077
printf 'mock-token\n' >/tmp/secret
export TUNNEL_TOKEN_FILE=/tmp/secret
/usr/local/libexec/paray-config
uid=$(id -u)
cd "/tmp/paray-$uid"
test "$(stat -c '%u:%a' .)" = "$uid:700"
for file in config.json tunnel-token komari.json; do
    test "$(stat -c '%u:%a' "$file")" = "$uid:400"
done
if [ "$VARIANT" = full ]; then
    jq -e '.disable_web_ssh and .disable_auto_update and .ignore_unsafe_cert == false
        and .max_retries == 5 and .reconnect_interval == 10 and .info_report_interval == 15' komari.json
fi
jq -e '.log.loglevel == "warning" and .log.access == "none" and .log.maskAddress == "full"' config.json
test "$(cat tunnel-token)" = mock-token
cloudflared --version
CHECK

# Route synthetic requests inside an isolated namespace. A failed connection
# alone is insufficient evidence of blocking; require the selected route.
check_config <<'CHECK'
/usr/local/libexec/paray-config
jq '.log = {"loglevel":"warning", "access":"/tmp/routes.log"}
    | .inbounds = [{"tag":"fixture","listen":"127.0.0.1","port":18080,"protocol":"http"}]' \
    "/tmp/paray-$(id -u)/config.json" >/tmp/route-test.json
xray run -config /tmp/route-test.json &
pid=$!
trap 'kill "$pid" 2>/dev/null || true' EXIT
for i in $(seq 1 50); do
    if [ -e /tmp/routes.log ] && nc -z 127.0.0.1 18080 2>/dev/null; then break; fi
    sleep 0.1
done
for addr in 127.0.0.1 10.0.0.1 192.168.0.1 169.254.1.1 '[::1]' '[fd00::1]' '[fe80::1]'; do
    printf 'GET http://%s/ HTTP/1.1\r\nHost: %s\r\nConnection: close\r\n\r\n' "$addr" "$addr" |
        nc -w 2 127.0.0.1 18080 >/dev/null || true
    grep -F "accepted http://$addr/ " /tmp/routes.log | grep -F 'fixture -> block' || {
        cat /tmp/routes.log; exit 1
    }
done
CHECK

# Exercise PID 1 and its supervised services as the image user and an unmapped UID.
check_supervisor() (
    expected=$1
    shift
    if [ "$variant" = full ]; then
        set -- "$@" -e KOMARI_ENDPOINT=https://127.0.0.1:18001 -e KOMARI_TOKEN=sample
    fi
    container=$(isolated_run -d -e TUNNEL_TOKEN=unused -e TUNNEL_ENABLED=false "$@" "$image")
    trap 'docker rm -f "$container" >/dev/null' EXIT
    docker exec -i "$container" sh -eus -- "$expected" <<'CHECK'
uid=$(id -u)
test "$uid" = "$1"
state=/tmp/paray-$uid
wait_ready() {
    for i in $(seq 1 30); do
        if healthcheck 2>/dev/null; then return; fi
        sleep 0.2
    done
    exit 1
}
check_process() {
    test "$(awk '/^Uid:/ {print $2}' "/proc/$1/status")" = "$uid"
    tr '\0' '\n' <"/proc/$1/environ" >/tmp/process.env
    if grep -qE '^(WEBJS_|TUNNEL_TOKEN|KOMARI_)' /tmp/process.env; then exit 1; fi
}
wait_ready
check_process 1
check_process "$(s6-svstat -o pid "$state/service/xray")"
if [ -x /usr/local/bin/komari-agent ]; then
    s6-svwait -u -t 3000 "$state/service/komari"
    check_process "$(s6-svstat -o pid "$state/service/komari")"
fi
test ! -s "$state/tunnel-token"
paray-status | grep -x 'xray_exits=0'
s6-svc -r "$state/service/xray"
for i in $(seq 1 30); do
    if [ -s "$state/xray-exits" ]; then break; fi
    sleep 0.2
done
wait_ready
paray-status | grep -x 'xray_exits=1'
echo "Supervisor and restart OK uid=$uid"
CHECK
)
check_supervisor 10001
check_supervisor 23456 --user 23456:23456

# A local stand-in checks the real s6 Tunnel launcher without contacting an edge.
(
    stub=$(mktemp)
    trap 'rm -f "$stub"' EXIT
    cat > "$stub" <<'STUB'
#!/bin/sh
set -eu
test "$(id -u)" = 23456
test -w "$HOME"
test -z "${TUNNEL_TOKEN:-}${WEBJS_UUID:-}"
while [ "$#" -gt 1 ]; do
    if [ "$1" = --token-file ]; then
        test "$(cat "$2")" = mock-token
        touch /tmp/tunnel-ok
        exec sleep 30
    fi
    shift
done
exit 1
STUB
    chmod 755 "$stub"
    check_config --user 23456:23456 -e TUNNEL_TOKEN=mock-token \
        -v "$stub:/usr/local/bin/cloudflared:ro" <<'CHECK'
paray-entrypoint &
for i in $(seq 1 50); do
    if [ -e /tmp/tunnel-ok ]; then exit 0; fi
    sleep 0.2
done
exit 1
CHECK
)
