# paray

以非 root 用户运行在 PaaS 平台上的 Xray

![License](https://img.shields.io/badge/license-MIT-green) [![Build And Push](https://github.com/dismay712/paray/actions/workflows/build-and-push.yml/badge.svg?branch=main&event=workflow_dispatch)](https://github.com/dismay712/paray/actions/workflows/build-and-push.yml) [![Docker Pulls](https://img.shields.io/docker/pulls/znxr/paray)](https://hub.docker.com/r/znxr/paray)

### 构建

~~~sh
docker buildx build --target full --load -t paray:full .
docker buildx build --target lite --load -t paray:lite .
~~~

| 镜像 | 内容 |
| --- | --- |
| full / latest | Xray、cloudflared、Komari |
| lite | Xray、cloudflared |

支持 linux/amd64、linux/arm64。版本与下载摘要见 [versions.lock.json](versions.lock.json)。Xray 基于 v26.12.22，已包含 [上游 #7579](https://github.com/XTLS/Xray-core/pull/7579) 的 XHTTP 会话修复。Komari Agent 基于 1.7.0。两者使用 Go 1.27.5 从源码编译，构建时应用 [本地补丁](patches/) 并校验模块。Xray 的依赖补丁保留 Pion DTLS v3.1.14 及其 transport/v5 依赖。升级时请对照上游的 go.mod 和 go.sum 重新核对补丁。

Alpine 3.24 的 BusyBox 最低版本为 `1.37.0-r35`。如果某一架构的镜像站还没有提供修复包，构建流程使用锁定的 Alpine [打包配方](https://github.com/alpinelinux/aports/commit/6886ccb041fe43c9cf0f1a76ad3d9a1f2a24785c) 和源码离线编译、测试并签名安装。临时签名密钥和编译工具不会进入运行镜像。镜像站提供满足要求的版本后自动使用发行版包。

精简 geoip.dat 单独获取，仅含 CN、PRIVATE，保留 IPv4/IPv6。

### 在非 root PaaS 上运行

full 和 lite 均默认以 `10001:10001` 启动。平台可以指定其他非零 UID 和 GID，无需在镜像中为它添加用户。保留镜像入口，设置 `WEBJS_UUID`，将平台的 HTTP 入口指向容器端口 `8488`。如果平台限制根文件系统为只读，请为每个容器提供独立、可写的 `/tmp`。运行时无需写入 `/run`、切换用户或添加 Linux capabilities。

下面的例子在 Linux 上用本地构建的 lite 镜像模拟平台指定的 UID。请在启动前将 `WEBJS_UUID` 导出为自己的 UUID。使用默认用户时可以去掉 `--user`。

~~~sh
docker run --rm --user 23456:23456 --read-only \
    --tmpfs /tmp:rw,noexec,nosuid,nodev,mode=1777 \
    --cap-drop ALL --security-opt no-new-privileges \
    -e WEBJS_UUID -p 127.0.0.1:8488:8488 paray:lite
~~~

### 环境变量

| 环境变量     | 说明                                                         |
| ------------ | ------------------------------------------------------------ |
| WEBJS_UUID   | `vless` 的 `UUID` 参数                                       |
| WEBJS_DECR   | `vless` 的 `decryption` 参数，未设置或为空时使用 `none`   |
| XRAY_LOG_LEVEL | 可选 `none`（默认）、`error`、`warning`，始终关闭访问日志，启用 IP 掩码 |
| TUNNEL_TOKEN | 可选，设置后启动 cloudflared |
| TUNNEL_ENABLED | 默认 true；false 可显式停用 Tunnel |
| TUNNEL_TRANSPORT_PROTOCOL | cloudflared 到 Cloudflare 边缘的协议，可选 `http2`（默认）、`auto` 或 `quic` |
| KOMARI_ENDPOINT | 可选，Komari 面板地址，必须使用 HTTPS |
| KOMARI_TOKEN | 启用 Komari 时与 endpoint 一起提供 |
| KOMARI_REMOTE_CONTROL | 默认 `false`，显式设为 `true` 才允许面板以容器的非 root 用户执行远程操作 |

lite 镜像如果配置了 Komari 凭据会在初始化时报错。

两种镜像均在提供 Tunnel Token 后启动 cloudflared。full 镜像在同时提供 Komari 的 endpoint 和 token 后启动 Agent。

#### 升级与权限

- 从 v3.4 升级时，请移除 `--user 0` 或平台上的 root 覆盖设置。入口会拒绝 UID 0。安装软件包所需的权限只用于构建镜像。
- s6、Xray、cloudflared 和 Komari 使用同一非 root UID。每个服务有自己的工作目录和 HOME。服务启动时清理继承的环境变量。运行目录 `/tmp/paray-<UID>` 权限为 `0700`，生成的配置和令牌权限为 `0400`。**同一 UID 的进程可以读取彼此的凭据**。如果需要服务间的凭据隔离，请分开部署。
- `WEBJS_UUID`、`WEBJS_DECR`、`TUNNEL_TOKEN`、`KOMARI_ENDPOINT`、`KOMARI_TOKEN` 可通过同名的 `_FILE` 变量引用密钥文件，例如 `TUNNEL_TOKEN_FILE=/run/secrets/tunnel`。挂载文件及其父目录须允许实际运行用户读取和访问。原先仅 root 可读的密钥需要调整属主或组权限。同一参数不要同时设置值和文件路径。直接注入时平台管理者仍可查看容器初始环境。
- Komari 默认仅监控，禁用自动更新，要求 HTTPS 并校验证书。启用 `KOMARI_REMOTE_CONTROL=true` 后，受信任的面板能够以服务 UID 访问容器内的配置与令牌，不能执行需要 root 的管理操作。Agent 1.7.0 也支持向已认证面板返回自身启动配置。
- 在容器内使用 `healthcheck` 检查就绪状态，使用 `paray-status` 查看 Xray 进程状态、退出次数和当前进程的内存峰值。退出计数包含主动重启，清理运行目录后重置。诊断日志仍可能包含域名等信息，排障后建议恢复 `none`。

### 配置

#### 入口域名

| 接入方式 | 部署设置 | 客户端示例域名 |
| --- | --- | --- |
| PaaS 直连 | 在平台上启用 HTTPS 入口，将请求转发到容器的 HTTP 端口 `8488` | `paas.example.com` |
| Cloudflare Tunnel | 在 Tunnel 的公开应用路由中绑定域名，Service 选 `HTTP`，URL 填 `127.0.0.1:8488`，关闭 `HTTP/2 to origin` | `tunnel.example.com` |

仅公开原有端口 `8488`，保留 XHTTP 路径 `/api/v1/chat/completions/`。入口转发须允许该路径下的会话子路径。请使用独立随机 UUID，示例 UUID 仅供演示。

当前镜像中的 cloudflared 和 Xray 通过容器内的 HTTP 连接。客户端到 Cloudflare 边缘仍可使用 TLS 和 `h2`。若要比较隧道传输性能，可在允许出站 UDP 7844 的 PaaS 上试用 `TUNNEL_TRANSPORT_PROTOCOL=auto`。cloudflared 会尝试 QUIC，无法建立 UDP 连接时回退到 HTTP/2。保持客户端、入口域名和测试目标一致，比较首字节延迟、持续上传吞吐和断流次数。[Cloudflare 运行参数](https://developers.cloudflare.com/tunnel/reference/run-parameters/#protocol) · [回源参数](https://developers.cloudflare.com/tunnel/reference/origin-parameters/#http2origin)

以下示例中，将域名的每一处替换为相应入口的实际域名，将 UUID 替换为 `WEBJS_UUID`。示例使用默认的 VLESS `encryption` 值 `none`。配置了 `WEBJS_DECR` 时，请改用与其配套的客户端加密参数。Xray 的握手和空闲超时使用内核默认值。

#### Xray 客户端 · PaaS 直连

```json
{
  "outbounds": [
    {
      "tag": "proxy",
      "protocol": "vless",
      "settings": {
        "address": "paas.example.com",
        "port": 443,
        "id": "11111111-1111-4444-5555-111144444444",
        "encryption": "none",
        "flow": ""
      },
      "streamSettings": {
        "method": "xhttp",
        "security": "tls",
        "tlsSettings": {
          "serverName": "paas.example.com",
          "alpn": ["h2"]
        },
        "xhttpSettings": {
          "host": "paas.example.com",
          "path": "/api/v1/chat/completions/",
          "mode": "packet-up",
          "xPaddingObfsMode": true,
          "xPaddingMethod": "tokenish",
          "xPaddingPlacement": "header",
          "xPaddingHeader": "X-Correlation-Id",
          "xPaddingKey": "_cid",
          "xPaddingBytes": "32-128"
        }
      }
    }
  ]
}
```

PaaS 的 HTTPS 入口如果仅支持 HTTP/1.1，请将此示例中的 `alpn` 改为 `["http/1.1"]`。

#### Xray 客户端 · Cloudflare Tunnel

```json
{
  "outbounds": [
    {
      "tag": "proxy",
      "protocol": "vless",
      "settings": {
        "address": "tunnel.example.com",
        "port": 443,
        "id": "11111111-1111-4444-5555-111144444444",
        "encryption": "none",
        "flow": ""
      },
      "streamSettings": {
        "method": "xhttp",
        "security": "tls",
        "tlsSettings": {
          "serverName": "tunnel.example.com",
          "alpn": ["h2"]
        },
        "xhttpSettings": {
          "host": "tunnel.example.com",
          "path": "/api/v1/chat/completions/",
          "mode": "packet-up",
          "xPaddingObfsMode": true,
          "xPaddingMethod": "tokenish",
          "xPaddingPlacement": "header",
          "xPaddingHeader": "X-Correlation-Id",
          "xPaddingKey": "_cid",
          "xPaddingBytes": "32-128"
        }
      }
    }
  ]
}
```

#### Mihomo

```yaml
- name: PaaS 直连
  type: vless
  server: paas.example.com # PaaS 平台直连域名
  port: 443
  uuid: 11111111-1111-4444-5555-111144444444
  encryption: "" # 没有就填 none
  udp: true
  packet-encoding: xudp
  tls: true
  servername: paas.example.com # PaaS 平台直连域名
  skip-cert-verify: false
  alpn: ["http/1.1"]
  network: xhttp
  xhttp-opts:
    host: paas.example.com # PaaS 平台直连域名
    path: /api/v1/chat/completions/
    mode: packet-up
    x-padding-obfs-mode: true
    x-padding-method: tokenish
    x-padding-placement: header
    x-padding-header: X-Correlation-Id
    x-padding-key: _cid
    x-padding-bytes: "32-128"

- name: Cloudflare-Tunnel
  type: vless
  server: tunnel.example.com # Cloudflare Tunnel 域名
  port: 443
  uuid: 11111111-1111-4444-5555-111144444444
  encryption: ""
  udp: true
  packet-encoding: xudp
  tls: true
  servername: tunnel.example.com # Cloudflare Tunnel 域名
  skip-cert-verify: false
  alpn: [h2]
  network: xhttp
  xhttp-opts:
    host: tunnel.example.com # Cloudflare Tunnel 域名
    path: /api/v1/chat/completions/
    mode: packet-up
    x-padding-obfs-mode: true
    x-padding-method: tokenish
    x-padding-placement: header
    x-padding-header: X-Correlation-Id
    x-padding-key: _cid
    x-padding-bytes: "32-128"
```

### 验证与发布

在 Linux 上安装 Docker、Python 3、curl 和 OpenSSL 后，运行下列命令检查本地构建的两个镜像。测试使用本机回环地址，需保证 8488 端口空闲。

~~~sh
python3 tests/lock.py
for variant in full lite; do
    sh tests/runtime.sh "paray:$variant" "$variant" || exit 1
    python3 tests/xhttp_smoke.py "paray:$variant" || exit 1
done
~~~

运行时测试在隔离网络中检查默认用户和任意 UID、凭据权限、私网路由及服务重启。Tunnel 启动脚本使用本地替身检查参数和令牌文件。传输测试使用临时证书模拟 TLS 终止，分别验证两份客户端示例的 HTTP/2 和 2 MiB 上传下载。真实 PaaS 或 Tunnel 的连通性须在部署环境确认。cloudflared 2026.12.2 要求到 Cloudflare 边缘的连接支持 TLS 1.3。

CI 在 amd64 和 arm64 原生运行器上分别构建、测试并扫描。Trivy 报告高危或严重漏洞时阻止发布。工作流每周检查上游版本，也可以运行 `python3 tests/lock.py --upstream`。手动复核依赖变更后，随 PR 同步锁文件、Dockerfile 和补丁。

推送 `v*` 标签或手动选择发布时，发布任务复用已验证的 OCI 归档，保留 SBOM 和构建来源证明，通过 GitHub OIDC 和 Cosign 签署多架构镜像索引。发布任务需要 Docker Hub 推送凭据及 GitHub Actions 的 `id-token: write` 权限。

### XHTTP 升级测试

PR 工作流在四组镜像上分别运行以下测试。手动复现时，在 Linux 上先按上面的步骤构建候选镜像。旧客户端对照测试还需将旧版 paray 镜像保存在本机。以下示例假设候选镜像叫 `paray:lite`，旧镜像叫 `paray:baseline`。请把镜像名换成实际值。

~~~sh
python3 tests/xhttp_smoke.py paray:lite --h1-origin --paas
python3 tests/xhttp_smoke.py paray:lite --h1-origin --long --client-image paray:baseline
python3 tests/xhttp_smoke.py paray:lite --h1-origin --long --client-image paray:lite
~~~

- `--paas` 使用 UID/GID 23456、只读根文件系统和不可执行的临时目录，同时禁用提权并移除所有 Linux capabilities。
- `--h1-origin` 使用第二份 Xray 示例，由本地 Node.js 22 或更高版本终止 TLS，把客户端的 HTTP/2 请求转为 HTTP/1.1 回源。只使用标准模块，监听本机回环地址。测试不连接 Cloudflare，也不需要 Tunnel 令牌。
- `--long` 以 100 KiB/s 上传 10 MiB，校验接收端返回的 SHA-256。仅在临时客户端里把每个 POST 限制为 4 KiB，让一次上传至少产生 2560 个 POST，覆盖多次 XMUX 切换。每次上传约需 102 秒。和 `--h1-origin` 合用时，代理还会将 POST 响应推迟 100 毫秒，以便观察连接复用切换时的行为。此项不模拟接收端持续慢读或内存耗尽。
- `--client-image` 只切换客户端内核。请分别记录两次长上传的结果和服务端的 `peak_rss_kib`、`xray_exits`。真实隧道还需用单独的测试域名和 Tunnel 验证。

#### Mihomo 与 FlClash 的 Concord 内核

在 Linux amd64 或 arm64 上，另需 Python 3.11+、PyYAML 和 dpkg-deb。测试从 GitHub 官方发布包获取 Mihomo v1.19.32 以及 FlClash 0.9.6 和 0.9.7 内置的 FlClashCore。下载地址与 SHA-256 固定在 [tests/clients.lock.json](tests/clients.lock.json)。仅解包并运行 Linux 核心，不安装桌面应用。

~~~sh
python3 tests/clash_smoke.py paray:lite
python3 tests/clash_smoke.py paray:lite --long
~~~

三款客户端并行连接同一候选服务端，各自使用独立的回环端口、TLS 证书指纹和 HTTP/2 转 HTTP/1.1 代理。配置取自上面的 Cloudflare-Tunnel 节点。短测校验 2 MiB 回显，长测校验 10 MiB 上传摘要，并核实每个客户端实际通过代理的字节数和至少 2560 个 POST。长测沿用 4 KiB 分片上限和 100 ms 响应延迟，100 KiB/s 是上传限速上限，串行等待响应的内核允许用时最多 600 秒。结果仅覆盖本地内核互通，不包含图形界面、移动端 VPN 或真实 Tunnel。

#### 默认分片吞吐和低内存持续传输

PR 的 `xhttp-perf` 在独立的 amd64 和 arm64 运行器上分别测试三个 Linux 内核。服务端为本次 PR 的 lite 镜像，使用上面的 HTTP/2 转 HTTP/1.1 代理。客户端沿用示例中的 `packet-up`，不覆盖分片大小。可将下列命令中的 `mihomo-1.19.32` 换成 `flclash-0.9.6` 或 `flclash-0.9.7`。

~~~sh
python3 tests/xhttp_perf.py paray:lite mihomo-1.19.32
python3 tests/xhttp_perf.py paray:lite mihomo-1.19.32 --memory-mib 128
python3 tests/xhttp_perf.py paray:lite mihomo-1.19.32 --memory-mib 64
~~~

- 吞吐测试不限制速率，先上传再下载，每个方向各传 3 次 32 MiB。以有效载荷除以 curl 总耗时，取中位数。分别测量无额外延迟和每个 POST 响应延迟 100 ms 的情况，后者仅模拟回包等待时间。记录代理实际收到的最大 POST 请求体，运行器间的差异会影响结果。
- 持续测试仅限制服务端容器，使用 cgroup v2、1 核、指定的内存上限和零交换空间。上传和下载并发进行，每个方向各 192 MiB，curl 各限速 1 MiB/s，要求两条传输各持续至少 180 秒。每 10 秒采样容器内存并检查健康状态，分别记录容器内存峰值和 Xray 进程峰值 RSS。出现 OOM、重启或传输错误时测试失败。
- 所有传输禁用重试，校验 SHA-256 和代理双向字节数。测试结果写入 Actions 摘要和日志中的 `BENCH` 行。回环测试不启动 cloudflared，客户端、TLS 代理和数据源均在受限容器之外。真实 PaaS 和 Tunnel 仍需另测。
