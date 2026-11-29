import argparse
from pathlib import Path
import secrets
import time
from urllib.parse import urlsplit
from uuid import uuid4

from hospital_ai.core.config import load_settings
from hospital_ai.core.filemaker import make_token, read_keys


def main():
    parser = argparse.ArgumentParser(description="院内AI基盤のFileMaker連携を架空の利用者で確認する")
    parser.add_argument("--generate-key", action="store_true", help="32バイトの鍵を16進数で生成する")
    parser.add_argument("--config", type=Path, default=Path("config.toml"))
    parser.add_argument("--kid", default="k1")
    parser.add_argument("--uid", default="fm-test-user")
    parser.add_argument("--name", default="FileMaker 見本職員")
    parser.add_argument("--department", action="append", default=[])
    parser.add_argument("--role", choices=("user", "admin"), default="user")
    parser.add_argument("--dest")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--token-only", action="store_true", help="検証画面に貼り付ける値だけを表示する")
    args = parser.parse_args()
    if args.generate_key:
        print(secrets.token_hex(32))
        return
    try:
        settings = load_settings(args.config)
        key = read_keys(settings.filemaker_keys).get(args.kid)
        parsed = urlsplit(args.base_url)
        if (key is None or not parsed.hostname or parsed.username or parsed.query or parsed.fragment or parsed.path not in ("", "/")
                or (parsed.scheme != "https" and not (settings.development and parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost")))):
            parser.error("鍵IDと起動先を確認してください。HTTPはローカルの開発モードでのみ使用できます。")
        if args.dest and args.dest not in settings.modules:
            parser.error("設定に登録された機能名を --dest に指定してください。")
    except (ValueError, OSError):
        parser.error("設定ファイル、鍵ID、起動先の指定を確認してください。")
    fields = {"v": 1, "kid": args.kid, "uid": args.uid, "name": args.name, "depts": args.department,
              "role": args.role, "iat": int(time.time()), "nonce": str(uuid4()).upper()}
    if args.dest:
        fields["dest"] = args.dest
    token = make_token(fields, key)
    print(token if args.token_only else f"{args.base_url.rstrip('/')}/auth/fm?token={token}")


if __name__ == "__main__":
    main()
