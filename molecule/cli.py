"""Start-up: parse options, prepare storage, run one-shot imports or serve the library."""
from __future__ import annotations

import getpass
import os
import re
import sqlite3
import sys
from pathlib import Path

from . import BUILD, config, crawl, db, sources, web


def _env(*names):
    """The first of these environment variables that is set at all (an empty value counts)."""
    return next((os.environ[name] for name in names if name in os.environ), None)


def prompt_secrets(parser_error) -> tuple[str, str]:
    password = _env("MOLECULE_PASSWORD", "WATCHROOM_PASSWORD")
    if password is None:
        password = getpass.getpass("Library password: ")
    pin = _env("MOLECULE_PIN", "WATCHROOM_PIN")
    if pin is None:
        pin = getpass.getpass("private PIN (blank disables the section): ")
    if not password or ":" in password:
        parser_error("Use a nonempty library password without colons.")
    if pin and not re.fullmatch(r"[0-9]{4,12}", pin):
        parser_error("Use a PIN of 4 to 12 digits.")
    return password, pin


def run_import() -> int:
    try:
        count, skipped = crawl.run_import(config.settings)
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"private import failed ({type(error).__name__}). Check the source and format.", file=sys.stderr)
        return 1
    print(f"Imported or updated {count} titles in the private library.")
    return 1 if skipped else 0


def main(argv=None, base_dir: Path | None = None) -> int:
    cfg = config.parse_args(argv, base_dir=base_dir)
    config.settings = cfg
    # Modules read ``config.settings`` at call time, so rebinding the attribute is enough.
    for root in cfg.roots:
        root.mkdir(parents=True, exist_ok=True)
    db.init_schema()
    if cfg.is_import_run:
        return run_import()

    tls = cfg.tls_context()
    if tls is None and cfg.host != "localhost":
        import ipaddress
        try:
            local_only = ipaddress.ip_address(cfg.host).is_loopback
        except ValueError:
            local_only = False
        if not local_only:
            config.build_parser().error("Network access requires --tls-cert and --tls-key. Use 127.0.0.1 for local HTTP.")
    password, pin = prompt_secrets(config.build_parser().error)
    app = web.AppState(password=password, pin=pin, tmdb_token=os.getenv("TMDB_TOKEN"), tls=tls is not None,
                       host=cfg.host, extra_hosts=tuple(cfg.allow_host))
    server = web.make_server(app, cfg.host, cfg.port, tls)
    with server:
        print(f'Molecule is listening on {"https" if tls else "http"}://{cfg.host}:{server.server_address[1]}. '
              "Sign in as owner. Press Ctrl+C to stop.", flush=True)
        print(f"Molecule build {BUILD} | {cfg.base_dir}", flush=True)
        if pin:
            with db.connect() as conn:
                conn.execute("UPDATE auto_sources SET next_run=0,status='Queued after update' WHERE status=?",
                             ("Could not finish checking this site (ModuleNotFoundError). Will retry.",))
            sources.start_workers(cfg.scan_workers)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            print("\nMolecule stopped.")
    return 0
