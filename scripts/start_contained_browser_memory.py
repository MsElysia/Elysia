#!/usr/bin/env python3
"""
Contained startup entry for Windows browser-memory acceptance.

Starts a real GuardianCore with disposable-root containment. Does not retarget
the desktop launcher. Dashboard auto-start defaults to off; Codex may enable UI
for independent browser acceptance after containment checks pass.

Example:
  set ELYSIA_DISPOSABLE_ROOT=C:\\Users\\Owner\\Project guardian\\.worktrees\\dev-pr159-windows-browser-memory\\tmp\\disposable-acceptance
  set PYTHONDONTWRITEBYTECODE=1
  set TEMP=%ELYSIA_DISPOSABLE_ROOT%\\temp
  set TMP=%TEMP%
  python scripts/start_contained_browser_memory.py --disposable-root "%ELYSIA_DISPOSABLE_ROOT%"
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))


def _cli_delivery_identity() -> dict:
    """Report checkout identity when available, never a historical patch claim."""
    identity = {
        "application_base_sha": None,
        "delivery_commit": None,
        "delivery_status": "unavailable",
        "delivery_tree_clean": False,
        "exact_verified_delivery": False,
    }
    try:
        from pilot.pilot_paths import APPLICATION_BASE_SHA
        identity["application_base_sha"] = APPLICATION_BASE_SHA
        from pilot.pilot_identity import read_delivery_identity

        observed = read_delivery_identity(_ROOT)
        for key in identity:
            if key in observed:
                identity[key] = observed[key]
    except Exception:
        # The Windows identity helper or local git may be unavailable (e.g.
        # an exported source snapshot). Identity absence is not startup failure.
        pass
    return identity


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Contained Guardian startup for browser-memory acceptance")
    parser.add_argument(
        "--disposable-root",
        default=os.environ.get("ELYSIA_DISPOSABLE_ROOT", ""),
        help="Writable disposable root (or set ELYSIA_DISPOSABLE_ROOT)",
    )
    parser.add_argument(
        "--enable-ui",
        action="store_true",
        help="Construct UIControlPanel (does not listen unless --auto-start-ui)",
    )
    parser.add_argument(
        "--auto-start-ui",
        action="store_true",
        help="Bind/start the dashboard (Codex browser acceptance only; not for containment tests)",
    )
    parser.add_argument("--ui-host", default="127.0.0.1")
    parser.add_argument("--ui-port", type=int, default=5000)
    parser.add_argument(
        "--json-status",
        action="store_true",
        help="Print a JSON status blob after startup and exit 0 (no server loop)",
    )
    parser.add_argument(
        "--keep-alive",
        action="store_true",
        help="Keep process alive until Ctrl+C (for Codex browser session)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    if not args.disposable_root:
        print(
            "ERROR: pass --disposable-root or set ELYSIA_DISPOSABLE_ROOT to a writable "
            "acceptance workspace. Refusing to start without an explicit disposable root.",
            file=sys.stderr,
        )
        return 2

    os.environ.setdefault("PYTHONDONTWRITEBYTECODE", "1")
    disposable = Path(args.disposable_root)
    disposable.mkdir(parents=True, exist_ok=True)
    temp = disposable / "temp"
    temp.mkdir(parents=True, exist_ok=True)
    os.environ["TEMP"] = str(temp)
    os.environ["TMP"] = str(temp)

    from project_guardian.contained_startup import (
        ContainedStartupError,
        start_contained_guardian,
    )
    from project_guardian.guardian_singleton import reset_singleton

    # For keep-alive pilot runs: acquire the lifetime exclusion mutex BEFORE any
    # UI/listener is started, then publish lifetime.ready for the launcher claim.
    exclusion_hold = None
    if args.keep_alive:
        pilot_dir = Path(__file__).resolve().parents[1] / "pilot"
        if str(pilot_dir) not in sys.path:
            sys.path.insert(0, str(pilot_dir))
        from pilot_exclusion import try_acquire_exclusion, write_lifetime_ready

        exclusion_hold, mutex_reason = try_acquire_exclusion(
            data_root=disposable, timeout_ms=120_000
        )
        if exclusion_hold is None:
            print(
                f"ERROR: refusing to start UI — could not acquire pilot exclusion "
                f"mutex ({mutex_reason}).",
                file=sys.stderr,
            )
            return 3
        write_lifetime_ready(data_root=disposable)

    try:
        guardian, config = start_contained_guardian(
            disposable,
            ui_enabled=bool(args.enable_ui or args.auto_start_ui),
            ui_auto_start=bool(args.auto_start_ui),
            ui_host=args.ui_host,
            ui_port=args.ui_port,
        )
    except ContainedStartupError as e:
        print(f"CONTAINED_STARTUP_FAILED: {e}", file=sys.stderr)
        if exclusion_hold is not None:
            exclusion_hold.release()
        return 1

    panel = getattr(guardian, "ui_panel", None)
    status = {
        "ok": True,
        "ok_scope": "core_startup",
        **_cli_delivery_identity(),
        "contained_startup": True,
        "disposable_root": str(Path(config["disposable_root"]).resolve()),
        "memory_filepath": config["memory_filepath"],
        "autonomy_enabled": guardian._load_autonomy_config().get("enabled", True),
        "ui_enabled": bool(config.get("ui_config", {}).get("enabled")),
        "ui_auto_start": bool(config.get("ui_config", {}).get("auto_start")),
        "ui_panel_present": panel is not None,
        "dashboard_ready": bool(panel is not None and panel.is_ready()),
        "skip_api_key_load": bool(config.get("_skip_api_key_load")),
        "external_storage_skipped": bool(config.get("_test_skip_external_storage")),
        "background_workers": bool(config.get("start_background_workers")),
        "security_note": "privileged routes (execute-cycle, autonomy configure, dream-cycle, learning/start) require dashboard-operator auth + enabled/contained checks; other legacy control routes may remain open — do not declare the entire dashboard secure.",
    }

    if args.json_status or not args.keep_alive:
        print(json.dumps(status, indent=2))
        if not args.keep_alive:
            if hasattr(guardian, "shutdown"):
                try:
                    guardian.shutdown()
                except Exception:
                    pass
            reset_singleton()
            return 0

    print(json.dumps(status, indent=2))
    print("Contained Guardian running. Ctrl+C or pilot shutdown.request to stop.", flush=True)

    try:
        pilot_dir = Path(__file__).resolve().parents[1] / "pilot"
        if str(pilot_dir) not in sys.path:
            sys.path.insert(0, str(pilot_dir))
        from pilot_identity import read_shutdown_request

        expected_token = (os.environ.get("ELYSIA_PILOT_SHUTDOWN_TOKEN") or "").strip()
        marker = (os.environ.get("ELYSIA_PILOT_MARKER") or "").strip()

        import time

        while True:
            if expected_token and marker:
                req = read_shutdown_request()
                if req is None:
                    req_path = disposable / "runtime" / "shutdown.request"
                    if req_path.is_file():
                        try:
                            req = json.loads(req_path.read_text(encoding="utf-8"))
                        except (OSError, json.JSONDecodeError):
                            req = None
                if (
                    isinstance(req, dict)
                    and req.get("shutdown_token") == expected_token
                    and req.get("marker") == marker
                ):
                    print("Pilot shutdown.request accepted; stopping contained Guardian...", flush=True)
                    break
            time.sleep(0.5)
    except KeyboardInterrupt:
        print("Shutting down contained Guardian...", flush=True)
    finally:
        # Persist continuity checkpoints for dirty conversations before exit.
        try:
            from project_guardian.conversation_continuity import (
                ConversationStore,
                resolve_conversation_root,
            )

            conv_root = resolve_conversation_root(config["disposable_root"])
            store = ConversationStore(conv_root)
            for row in store.list_conversations():
                cid = row.get("conversation_id")
                if isinstance(cid, str):
                    try:
                        store.shutdown_checkpoint_if_dirty(cid)
                    except Exception:
                        pass
        except Exception:
            pass
        if exclusion_hold is not None:
            try:
                exclusion_hold.release()
            except Exception:
                pass
        if hasattr(guardian, "shutdown"):
            try:
                guardian.shutdown()
            except Exception:
                pass
        reset_singleton()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
