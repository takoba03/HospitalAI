from enum import StrEnum
from pathlib import Path
from uuid import UUID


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
            raise ValueError("期限付き保管は暗号化サービスの追加後に利用できます。")
        return self.root / category / UUID(item).hex

    def defer_delete(self, conn, item):
        conn.execute("INSERT OR IGNORE INTO core_storage_deletions SELECT id,class FROM core_storage_items WHERE id=?", (item,))
        conn.execute("DELETE FROM core_storage_items WHERE id=?", (item,))

    def cleanup(self, db):
        with db.connect() as conn:
            rows = conn.execute("SELECT * FROM core_storage_deletions LIMIT 500").fetchall()
        for row in rows:
            try:
                self.path(StorageClass(row["class"]), row["id"]).unlink(missing_ok=True)
            except OSError:
                # Windowsでダウンロード中のファイルなどは次回処理に残す。
                continue
            with db.connect() as conn:
                conn.execute("DELETE FROM core_storage_deletions WHERE id=?", (row["id"],))
