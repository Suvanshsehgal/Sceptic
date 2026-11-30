"""
Rollback executor for the demo shop, run by the Rollback agent through ROLLBACK_COMMAND:

    ROLLBACK_COMMAND="python /app/backend/switch_release.py {commit_sha}"

It asks the shop router to send traffic to the release with that commit. A non-zero exit code makes the Rollback
agent record the rollback as FAILED.
"""
import os
import sys

import httpx


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: switch_release.py <commit_sha>", file=sys.stderr)
        return 2
    router = os.getenv("SHOP_ROUTER_URL", "http://shop-router:8000").rstrip("/")
    try:
        resp = httpx.post(
            f"{router}/admin/switch",
            json={"commit_sha": sys.argv[1]},
            headers={"X-Switch-Token": os.getenv("SHOP_SWITCH_TOKEN", "")},
            timeout=10,
        )
        resp.raise_for_status()
    except httpx.HTTPError as exc:
        print(f"Could not switch release: {exc}", file=sys.stderr)
        return 1
    print(f"Traffic switched to {sys.argv[1]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
