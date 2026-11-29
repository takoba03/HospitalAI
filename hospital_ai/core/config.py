from dataclasses import dataclass
from pathlib import Path
import re
import tomllib


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    development: bool = False
    modules: tuple[str, ...] = ("note",)
    module_access: dict | None = None
    ollama_port: int = 11434
    answer_model: str = "gpt-oss:20b"
    embedding_model: str = "bge-m3"
    context_length: int = 8192
    timeout_seconds: int = 180
    primary_ocr: str = "auto"
    secondary_ocr: str = "auto"
    device: str = "auto"
    upload_mb: int = 200
    source_limit: int = 50
    retrieval_count: int = 8

    def __post_init__(self):
        if type(self.development) is not bool:
            raise ValueError("development には true または false を指定してください。")
        limits = ((self.ollama_port, 1, 65535), (self.context_length, 2048, 262144),
                  (self.timeout_seconds, 1, 900), (self.upload_mb, 1, 2000),
                  (self.source_limit, 1, 200), (self.retrieval_count, 1, 30))
        if any(type(value) is not int or not low <= value <= high for value, low, high in limits):
            raise ValueError("設定ファイルの数値と範囲を確認してください。")
        for model in (self.answer_model, self.embedding_model):
            if not re.fullmatch(r"[\w./:-]+", model, re.ASCII) or model.endswith((":cloud", "-cloud")):
                raise ValueError("Ollama にはローカル用のモデル名を指定してください。")


def load_settings(path: Path) -> Settings:
    with path.open("rb") as file:
        raw = tomllib.load(file)
    llm = raw.get("ollama", {})
    return Settings(
        data_dir=(path.parent / raw.get("data_dir", "data")).resolve(),
        development=raw.get("development", False),
        modules=tuple(raw.get("modules", ["note"])),
        module_access=raw.get("module_access", {}),
        ollama_port=llm.get("port", 11434),
        **{key: llm[key] for key in ("answer_model", "embedding_model", "context_length", "timeout_seconds") if key in llm},
        **raw.get("hardware", {}),
        **raw.get("note", {}),
    )
