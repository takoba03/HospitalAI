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
    ollama_device: str = "auto"
    ollama_log: str = ""
    ocr_model_dir: str = ""
    ocr_dpi: int = 300
    pdf_agreement: float = 0.62
    image_document_area: float = 0.13
    image_min_confidence: float = 0.35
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
        if self.ollama_device not in {"auto", "rocm", "vulkan", "metal", "cpu"}:
            raise ValueError("ollama_device に指定できる値を設定の見本で確認してください。")
        if type(self.ocr_dpi) is not int or not 100 <= self.ocr_dpi <= 450:
            raise ValueError("ocr_dpi は100〜450で指定してください。")
        for threshold in (self.pdf_agreement, self.image_document_area, self.image_min_confidence):
            if type(threshold) not in {int, float} or not 0 < threshold <= 1:
                raise ValueError("読み取りのしきい値を0より大きく1以下にしてください。")

    @property
    def ocr_models(self):
        return Path(self.ocr_model_dir).resolve() if self.ocr_model_dir else self.data_dir / "ocr-models"

    @property
    def ollama_log_path(self):
        return Path(self.ollama_log).resolve() if self.ollama_log else self.data_dir / "ollama.log"


def load_settings(path: Path) -> Settings:
    with path.open("rb") as file:
        raw = tomllib.load(file)
    llm = raw.get("ollama", {})
    hardware = dict(raw.get("hardware", {}))
    for setting in ("ocr_model_dir", "ollama_log"):
        if hardware.get(setting):
            hardware[setting] = str((path.parent / hardware[setting]).resolve())
    return Settings(
        data_dir=(path.parent / raw.get("data_dir", "data")).resolve(),
        development=raw.get("development", False),
        modules=tuple(raw.get("modules", ["note"])),
        module_access=raw.get("module_access", {}),
        ollama_port=llm.get("port", 11434),
        **{key: llm[key] for key in ("answer_model", "embedding_model", "context_length", "timeout_seconds") if key in llm},
        **hardware,
        **raw.get("reading", {}),
        **raw.get("note", {}),
    )
