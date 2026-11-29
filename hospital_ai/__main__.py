import argparse
from pathlib import Path

import uvicorn

from .app import create_app
from .core.config import load_settings


def main():
    parser = argparse.ArgumentParser(description="院内AI基盤の開発用サーバー")
    parser.add_argument("--config", default="config.toml", type=Path)
    parser.add_argument("--port", default=8000, type=int)
    args = parser.parse_args()
    if not args.config.is_file():
        parser.error("config.example.toml を config.toml にコピーしてから起動してください。")
    uvicorn.run(create_app(load_settings(args.config)), host="127.0.0.1", port=args.port,
                workers=1, access_log=False, proxy_headers=False)


if __name__ == "__main__":
    main()
