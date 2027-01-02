"""Synthetic stand-ins for the tools agent-os calls, for ``scripts/demo.sh``.

python -m agent_os.demo orca <args>            a synthetic ``orca``
python -m agent_os.demo end-run                the bot's run is over
python -m agent_os.demo gh <scenario> <args>   a synthetic ``gh``
python -m agent_os.demo claude <args>          a synthetic ``claude -p``

Automation runs are kept in the file ``$DEMO_RUNS``. While it does not exist,
starting one fails as if Orca were closed.
"""

import json
import os
import sys
from pathlib import Path

from agent_os.demo import FakeAutomations, FakeGh, fake_claude, fake_orca

if __name__ == "__main__":
    tool, *args = sys.argv[1:]
    if tool == "gh":
        print(FakeGh(args[0])(args[1:]))
    elif tool == "claude":
        print(json.dumps(fake_claude(sys.stdin.read())))
    elif tool == "orca" and args[0] == "bot":
        args.remove("--json")
        print(json.dumps({"ok": True, "result": fake_orca(args)}))
    elif tool in ("orca", "end-run"):
        path = Path(os.environ["DEMO_RUNS"])
        if not path.exists():
            print(json.dumps({"ok": False, "error": {"message": "Orca is not running"}}))
            sys.exit(1)
        automations = FakeAutomations(json.loads(path.read_text()))
        if tool == "orca":
            print(json.dumps({"ok": True, "result": automations(args)}))
        else:
            automations.end()
        path.write_text(json.dumps(automations.runs))
    else:
        sys.exit(f"unknown tool {tool!r}")
