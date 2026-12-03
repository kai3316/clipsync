"""Python business process for the Tauri desktop host."""

import argparse
import logging
import sys

from internal.adapters.sidecar.rpc import RpcServer, encode_frame
from internal.application.bootstrap import SidecarApplication
from internal.application.errors import ApplicationError
from internal.data.logs import set_file_log_level, setup_file_logging


def _fatal(error: dict) -> None:
    try:
        sys.stdout.buffer.write(encode_frame({"type": "fatal", "error": error}))
        sys.stdout.buffer.flush()
    except (OSError, ValueError):
        # The parent may already have closed its pipe during startup or exit.
        pass


def _shutdown(app) -> bool:
    for _ in range(2):
        try:
            if app.lifecycle.stop() is not False:
                return True
        except Exception:
            logging.error("Sidecar resource cleanup failed")
    logging.error("Sidecar cleanup incomplete after bounded retries")
    return False


def _recover() -> int:
    """Move damaged data aside, once, and report what moved.

    A separate mode rather than an RPC method because the damage this repairs is
    exactly what stops the sidecar from starting, so there is no session to
    carry the request.  Emits one frame and exits: `fatal` when the pass itself
    failed, otherwise `recovered` with one entry per artifact that moved — an
    empty list meaning the directory was already usable.

    Before anything is renamed, the directory's stores are copied verbatim into
    ``backups/pre-repair-<stamp>/`` so the originals survive a user cleaning up
    the ``.corrupt-*`` files.  The snapshot is reported alongside the moved
    artifacts; a failure to copy does not stop the repair (see
    ``snapshot_before_repair``).
    """
    from internal.data.recovery import inspect, quarantine, snapshot_before_repair

    try:
        findings = inspect()
        snapshot = (
            snapshot_before_repair(findings=findings)
            if findings
            else {"path": None, "files": 0, "error": None}
        )
        items = quarantine()
    except Exception:
        logging.error("Data recovery failed", exc_info=True)
        _fatal({
            "code": "RECOVERY_FAILED",
            "message": "Could not repair the data directory",
            "retryable": False,
        })
        return 2
    sys.stdout.buffer.write(
        encode_frame({"type": "recovered", "items": items, "snapshot": snapshot})
    )
    sys.stdout.buffer.flush()
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--history-only", action="store_true",
        help="Isolated history/IPC verification: no LAN runtime and no background services",
    )
    parser.add_argument(
        "--recover", action="store_true",
        help="Move damaged configuration, identity or history aside, then exit",
    )
    args = parser.parse_args(argv)
    # The log view reads a file, so the process it reads about has to write one:
    # stderr alone is a pipe the parent drains and forgets, which left every log
    # view in the new desktop showing an empty list over a file nothing created.
    setup_file_logging()
    if args.recover:
        return _recover()
    app = None
    result = 0
    try:
        runtime_factory = None
        if not args.history_only:
            from internal.infrastructure.runtime.lan import LanRuntime

            runtime_factory = LanRuntime
        # Not only the LAN runtime: the periodic update check is a background
        # service as well, and it reaches the network on its very first tick.
        # Leaving it running made this mode's promise false, and left an HTTPS
        # request in flight over the process's exit.
        app = SidecarApplication(
            runtime_factory=runtime_factory,
            update_checks=not args.history_only,
            auto_backups=not args.history_only,
        )
        app.lifecycle.start()
        # The file handler is opened before the config exists -- startup failures
        # have to land somewhere -- so the configured level is applied once the
        # application has loaded it.  ``getattr`` because the entrypoint tests
        # drive this function with a lifecycle-only stub.
        config = getattr(app, "config", None)
        if config is not None:
            set_file_log_level(getattr(config, "log_level", ""))
        result = RpcServer(app, sys.stdin.buffer, sys.stdout.buffer).serve()
    except ApplicationError as exc:
        _fatal(exc.as_dict())
        result = 2
    except (BrokenPipeError, KeyboardInterrupt):
        result = 0
    except Exception:
        logging.error("Sidecar startup failed")
        _fatal({
            "code": "STARTUP_FAILED", "message": "Could not start ClipSync", "retryable": False,
        })
        result = 2
    finally:
        if app is not None and not _shutdown(app):
            result = 3
    return result


if __name__ == "__main__":
    import multiprocessing

    multiprocessing.freeze_support()
    raise SystemExit(main())
