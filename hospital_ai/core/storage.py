from contextlib import closing
from enum import StrEnum
import os
from pathlib import Path
import re
import shutil
import sqlite3
from uuid import UUID

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


class StorageClass(StrEnum):
    LONG_TERM = "long_term"
    TEMPORARY = "temporary"
    EXPIRING = "expiring"


class Storage:
    def __init__(self, root: Path):
        self.root = root
        for category in StorageClass:
            (root / category).mkdir(parents=True, exist_ok=True)

    def path(self, category: StorageClass, item: str) -> Path:
        if category is StorageClass.EXPIRING:
            raise ValueError("期限付きデータには暗号化保管を使ってください。")
        return self.root / category / UUID(item).hex

    def expiring(self, item):
        return ExpiringItem(self.root / StorageClass.EXPIRING / UUID(item).hex)

    def defer_delete(self, conn, item):
        conn.execute("INSERT OR IGNORE INTO core_storage_deletions SELECT id,class FROM core_storage_items WHERE id=?", (item,))
        conn.execute("DELETE FROM core_storage_items WHERE id=?", (item,))

    def cleanup(self, db):
        with db.connect() as conn:
            rows = conn.execute("SELECT * FROM core_storage_deletions LIMIT 500").fetchall()
        for row in rows:
            try:
                category = StorageClass(row["class"])
                if category is StorageClass.EXPIRING:
                    self.expiring(row["id"]).erase()
                else:
                    self.path(category, row["id"]).unlink(missing_ok=True)
            except (OSError, sqlite3.Error):
                # Windowsでダウンロード中のファイルなどは次回処理に残す。
                continue
            with db.connect() as conn:
                conn.execute("DELETE FROM core_storage_deletions WHERE id=?", (row["id"],))


class ExpiringItem:
    def __init__(self, directory):
        self.directory = directory
        self.key_db = directory / "key.sqlite3"

    def create(self):
        self.directory.mkdir(mode=0o700)
        try:
            with closing(sqlite3.connect(self.key_db)) as conn, conn:
                conn.execute("PRAGMA journal_mode=MEMORY")
                conn.execute("CREATE TABLE item_key (key BLOB NOT NULL)")
                conn.execute("INSERT INTO item_key VALUES (?)", (AESGCM.generate_key(bit_length=256),))
        except BaseException:
            self.erase()
            raise

    def _cipher(self):
        with closing(sqlite3.connect(self.key_db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            row = conn.execute("SELECT key FROM item_key").fetchone()
        if row is None:
            raise OSError("保管鍵を開けません。")
        return AESGCM(row[0])

    def _artifact(self, name):
        if not re.fullmatch("[a-z0-9-]+", name):
            raise ValueError("保管物の識別子が不正です。")
        return self.directory / name

    def write(self, name, content):
        path = self._artifact(name)
        nonce = os.urandom(12)
        context = f"{self.directory.name}/{name}".encode("ascii")
        encrypted = self._cipher().encrypt(nonce, content, context)
        staging = path.with_suffix(".part")
        staging.write_bytes(nonce + encrypted)
        staging.replace(path)

    def read(self, name):
        data = self._artifact(name).read_bytes()
        context = f"{self.directory.name}/{name}".encode("ascii")
        return self._cipher().decrypt(data[:12], data[12:], context)

    def erase(self):
        if self.key_db.is_file():
            with closing(sqlite3.connect(self.key_db)) as conn, conn:
                conn.execute("PRAGMA journal_mode=MEMORY")
                conn.execute("PRAGMA secure_delete=ON")
                conn.execute("DROP TABLE IF EXISTS item_key")
            self.key_db.unlink(missing_ok=True)
        if self.directory.exists():
            shutil.rmtree(self.directory)
