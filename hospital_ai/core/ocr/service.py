from dataclasses import dataclass, field, replace
from functools import lru_cache
import platform
from typing import Callable

from ..face import detect_faces
from ..hardware import Hardware, select_hardware
from ..jobs import JobError
from .native import TesseractOCR, VisionOCR, WindowsOCR
from .rapid import ARTIFACTS, RapidOCR, acceleration
from .rapid_worker import IsolatedRapidOCR


@dataclass
class Environment:
    hardware: Hardware
    engines: dict
    rapid_variants: dict[str, Callable]
    issues: dict[str, str]
    settings: object
    isolated: list = field(default_factory=list)

    def close(self):
        for engine in self.isolated:
            engine.close()

    def _rapid(self, method, image):
        try:
            return getattr(self.engines["rapidocr"], method)(image)
        except Exception:
            if self.settings.device != "auto":
                raise
        available = set(self.rapid_variants) - {self.hardware.device}
        self.issues[self.hardware.device] = "実行中に停止したため、別の計算装置を確認しました。"
        alternatives = replace(self.settings, primary_ocr="auto", secondary_ocr="auto")
        while available:
            name = select_hardware(alternatives, system=self.hardware.system, devices=available).device
            try:
                engine = self.rapid_variants[name]()
                result = getattr(engine, method)(image)
            except Exception:
                self.issues[name] = "OCRの実行セッションで処理できませんでした。"
                available.remove(name)
                continue
            self.hardware = replace(self.hardware, device=name)
            self.engines["rapidocr"] = engine
            return result
        raise RuntimeError("RapidOCR unavailable")

    def detect_text(self, image):
        detector = self.engines.get("rapidocr")
        if detector is None or not hasattr(detector, "detect"):
            return None
        try:
            return self._rapid("detect", image)
        except Exception:
            return None

    def faces(self, image):
        return detect_faces(image, self)

    def recognize(self, image):
        if self.hardware.primary is None:
            raise JobError("利用できるOCRがありません。動作環境の確認で設定を見直してください。")
        for name in (self.hardware.primary, self.hardware.secondary):
            if name is None:
                continue
            try:
                return (self._rapid("read", image) if name == "rapidocr" else self.engines[name].read(image)), name
            except Exception:
                if self.settings.primary_ocr != "auto":
                    break
        raise JobError("画像を読み取れませんでした。動作環境の確認でOCRをテストしてください。")


def discover_environment(settings):
    system = platform.system()
    choices, issues = acceleration(system, settings.ocr_models)
    variants, engines, isolated = {}, {}, []

    def make_engine(device, backend, gpu_index):
        if device == "rocm":
            child = IsolatedRapidOCR(settings.ocr_models, device, backend)
            isolated.append(child)
            return child
        return RapidOCR(settings.ocr_models, device, backend, gpu_index)
    for device, params in choices.items():
        backend, gpu_index = params
        if not all((settings.ocr_models / artifact[0].rsplit("/", 1)[-1]).is_file() for artifact in ARTIFACTS[backend].values()):
            issues[device] = "比較用のRapidOCRモデルを初期設定で準備してください。"
            continue
        variants[device] = lru_cache(maxsize=1)(lambda d=device, b=backend, i=gpu_index: make_engine(d, b, i))

    # 選択した装置で実行セッションを初期化し、自動指定なら失敗時に次の候補を試す。
    available = set(variants)
    while available:
        requested = settings.device
        if requested != "auto" and requested not in available:
            break
        device_settings = replace(settings, primary_ocr="auto", secondary_ocr="auto")
        name = select_hardware(device_settings, system=system, devices=available).device
        try:
            engines["rapidocr"] = variants[name]()
            break
        except Exception as exc:
            issues[name] = str(exc) if isinstance(exc, ValueError) and str(exc).endswith("。") else "OCRの実行セッションを起動できませんでした。"
            available.discard(name)
            variants.pop(name)

    native = {"Windows": ("windows", WindowsOCR), "Darwin": ("vision", VisionOCR)}.get(system)
    for name, factory in ([native] if native else []) + [("tesseract", TesseractOCR)]:
        try:
            engines[name] = factory()
        except Exception as exc:
            issues[name] = str(exc) if isinstance(exc, ValueError) and str(exc).endswith("。") else "部品を読み込めませんでした。導入手順書を確認してください。"
    if "rapidocr" not in engines:
        issues["rapidocr"] = "対応する実行装置と日本語OCRモデルを確認してください。"
    if settings.device != "auto" and settings.device not in available:
        detail = issues.get(settings.device, "このOSで対応するOCRの実行装置を確認してください。")
        raise ValueError(f"指定した計算装置（{settings.device}）を利用できません。{detail}")
    hardware = select_hardware(settings, system=system, ocr_engines=engines, devices=available or {"cpu"})
    return Environment(hardware, engines, variants, issues, settings, isolated)
