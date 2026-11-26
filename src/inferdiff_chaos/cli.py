"""Command-line entry point for inferdiff-chaos."""

import argparse

from . import __version__
from .scenarios import SCENARIOS
from .server import DEFAULT_PORT, DEFAULT_TOKEN_DELAY_MS, DEFAULT_TTFT_MS, create_server


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="inferdiff-chaos",
        description="Serve mock LLM streams with programmable protocol faults.",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Listen address (default: %(default)s)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Listen port (default: %(default)s)")
    parser.add_argument("--scenario", choices=SCENARIOS, default="honest", help="Preset (default: %(default)s)")
    parser.add_argument("--fault", action="append", default=[], metavar="CSV",
                        help="Comma-separated fault names to add to the preset (repeatable)")
    parser.add_argument("--model", help="Override the advertised and returned model ID")
    parser.add_argument("--ttft-ms", type=float, default=DEFAULT_TTFT_MS,
                        help="Delay before the first SSE event (default: %(default)s)")
    parser.add_argument("--token-delay-ms", type=float, default=DEFAULT_TOKEN_DELAY_MS,
                        help="Delay between SSE events (default: %(default)s)")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    args = parser.parse_args(argv)

    if not 0 <= args.port <= 65535:
        parser.error("--port must be between 0 and 65535")
    try:
        server = create_server(
            args.host,
            args.port,
            scenario=args.scenario,
            faults=",".join(args.fault),
            model=args.model,
            ttft_ms=args.ttft_ms,
            token_delay_ms=args.token_delay_ms,
        )
    except (OSError, ValueError) as exc:
        parser.error(str(exc))

    with server:
        host, port, *_ = server.server_address
        display_host = f"[{host}]" if ":" in host else host
        print(f"inferdiff-chaos listening on http://{display_host}:{port} ({args.scenario})", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
