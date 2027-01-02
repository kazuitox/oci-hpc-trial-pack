"""Relay OCI TLS across the sandbox boundary without exposing Controller networking."""
from contextlib import ExitStack
import os
import runpy
import select
import socket
import socketserver
import subprocess
import sys
import threading


OCI_HOST = "inference.generativeai.us-chicago-1.oci.oraclecloud.com"
PROXY_PORT = 18080
SOCKET = "/run/oci-hpc-ai/inference.sock"


def relay(left, right):
    routes = {left: right, right: left}
    while routes:
        readable, _, _ = select.select(list(routes), [], [], 300)
        if not readable:
            return
        for source in readable:
            target = routes[source]
            data = source.recv(65536)
            if data:
                target.sendall(data)
            else:
                del routes[source]
                target.shutdown(socket.SHUT_WR)


class InferenceTunnel(socketserver.BaseRequestHandler):
    """The Controller side always opens TLS transport to the single OCI endpoint."""

    def handle(self):
        with socket.create_connection((OCI_HOST, 443), timeout=15) as upstream:
            upstream.settimeout(None)
            relay(self.request, upstream)


class ConnectProxy(socketserver.StreamRequestHandler):
    """The sandbox side accepts CONNECT only for the configured OCI endpoint."""

    def handle(self):
        self.connection.settimeout(15)
        request_line = self.rfile.readline(4096).split()
        if len(request_line) != 3 or request_line[:2] != [
            b"CONNECT", f"{OCI_HOST}:443".encode(),
        ]:
            self.wfile.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\n\r\n")
            return
        for _ in range(30):
            header = self.rfile.readline(4096)
            if header == b"\r\n":
                break
            if not header.endswith(b"\r\n"):
                return
        else:
            return
        with socket.socket(socket.AF_UNIX) as upstream:
            upstream.connect(SOCKET)
            self.connection.settimeout(None)
            self.wfile.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            relay(self.connection, upstream)

    # Do not read ahead into the TLS byte stream.
    rbufsize = 0


def verify_isolation():
    host_netns = os.environ.pop("HPC_AI_HOST_NETNS", "")
    if not host_netns or os.readlink("/proc/self/ns/net") == host_netns:
        sys.exit("Refusing to start Grok Build without a separate network namespace.")
    if os.getuid() == 0 or any(
        not os.statvfs(path).f_flag & os.ST_RDONLY for path in (".", "live-status")
    ):
        sys.exit("Refusing to start Grok Build without a non-root, read-only workspace.")
    if any(os.path.lexists(path) for path in (
        "/home", "/root", "/opt/oci-hpc", "/opt/oci-hpc-ai", "/etc/slurm",
        "/nfs", "/shared", "/data", "/scratch", "/var/spool", "/run/munge",
    )):
        sys.exit("Refusing to start Grok Build with a Controller data path exposed.")


def run_cli(arguments):
    verify_isolation()
    subprocess.run([
        "/bin/sh", "-c", 'for program in env cat sleep rm; do command -p -v "$program" >/dev/null || exit 1; done',
    ], check=True)
    with ExitStack() as resources:
        proxy = resources.enter_context(socketserver.ThreadingTCPServer(("127.0.0.1", PROXY_PORT), ConnectProxy))
        proxy.daemon_threads = True
        if os.environ.pop("HPC_AI_OCI_COST", "") == "1":
            cost = resources.enter_context(runpy.run_path("/runtime/oci-cost.py")["start"]())
            threading.Thread(target=cost.serve_forever, daemon=True).start()
            resources.callback(cost.shutdown)
        threading.Thread(target=proxy.serve_forever, daemon=True).start()
        try:
            return subprocess.call(arguments)
        finally:
            proxy.shutdown()


if __name__ == "__main__":
    sys.exit(run_cli(sys.argv[1:]))
