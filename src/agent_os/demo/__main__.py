"""``python -m agent_os.demo orca <args>``: a synthetic CLI to put in config.toml."""

import json
import sys

from agent_os.demo import fake_orca

if __name__ == "__main__":
    tool, *args = sys.argv[1:]
    if tool != "orca":
        sys.exit(f"unknown tool {tool!r}")
    args.remove("--json")
    print(json.dumps({"ok": True, "result": fake_orca(args)}))
