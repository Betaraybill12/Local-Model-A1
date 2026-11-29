"""Command-line options and the runtime settings every other module reads.

Nothing here runs at import time. ``parse_args`` builds a :class:`Config`, and ``settings`` holds
the active one so modules deep in the crawler can read limits without threading them through.
"""
from __future__ import annotations

import argparse
import ssl
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Config:
    base_dir: Path = field(default_factory=Path.cwd)
    media: Path | None = None
    private_media: Path | None = None
    host: str = "127.0.0.1"
    port: int = 8091
    tls_cert: Path | None = None
    tls_key: Path | None = None
    import_feed: list[str] = field(default_factory=list)
    catalog_page: list[str] = field(default_factory=list)
    include_page_media: bool = False
    discover_sitemap: list[str] = field(default_factory=list)
    watch_path: str | None = None
    discovery_limit: int = 200
    portal_home: str | None = None
    scan_workers: int = 3
    scan_limit: int = 25
    allow_private_hosts: bool = False
    allow_host: list[str] = field(default_factory=list)
    request_timeout: float = 10.0
    retries: int = 2
    data_dir: Path | None = None

    def __post_init__(self):
        self.base_dir = Path(self.base_dir)
        self.data_dir = Path(self.data_dir) if self.data_dir else self.base_dir
        self.media = Path(self.media) if self.media else self.base_dir / "media"
        self.private_media = Path(self.private_media) if self.private_media else self.base_dir / "personal-media"

    @property
    def database(self) -> Path:
        return self.data_dir / "library.sqlite3"

    @property
    def roots(self) -> list[Path]:
        """[public media folder, private media folder], resolved."""
        return [self.media.resolve(), self.private_media.resolve()]

    @property
    def is_import_run(self) -> bool:
        return bool(self.import_feed or self.catalog_page or self.discover_sitemap or self.portal_home)

    def tls_context(self) -> ssl.SSLContext | None:
        if not self.tls_cert:
            return None
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(self.tls_cert, self.tls_key)
        return context


# The active configuration. ``cli.main`` replaces it; tests may assign their own.
settings = Config()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run your personal Molecule server")
    parser.add_argument("--media", type=Path, help="Folder of public media (default: ./media)")
    parser.add_argument("--private-media", type=Path, help="Folder of private media (default: ./personal-media)")
    parser.add_argument("--data-dir", type=Path, help="Where library.sqlite3 lives (default: beside server.py)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8091)
    parser.add_argument("--tls-cert", type=Path, help="Trusted HTTPS certificate with a matching hostname")
    parser.add_argument("--tls-key", type=Path, help="Private key for the HTTPS certificate")
    parser.add_argument("--allow-host", action="append", default=[], metavar="HOSTNAME",
                        help="Extra Host header accepted while listening on loopback (for reverse proxies).")
    parser.add_argument("--import-feed", action="append", default=[], metavar="FILE_OR_HTTPS_URL",
                        help="Import an authorized private JSON feed and exit. Repeat for multiple feeds.")
    parser.add_argument("--catalog-page", action="append", default=[], metavar="HTTPS_URL",
                        help="Catalog a permitted private watch page. Repeat for up to 25 pages.")
    parser.add_argument("--include-page-media", action="store_true",
                        help="Include direct video URLs when the source permits external playback.")
    parser.add_argument("--discover-sitemap", action="append", default=[], metavar="HTTPS_URL",
                        help="Discover watch pages in a permitted sitemap. Repeat for multiple sources.")
    parser.add_argument("--watch-path", metavar="/WATCH/", help="Limit sitemap discovery to this path prefix.")
    parser.add_argument("--discovery-limit", type=int, default=200,
                        help="Maximum discovered watch pages to inspect per run (1-200).")
    parser.add_argument("--portal-home", metavar="HTTPS_URL", help="Map a source homepage and its navigation sections.")
    parser.add_argument("--scan-workers", type=int, choices=(1, 2, 3), default=3,
                        help="Concurrent source scans on distinct hosts (default 3).")
    parser.add_argument("--scan-limit", type=int, default=25,
                        help="Maximum pages an automatic source checks per pass (1-200, default 25).")
    parser.add_argument("--request-timeout", type=float, default=10.0, metavar="SECONDS",
                        help="Timeout for each outbound request (default 10).")
    parser.add_argument("--allow-private-hosts", action="store_true",
                        help="Let importers and automatic sources contact hosts on private or loopback addresses.")
    return parser


def parse_args(argv=None, base_dir: Path | None = None) -> Config:
    """Parse and validate command-line options. Exits with a usage error on bad input."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if (args.discover_sitemap or args.portal_home) and not (
            args.watch_path and args.watch_path.startswith("/")
            and args.watch_path.endswith("/") and "?" not in args.watch_path):
        parser.error("Sitemap discovery requires a path prefix such as --watch-path /watch/.")
    if not 1 <= args.discovery_limit <= 200:
        parser.error("--discovery-limit must be between 1 and 200.")
    if not 1 <= args.scan_limit <= 200:
        parser.error("--scan-limit must be between 1 and 200.")
    if not 1 <= args.request_timeout <= 120:
        parser.error("--request-timeout must be between 1 and 120 seconds.")
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535.")
    if len(args.catalog_page) > 25:
        parser.error("Supply at most 25 pages per catalog run.")
    if args.include_page_media and not (args.catalog_page or args.discover_sitemap or args.portal_home):
        parser.error("--include-page-media requires watch pages or sitemap discovery.")
    if bool(args.tls_cert) != bool(args.tls_key):
        parser.error("Supply both --tls-cert and --tls-key for HTTPS.")
    values = {key: value for key, value in vars(args).items()}
    config = Config(base_dir=base_dir or Path.cwd(), **values)
    roots = config.roots
    if any(a == b or a in b.parents for a, b in (roots, roots[::-1])):
        parser.error("Choose separate media folders that do not contain each other.")
    if config.tls_cert:
        try:
            config.tls_context()
        except (OSError, ssl.SSLError) as error:
            parser.error(f"Unable to load HTTPS certificate and key: {error}")
    return config
