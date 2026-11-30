"""
Run a Sceptic audit from a Python script, without the `sceptic` command.

Usage (from the repository root, with the virtual environment active):
    python run_audit.py sample_code.py
    python run_audit.py backend --json report.json
    python run_audit.py sample_code.py --langfuse     # ask for any missing Langfuse setting

Tracing: set LANGFUSE_PUBLIC_KEY, LANGFUSE_SECRET_KEY and LANGFUSE_HOST in the shell before running, or pass
--langfuse to be asked for them. Keys are never stored in this file.

Exit code: 0 for APPROVE, 1 for REQUEST_CHANGES, 2 for BLOCK, 3 for a script or audit error.
"""
import argparse
import getpass
import json
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
for sub in ("", "worker", "backend"):
    path = os.path.join(ROOT, sub) if sub else ROOT
    if path not in sys.path:
        sys.path.insert(0, path)

EXIT_CODES = {"APPROVE": 0, "REQUEST_CHANGES": 1, "BLOCK": 2}


def ask_for_langfuse_settings() -> None:
    """Fills in any missing Langfuse setting from the keyboard. The secret key is typed without echo."""
    if not os.getenv("LANGFUSE_PUBLIC_KEY"):
        os.environ["LANGFUSE_PUBLIC_KEY"] = input("Langfuse public key (pk-lf-...): ").strip()
    if not os.getenv("LANGFUSE_SECRET_KEY"):
        os.environ["LANGFUSE_SECRET_KEY"] = getpass.getpass("Langfuse secret key (hidden): ").strip()
    if not (os.getenv("LANGFUSE_HOST") or os.getenv("LANGFUSE_BASE_URL")):
        host = input("Langfuse host [https://us.cloud.langfuse.com]: ").strip()
        os.environ["LANGFUSE_HOST"] = host or "https://us.cloud.langfuse.com"


def tracing_status() -> str:
    have_keys = bool(os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"))
    if os.getenv("SCEPTIC_TRACING", "").strip().lower() in ("off", "false", "0", "no"):
        return "OFF (SCEPTIC_TRACING is set to off)"
    if not have_keys:
        return "OFF (LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are not both set in this shell)"
    host = os.getenv("LANGFUSE_HOST") or os.getenv("LANGFUSE_BASE_URL") or "https://cloud.langfuse.com"
    return f"ON -> {host}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run a Sceptic audit on a file or folder.")
    parser.add_argument("path", nargs="?", default="sample_code.py", help="File or folder to audit (default: sample_code.py)")
    parser.add_argument("--json", metavar="FILE", help="Also save the full report as JSON to FILE")
    parser.add_argument("--langfuse", action="store_true", help="Ask for any missing Langfuse setting")
    parser.add_argument("--quiet", action="store_true", help="Do not print progress lines")
    args = parser.parse_args()

    if args.langfuse:
        ask_for_langfuse_settings()

    target = os.path.abspath(args.path)
    if not os.path.exists(target):
        print(f"Path not found: {target}", file=sys.stderr)
        return 3

    # Imported after the environment is set, so tracing sees the Langfuse settings.
    import tracing
    from audit_models import render_markdown
    from audit_service import AuditService

    print(f"Target : {target}")
    print(f"Tracing: {tracing_status()}")

    def progress(stage: str, message: str) -> None:
        if not args.quiet:
            print(f"  [{stage}] {message}")

    try:
        report = AuditService().audit_path(target, progress)
    except Exception as exc:  # noqa: BLE001 - report any failure as a script error
        print(f"Audit failed: {exc}", file=sys.stderr)
        return 3
    finally:
        tracing.shutdown()  # send queued trace data before the process exits

    print()
    print(render_markdown(report))

    if args.json:
        with open(args.json, "w", encoding="utf-8") as handle:
            json.dump(report, handle, indent=2, default=str)
        print(f"\nFull report saved to {os.path.abspath(args.json)}")

    return EXIT_CODES.get(str(report.get("recommendation", "")).upper(), 3)


if __name__ == "__main__":
    sys.exit(main())
