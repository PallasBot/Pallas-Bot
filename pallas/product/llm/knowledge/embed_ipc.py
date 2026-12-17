"""Local-only, authenticated JSON transport for the embedding worker."""

import hmac
import json
import os
import secrets
import socket
import socketserver
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

from pallas.core.foundation.paths import DATA_ROOT

ENDPOINT = DATA_ROOT / "pallas_embed" / "run" / "endpoint.json"
HOST = "127.0.0.1"


def ready_model() -> str | None:
    try:
        _, _, pid, model = json.loads(ENDPOINT.read_text())
        from pallas.console.cli.process_util import pid_alive

        return model if isinstance(pid, int) and pid_alive(pid) else None
    except (OSError, ValueError):
        return None


def publish_endpoint(port: int, key: bytes, model: str) -> None:
    ENDPOINT.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=ENDPOINT.parent, mode="w", delete=False) as tmp:
        json.dump([port, key.hex(), os.getpid(), model], tmp)
    Path(tmp.name).replace(ENDPOINT)


@contextmanager
def server(model, embed, *, warmed=True):
    key = secrets.token_bytes(32)

    class Handler(socketserver.StreamRequestHandler):
        timeout = 2

        def handle(self):
            nonlocal warmed
            try:
                nonce = self.rfile.read(32)
                self.wfile.write(hmac.digest(key, b"server" + nonce, "sha256"))
                challenge = secrets.token_bytes(32)
                self.wfile.write(challenge)
                if not hmac.compare_digest(self.rfile.read(32), hmac.digest(key, challenge, "sha256")):
                    return
                job = json.loads(self.rfile.readline(16 << 20))
                if job["model"] != model:
                    reply = {"error": "模型已变更，请重启 Bot 加载新模型"}
                else:
                    try:
                        reply = {"vectors": embed(job["texts"])}
                        if not warmed:
                            publish_endpoint(self.server.server_address[1], key, model)
                            warmed = True
                    except Exception as exc:
                        reply = {"error": f"模型加载或推理失败（{type(exc).__name__}），请检查模型名称和下载网络后重试"}
                self.wfile.write(json.dumps(reply).encode() + b"\n")
            except (OSError, ValueError, KeyError):
                return

    with socketserver.TCPServer((HOST, 0), Handler) as worker:
        worker.timeout = 0.5
        publish_endpoint(worker.server_address[1], key, model if warmed else "")
        try:
            yield worker
        finally:
            ENDPOINT.unlink(missing_ok=True)


def request_embeddings(texts: list[str], *, model: str, timeout_sec: float) -> list[list[float]]:
    port, secret, _, _ = json.loads(ENDPOINT.read_text())
    key = bytes.fromhex(secret)
    with socket.create_connection((HOST, port), timeout=timeout_sec) as conn, conn.makefile("rb") as stream:
        nonce = secrets.token_bytes(32)
        conn.sendall(nonce)
        if not hmac.compare_digest(stream.read(32), hmac.digest(key, b"server" + nonce, "sha256")):
            raise ConnectionError("本机向量服务验证失败")
        conn.sendall(hmac.digest(key, stream.read(32), "sha256"))
        conn.sendall(json.dumps({"texts": texts, "model": model}, ensure_ascii=False).encode() + b"\n")
        reply = json.loads(stream.readline())
    if "error" in reply:
        raise RuntimeError(reply["error"])
    return reply["vectors"]
