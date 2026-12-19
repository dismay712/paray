ARG ALPINE_IMAGE=alpine:3.24.4@sha256:f59abe656b692d901e184be3445e084786602108599d2a51d229c0f5a48c71bf
ARG GO_IMAGE=golang:1.27.5-alpine3.24@sha256:73ccbb50bd7aee45389a12248d61e76f144a841429551fd6208201b535b09868

FROM --platform=$BUILDPLATFORM ${GO_IMAGE} AS builder
RUN apk add --no-cache curl jq patch
COPY versions.lock.json fetch.sh /build/
ENV CGO_ENABLED=0 GOTOOLCHAIN=local
WORKDIR /src

FROM builder AS core
COPY patches/xray-*.patch /build/
RUN sh /build/fetch.sh xray any /tmp/xray.tar.gz \
    && tar -xzf /tmp/xray.tar.gz --strip-components=1 \
    && patch --fuzz=0 -p1 < /build/xray-7579.patch \
    && patch --fuzz=0 -p1 < /build/xray-modules.patch \
    && go mod download && go mod verify
ARG TARGETARCH
RUN --network=none --mount=type=cache,target=/root/.cache/go-build \
    go test -buildvcs=false -mod=readonly ./transport/internet/splithttp \
    && GOARCH="$TARGETARCH" go build -mod=readonly -trimpath -buildvcs=false \
        -ldflags="-s -w -X github.com/xtls/xray-core/core.build=paray-7579" -o /out/xray ./main

FROM builder AS agent
COPY patches/komari-modules.patch /build/
RUN sh /build/fetch.sh komari any /tmp/komari.tar.gz \
    && tar -xzf /tmp/komari.tar.gz --strip-components=1 \
    && patch --fuzz=0 -p1 < /build/komari-modules.patch \
    && go mod download && go mod verify
ARG TARGETARCH
RUN --network=none --mount=type=cache,target=/root/.cache/go-build \
    version=$(jq -er .versions.komari /build/versions.lock.json) \
    && GOARCH="$TARGETARCH" go build -mod=readonly -trimpath -buildvcs=false \
        -ldflags="-s -w -X github.com/komari-monitor/komari-agent/update.CurrentVersion=$version" \
        -o /out/komari-agent .

FROM builder AS assets
ARG TARGETARCH
RUN sh /build/fetch.sh geoip any /out/geoip.dat \
    && sh /build/fetch.sh cloudflared "$TARGETARCH" /out/cloudflared \
    && chmod 755 /out/cloudflared

FROM ${ALPINE_IMAGE} AS system
RUN apk upgrade --no-cache && apk add --no-cache \
        ca-certificates-bundle \
        jq \
        oniguruma \
        s6 \
    && addgroup -g 10001 paray \
    && adduser -D -H -u 10001 -G paray \
        -h /run/paray/home \
        -s /sbin/nologin paray \
    && addgroup -g 10002 tunnel \
    && adduser -D -H -u 10002 -G tunnel \
        -h /run/paray/tunnel-home -s /sbin/nologin tunnel

# Alpine mirrors can lag on a single architecture. Rebuild the stable
# distribution package only while the installed version lacks its fixes.
FROM system AS busybox-fix
COPY versions.lock.json fetch.sh /build/
RUN mkdir /out && if ! apk info -e "busybox>=$(jq -er .versions.busybox /build/versions.lock.json)"; then \
        apk add --no-cache abuild build-base perl linux-headers openssl-dev utmps-dev utmps-static zip openssl git curl \
        && adduser -D -G abuild builder \
        && sh /build/fetch.sh aports any /tmp/aports.tar.gz \
        && sh /build/fetch.sh busybox any /var/cache/distfiles/busybox-1.37.0.tar.bz2 \
        && tar xzf /tmp/aports.tar.gz -C /home/builder --strip-components=1 \
             "aports-$(jq -er .versions.aports_commit /build/versions.lock.json)/main/busybox" \
        && chown -R builder:abuild /home/builder; \
    fi
# The full distribution suite requires public network access. Exercise the
# runtime applets offline before installing the signed packages.
RUN --network=none --mount=type=tmpfs,target=/run/keys \
    if [ -d /home/builder/main/busybox ]; then \
        chown builder:abuild /run/keys \
        && ln -s /run/keys /home/builder/.abuild \
        && su builder -c 'cd ~/main/busybox && abuild-keygen -an && abuild -d -P ~/packages validate fetch unpack prepare build rootpkg' \
        && su builder -c 'cd ~/main/busybox/src/busybox-1.37.0/testsuite \
            && bindir="$HOME/main/busybox/src/build-dynamic" SKIP_KNOWN_BUGS=1 \
               ./runtest ash awk cat chmod chown cp env grep mkdir mktemp mv rm stat timeout tr' \
        && cp /run/keys/*.pub /home/builder/packages/main/*/busybox-[0-9]*.apk \
              /home/builder/packages/main/*/busybox-binsh-*.apk \
              /home/builder/packages/main/*/ssl_client-*.apk /out/; \
    fi

FROM system AS runtime
RUN --mount=from=busybox-fix,source=/out,target=/patches \
    --mount=type=bind,source=versions.lock.json,target=/build-lock.json \
    if ! apk info -e "busybox>=$(jq -er .versions.busybox /build-lock.json)"; then \
        apk add --no-cache utmps-libs \
        && apk add --no-network --keys-dir /patches /patches/*.apk; \
    fi && apk info -e "busybox>=$(jq -er .versions.busybox /build-lock.json)"

COPY --from=core /out/xray /usr/local/bin/
COPY --from=assets /out/cloudflared /usr/local/bin/
COPY --from=assets /out/geoip.dat /usr/local/share/xray/geoip.dat
COPY --from=core /src/LICENSE /usr/local/share/paray/xray-LICENSE

COPY rootfs/ /
COPY config.json /etc/paray/config.json
COPY versions.lock.json LICENSE /usr/local/share/paray/

RUN chmod 755 \
    /etc /usr /usr/local /usr/local/bin \
    /usr/local/bin/paray-entrypoint \
    /usr/local/libexec/paray-config \
    /etc/services.d/*/run \
    /etc/services.d/xray/finish \
    /usr/local/bin/paray-status \
    /usr/local/bin/healthcheck

ENV PATH=/usr/local/bin:/usr/bin:/bin \
    XRAY_LOCATION_ASSET=/usr/local/share/xray

EXPOSE 8488

HEALTHCHECK --interval=15s --timeout=5s --start-period=30s --retries=3 \
    CMD ["/usr/local/bin/healthcheck"]

ENTRYPOINT ["/usr/local/bin/paray-entrypoint"]

FROM runtime AS lite
LABEL org.opencontainers.image.title="paray lite"

FROM runtime AS full
COPY --from=agent /src/LICENSE /usr/local/share/paray/komari-LICENSE
COPY --from=agent /out/komari-agent /usr/local/bin/komari-agent
LABEL org.opencontainers.image.title="paray full"
