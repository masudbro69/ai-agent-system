"""Start the server:  python -m backend"""

import sys

import uvicorn
from pydantic import ValidationError

from .config import get_settings
from .main import create_app


def main() -> int:
    try:
        settings = get_settings()
    except ValidationError as exc:
        for error in exc.errors():
            name = str(error["loc"][0]).upper() if error["loc"] else "configuration"
            print(f"{name}: {error['msg'].removeprefix('Value error, ')}", file=sys.stderr)
        print("Copy .env.example to .env and fill it in.", file=sys.stderr)
        return 2
    # One process: the model, the queue and the rate limiter all live in memory.
    # Forwarded headers are ignored; auth.client_ip trusts only our own gateway.
    uvicorn.run(create_app(settings), host=settings.host, port=settings.port, workers=1,
                proxy_headers=False, server_header=False, timeout_graceful_shutdown=3,
                log_level=settings.log_level.lower())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
