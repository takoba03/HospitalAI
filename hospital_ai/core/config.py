from dataclasses import dataclass, field
from pathlib import Path
import json
import os
import re
import tomllib


def local_model_name(value):
    return (isinstance(value, str) and re.fullmatch(r"[\w./:-]+", value, re.ASCII) is not None
            and not value.lower().endswith((":cloud", "-cloud")))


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
    mask_hours: int = 72
    mask_work_limit: int = 5
    mask_file_limit: int = 20
    mask_upload_mb: int = 100
    mask_page_limit: int = 300
    filemaker_keys: dict = field(default_factory=dict, repr=False)
    token_ttl: int = 60
    clock_skew: int = 30
    idle_minutes: int = 30
    session_hours: int = 8
    audit_days: int = 1825
    operation_days: int = 30
    audit_questions: bool = True

    def __post_init__(self):
        if type(self.development) is not bool:
            raise ValueError("development には true または false を指定してください。")
        limits = ((self.ollama_port, 1, 65535), (self.context_length, 2048, 262144),
                  (self.timeout_seconds, 1, 900), (self.upload_mb, 1, 2000),
                  (self.source_limit, 1, 200), (self.retrieval_count, 1, 30),
                  (self.mask_hours, 1, 72), (self.mask_work_limit, 1, 25), (self.mask_file_limit, 1, 40),
                  (self.mask_upload_mb, 1, 100), (self.mask_page_limit, 1, 300))
        if any(type(value) is not int or not low <= value <= high for value, low, high in limits):
            raise ValueError("設定ファイルの数値と範囲を確認してください。")
        for model in (self.answer_model, self.embedding_model):
            if not local_model_name(model):
                raise ValueError("Ollama にはローカル用のモデル名を指定してください。")
        if self.ollama_device not in {"auto", "rocm", "vulkan", "metal", "cpu"}:
            raise ValueError("ollama_device に指定できる値を設定の見本で確認してください。")
        if type(self.ocr_dpi) is not int or not 100 <= self.ocr_dpi <= 450:
            raise ValueError("ocr_dpi は100〜450で指定してください。")
        for threshold in (self.pdf_agreement, self.image_document_area, self.image_min_confidence):
            if type(threshold) not in {int, float} or not 0 < threshold <= 1:
                raise ValueError("読み取りのしきい値を0より大きく1以下にしてください。")
        auth_limits = ((self.token_ttl, 1, 300), (self.clock_skew, 0, 120), (self.idle_minutes, 1, 1440),
                       (self.session_hours, 1, 168), (self.audit_days, 1, 36500), (self.operation_days, 1, 3650))
        if any(type(value) is not int or not low <= value <= high for value, low, high in auth_limits):
            raise ValueError("認証・ログの設定の数値と範囲を確認してください。")
        if type(self.audit_questions) is not bool:
            raise ValueError("audit_questions には true または false を指定してください。")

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
    auth = dict(raw.get("filemaker", {}))
    keys = auth.pop("keys", {})
    if "HOSPITAL_AI_FM_KEYS_JSON" in os.environ:
        try:
            keys = json.loads(os.environ["HOSPITAL_AI_FM_KEYS_JSON"])
        except ValueError:
            raise ValueError("FileMakerの環境変数にある鍵の設定形式を確認してください。") from None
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
        **raw.get("mask", {}),
        filemaker_keys=keys,
        **auth,
        **raw.get("logging", {}),
    )
