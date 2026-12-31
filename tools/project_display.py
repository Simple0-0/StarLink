"""Project read-only presentation facts from the server's immutable artifacts."""

import argparse
import hashlib
import json
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
DEST = BASE / "python/multi_agent_mcp/interfaces/desktop/display.json"


def projection():
    digests = {}

    def load(name):
        p = BASE / "domain" / "protocol" / (name + ".json")
        data = p.read_bytes()
        digests[name] = hashlib.sha256(data).hexdigest()
        return json.loads(data)

    specs = load("drivers")
    env = load("environment")
    return {
        "codec": 1,
        "sources": digests,
        "modes": {
            name: {"all": row["modes"], "safe": row["safe"]}
            for name, row in specs.items()
        },
        "dangerous": env["dangerous"],
        "default_live_sessions": env["default_live_sessions"],
        "maximum_live_sessions": env["maximum_live_sessions"],
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    data = json.dumps(projection(), indent=2, ensure_ascii=False) + "\n"
    if args.check:
        if DEST.read_text(encoding="utf8") != data:
            raise SystemExit("Rebuild the read-only driver projection.")
    else:
        DEST.write_text(data, encoding="utf8", newline="\n")
