"""Local TLS termination for the documented client examples."""

import asyncio
from contextlib import contextmanager
from pathlib import Path
import ssl
import subprocess
import threading


async def forward(reader, writer):
    try:
        while chunk := await reader.read(65536):
            writer.write(chunk)
            await writer.drain()
    except ConnectionError:
        pass
    finally:
        writer.close()


async def relay(reader, writer):
    upstream, origin = await asyncio.open_connection("127.0.0.1", 8488)
    await asyncio.gather(forward(reader, origin), forward(upstream, writer))


@contextmanager
def ingress(directory, hostname, *, h1_origin=False, delay_ms=0):
    cert, key = directory / "cert.pem", directory / "key.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
        "-subj", f"/CN={hostname}", "-addext", f"subjectAltName=DNS:{hostname}",
        "-keyout", key, "-out", cert,
    ], check=True, stderr=subprocess.DEVNULL)
    if h1_origin:
        bridge = Path(__file__).with_name("h1_origin.mjs")
        with subprocess.Popen(["node", bridge, cert, key, str(delay_ms)],
                              stdout=subprocess.PIPE, text=True) as proc:
            try:
                line = proc.stdout.readline()
                if not line:
                    raise RuntimeError("Local HTTP/1.1 bridge failed to start")
                yield int(line)
            finally:
                proc.terminate()
        return
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    context.set_alpn_protocols(["h2"])
    loop = asyncio.new_event_loop()
    server = loop.run_until_complete(asyncio.start_server(relay, "127.0.0.1", 0, ssl=context))
    worker = threading.Thread(target=loop.run_forever, daemon=True)
    worker.start()
    try:
        yield server.sockets[0].getsockname()[1]
    finally:
        loop.call_soon_threadsafe(loop.stop)
        worker.join()
        server.close()
        pending = asyncio.all_tasks(loop)
        for task in pending:
            task.cancel()
        if pending:
            loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
        loop.run_until_complete(server.wait_closed())
        loop.close()
