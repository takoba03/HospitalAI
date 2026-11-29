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
