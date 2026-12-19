#!/bin/sh
# All service credentials are synthetic. No test here needs external networking.
set -eu
image=${1:?image}
variant=${2:?full or lite}
uuid=11111111-1111-4444-5555-111144444444

check_config() {
    docker run --rm -i --network none --entrypoint /bin/sh \
        -e WEBJS_UUID="$uuid" "$@" "$image" -eu
}
reject() {
    if check_config "$@" <<'CHECK'
/usr/local/libexec/paray-config
CHECK
    then echo "Invalid configuration was accepted" >&2; exit 1; fi
}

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
jq -e '.disable_web_ssh == false and .disable_auto_update == true' /run/paray/komari.json
CHECK
else
    reject -e KOMARI_TOKEN=sample -e KOMARI_ENDPOINT=https://example.invalid
fi

check_config -e VARIANT="$variant" -e XRAY_LOG_LEVEL=warning <<'CHECK'
if [ "$VARIANT" = full ]; then
    export KOMARI_TOKEN=sample KOMARI_ENDPOINT=https://example.invalid
else
    test ! -e /usr/local/bin/komari-agent
fi
umask 077
printf 'mock-token\n' >/tmp/secret
export TUNNEL_TOKEN_FILE=/tmp/secret
/usr/local/libexec/paray-config
cd /run/paray
if [ "$VARIANT" = full ]; then
    jq -e '.disable_web_ssh and .disable_auto_update and .ignore_unsafe_cert == false
        and .max_retries == 5 and .reconnect_interval == 10 and .info_report_interval == 15' komari.json
fi
test "$(stat -c '%u:%g:%a' komari.json)" = 0:0:600
s6-setuidgid paray sh -ec '
    jq -e ".log.loglevel == \"warning\" and .log.access == \"none\" and .log.maskAddress == \"full\"" config.json
    test ! -r tunnel-token
    test ! -r komari.json
    test ! -w config.json
'
s6-setuidgid tunnel sh -ec '
    test "$(cat tunnel-token)" = mock-token
    test ! -w tunnel-token
    test ! -r config.json
    test ! -r komari.json
    cloudflared --version
'
CHECK

# Route synthetic requests inside an isolated namespace. A failed connection
# alone is insufficient evidence of blocking; require the selected route.
check_config <<'CHECK'
/usr/local/libexec/paray-config
jq '.log = {"loglevel":"warning", "access":"/tmp/routes.log"}
    | .inbounds = [{"tag":"fixture","listen":"127.0.0.1","port":18080,"protocol":"http"}]' \
    /run/paray/config.json >/tmp/route-test.json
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

# Launch the real supervisor. Only the local test container sees these settings.
set -- -e WEBJS_UUID="$uuid" -e TUNNEL_TOKEN=unused -e TUNNEL_ENABLED=false
if [ "$variant" = full ]; then
    set -- "$@" -e KOMARI_ENDPOINT=https://127.0.0.1:18001 -e KOMARI_TOKEN=sample
fi
container=$(docker run -d --network none "$@" "$image")
trap 'docker rm -f "$container" >/dev/null' EXIT
docker exec -i "$container" sh -eu <<'CHECK'
wait_ready() {
    for i in $(seq 1 30); do
        if healthcheck 2>/dev/null; then return; fi
        sleep 0.2
    done
    exit 1
}
service_uid() {
    pid=$(s6-svstat -o pid "/run/service/$1")
    awk '/^Uid:/ {print $2}' "/proc/$pid/status"
}
wait_ready
test "$(service_uid xray)" = 10001
if [ -x /usr/local/bin/komari-agent ]; then
    s6-svwait -u -t 3000 /run/service/komari
    test "$(service_uid komari)" = 0
fi
test ! -s /run/paray/tunnel-token
tr '\0' '\n' </proc/1/environ >/tmp/supervisor.env
if grep -qE '^(WEBJS_|TUNNEL_TOKEN|KOMARI_)' /tmp/supervisor.env; then exit 1; fi
paray-status | grep -x 'xray_exits=0'
s6-svc -r /run/service/xray
for i in $(seq 1 30); do
    if [ -s /run/paray/xray-exits ]; then break; fi
    sleep 0.2
done
wait_ready
paray-status | grep -x 'xray_exits=1'
CHECK
