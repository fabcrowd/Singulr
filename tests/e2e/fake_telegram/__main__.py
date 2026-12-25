"""Run the fake: python -m fake_telegram --port 8081 --token 123:abc"""

from __future__ import annotations

import argparse

import uvicorn

from fake_telegram.app import create_app


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--token", required=True)
    args = parser.parse_args()
    uvicorn.run(create_app(args.token), host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
