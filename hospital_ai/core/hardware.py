from dataclasses import dataclass
import platform
from typing import Protocol


ENGINE_NAMES = {"windows": "Windows標準OCR", "vision": "macOS Vision", "rapidocr": "RapidOCR", "tesseract": "Tesseract"}


@dataclass(frozen=True)
class Region:
    text: str
    bounds: tuple[float, float, float, float]
    confidence: float | None


class OCR(Protocol):
    def read(self, image) -> list[list[Region]]: ...


class FaceDetector(Protocol):
    def detect(self, image: bytes) -> list[tuple[float, float, float, float]]: ...


@dataclass(frozen=True)
class Hardware:
    system: str
    primary: str | None
    secondary: str | None
    device: str


def select_hardware(settings, *, system=None, ocr_engines=(), devices=("cpu",)):
    system = system or platform.system()
    native = {"Windows": "windows", "Darwin": "vision"}.get(system)
    primary_order = (native, "rapidocr", "tesseract")
    device_order = {"Windows": ("rocm", "cuda", "directml", "cpu"),
                    "Darwin": ("coreml", "cpu")}.get(system, ("cpu",))

    def choose(requested, candidates, available, excluded=None):
        if requested != "auto":
            if requested == excluded or requested not in available:
                raise ValueError(f"指定した部品 {requested} は利用できません。設定を確認してください。")
            return requested
        return next((name for name in candidates if name in available and name != excluded), None)

    if settings.primary_ocr == settings.secondary_ocr != "auto":
        raise ValueError("主と副の OCR には別々のエンジンを指定してください。")
    # 副が手動指定なら、そのエンジンを主の自動選択から除外する。
    reserved = settings.secondary_ocr if settings.primary_ocr == "auto" else None
    primary = choose(settings.primary_ocr, primary_order, ocr_engines, reserved)
    secondary = choose(settings.secondary_ocr, ("rapidocr", "tesseract", native), ocr_engines, primary)
    return Hardware(system, primary, secondary, choose(settings.device, device_order, devices))
