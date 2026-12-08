"""``python -m ssr_checker`` starts the web interface."""

import argparse
import sys

from .config import ConfigError, load_settings
from .web import create_app


def main() -> int:
    parser = argparse.ArgumentParser(prog="ssr-checker", description="SSR Checker web interface")
    parser.add_argument("--host", default="127.0.0.1", help="address to listen on (default 127.0.0.1)")
    parser.add_argument("--port", type=int, default=5000)
    args = parser.parse_args()
    try:
        settings = load_settings()
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    app = create_app(settings)
    print(f"SSR Checker on http://{args.host}:{args.port} (data in {settings.data_dir})")
    app.run(host=args.host, port=args.port, threaded=True, debug=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
