"""Synthetic stand-ins for the tools agent-os calls, for ``scripts/demo.sh``.

python -m agent_os.demo orca <args>            a synthetic ``orca``
python -m agent_os.demo gh <scenario> <args>   a synthetic ``gh``
python -m agent_os.demo receiver <port>        prints the webhook calls it gets
"""

import json
import sys
from http.server import BaseHTTPRequestHandler, HTTPServer

from agent_os.demo import FakeGh, fake_claude, fake_orca


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self) -> None:
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        body["id"] = "<id>"
        print("webhook call: " + json.dumps(body, indent=2), flush=True)
        self.send_response(202)
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


if __name__ == "__main__":
    tool, *args = sys.argv[1:]
    if tool == "orca":
        args.remove("--json")
        print(json.dumps({"ok": True, "result": fake_orca(args)}))
    elif tool == "gh":
        print(FakeGh(args[0])(args[1:]))
    elif tool == "claude":
        print(json.dumps(fake_claude(sys.stdin.read())))
    elif tool == "receiver":
        HTTPServer(("127.0.0.1", int(args[0])), Receiver).serve_forever()
    else:
        sys.exit(f"unknown tool {tool!r}")
