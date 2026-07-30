"""macOS 호스트에서 실행하는 단순 TCP 포워더.

Docker 컨테이너가 사내망 Grafana 에 접근하려면 호스트의 라우팅을 빌려야 한다.
이 스크립트는 호스트의 127.0.0.1:8443 으로 들어오는 TCP 를
grafana.pet-friends.co.kr:443 으로 그대로 중계한다. (raw bytes — HTTPS/SNI/TLS 종단 무관)

사용:
    uv run python scripts/host_proxy.py
    # 또는 stdlib 만 쓰므로 그냥:
    python3 scripts/host_proxy.py

Docker compose 측 설정:
    services.monitoring:
      extra_hosts:
        - "grafana.pet-friends.co.kr:host-gateway"
      environment:
        GRAFANA_BASE_URL: "https://grafana.pet-friends.co.kr:8443"
"""

from __future__ import annotations

import os
import socket
import threading
import sys


LISTEN_HOST = os.environ.get("PROXY_LISTEN_HOST", "0.0.0.0")  # host-gateway 도 도달 가능해야 함
LISTEN_PORT = int(os.environ.get("PROXY_LISTEN_PORT", "8443"))
TARGET_HOST = os.environ.get("PROXY_TARGET_HOST", "grafana.pet-friends.co.kr")
TARGET_PORT = int(os.environ.get("PROXY_TARGET_PORT", "443"))


def _pipe(src: socket.socket, dst: socket.socket, label: str) -> None:
    try:
        while True:
            data = src.recv(65536)
            if not data:
                break
            dst.sendall(data)
    except (ConnectionResetError, BrokenPipeError, OSError):
        pass
    finally:
        try:
            dst.shutdown(socket.SHUT_WR)
        except OSError:
            pass


def _handle(client: socket.socket, addr) -> None:
    try:
        upstream = socket.create_connection((TARGET_HOST, TARGET_PORT), timeout=15)
    except OSError as e:
        print(f"[!] {addr} -> {TARGET_HOST}:{TARGET_PORT} 연결 실패: {e}", flush=True)
        client.close()
        return
    print(f"[+] {addr} → {TARGET_HOST}:{TARGET_PORT}", flush=True)
    t1 = threading.Thread(target=_pipe, args=(client, upstream, "c->s"), daemon=True)
    t2 = threading.Thread(target=_pipe, args=(upstream, client, "s->c"), daemon=True)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    client.close()
    upstream.close()


def main() -> int:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        srv.bind((LISTEN_HOST, LISTEN_PORT))
    except OSError as e:
        print(f"[X] bind 실패 {LISTEN_HOST}:{LISTEN_PORT} — {e}", file=sys.stderr)
        return 1
    srv.listen(64)
    print(
        f"[*] TCP forward {LISTEN_HOST}:{LISTEN_PORT} → {TARGET_HOST}:{TARGET_PORT}\n"
        f"    (Ctrl+C 로 종료. Docker 컨테이너가 이 포트로 연결하도록 docker-compose.yml 설정 필요)",
        flush=True,
    )
    try:
        while True:
            client, addr = srv.accept()
            threading.Thread(target=_handle, args=(client, addr), daemon=True).start()
    except KeyboardInterrupt:
        print("\n[!] 종료")
        return 0
    finally:
        srv.close()


if __name__ == "__main__":
    raise SystemExit(main())
