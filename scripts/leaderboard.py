"""Build the static leaderboard page from committed eval JSON (ADR 0018).

uv run python scripts/leaderboard.py
uv run python scripts/leaderboard.py --check
"""

from __future__ import annotations

import sys

from conductor.leaderboard import PAGE, build


def main(argv: list[str]) -> int:
    page = build()
    if "--check" in argv:
        current = PAGE.read_text(encoding="utf-8") if PAGE.exists() else ""
        if current != page:
            print(f"{PAGE} is stale: run uv run python scripts/leaderboard.py", file=sys.stderr)
            return 1
        print(f"{PAGE} is current")
        return 0
    PAGE.parent.mkdir(parents=True, exist_ok=True)
    PAGE.write_text(page, encoding="utf-8")
    print(f"wrote {PAGE}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
