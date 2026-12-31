"""Probe an unprivileged loopback listener. No credentials or filesystem writes."""

import http.client
import json
import subprocess
import sys

host, port = json.load(sys.stdin)
assert host in ("127.0.0.1", "::1") and 0 < port <= 65535
addresses = []
for command, column in [(["ss", "-H", "-lnt"], 3), (["netstat", "-lnt"], 3)]:
    try:
        table = subprocess.check_output(command, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        continue
    for line in table.splitlines():
        fields = line.split()
        if len(fields) > column and fields[column].endswith(":" + str(port)):
            addresses.append(fields[column].rsplit(":", 1)[0].strip("[]"))
    break


def request(path, body=None):
    conn = http.client.HTTPConnection(host, port, timeout=5)
    try:
        conn.request(
            "GET" if body is None else "POST",
            path,
            body,
            {
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            },
        )
        reply = conn.getresponse()
        return reply.status, reply.read(65536)
    finally:
        conn.close()


status, raw = request("/mcp/", '{"jsonrpc":"2.0","id":1,"method":"tools/list"}')
print(
    json.dumps(
        [
            host in addresses
            and all(item in ("127.0.0.1", "::1") for item in addresses),
            status == 200 and json.loads(raw)["result"]["tools"] == [],
            request("/api/v1/system/info")[0] == 404,
        ]
    )
)
