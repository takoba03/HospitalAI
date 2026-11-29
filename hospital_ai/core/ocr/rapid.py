from hashlib import file_digest
from importlib.util import find_spec
from pathlib import Path
from urllib.request import urlopen

from ..hardware import Region


MODEL_BASE = "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.9.2/"
ARTIFACTS = {
    "onnx": {
        "Det.model_path": ("onnx/PP-OCRv4/det/ch_PP-OCRv4_det_mobile.onnx", "d2a7720d45a54257208b1e13e36a8479894cb74155a5efe29462512d42f49da9"),
        "Cls.model_path": ("onnx/PP-OCRv4/cls/ch_ppocr_mobile_v2.0_cls_mobile.onnx", "e47acedf663230f8863ff1ab0e64dd2d82b838fceb5957146dab185a89d6215c"),
        "Rec.model_path": ("onnx/PP-OCRv4/rec/japan_PP-OCRv4_rec_mobile.onnx", "e1075a67dba758ecfc7ebc78a10ae61c95ac8fb66a9c86fab5541e33f085cb7a"),
    },
    "torch": {
        "Det.model_path": ("torch/PP-OCRv4/det/ch_PP-OCRv4_det_mobile.pth", "89622c3f3e76b3ac7d10d9434c1f117a7471dba44723885cc04b49932a740d5b"),
        "Cls.model_path": ("torch/PP-OCRv4/cls/ch_ptocr_mobile_v2.0_cls_mobile.pth", "bfe13860824b3365c0c7f7ccfcddc8ff11645c60051739ff18bc9913f60c98e1"),
        "Rec.model_path": ("torch/PP-OCRv4/rec/japan_PP-OCRv4_rec_mobile.pth", "de4549a131821f7456a16175e6aea85c4fda5a6cec10b119c3c2d54c02ceb06f"),
        "Rec.rec_keys_path": ("paddle/PP-OCRv4/rec/japan_PP-OCRv4_rec_mobile/japan_dict.txt", "1dcfcb41eec90576a945b3084f22ade11ced506e24f14879245b071698f308e8"),
    },
}
PROVIDERS = {"cpu": "CPUExecutionProvider", "directml": "DmlExecutionProvider", "coreml": "CoreMLExecutionProvider",
             "cuda": "CUDAExecutionProvider", "rocm": "MIGraphXExecutionProvider"}


def verified(path, digest):
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest() == digest


def prepare_models(directory, backend):
    directory.mkdir(parents=True, exist_ok=True)
    for official, digest in ARTIFACTS[backend].values():
        dest = directory / Path(official).name
        if verified(dest, digest):
            continue
        from tempfile import NamedTemporaryFile
        with NamedTemporaryFile(dir=directory, delete=False) as handle:
            temporary = Path(handle.name)
        try:
            with urlopen(MODEL_BASE + official, timeout=60) as response, temporary.open("wb") as stream:
                limit = 64 * 1024 * 1024
                while block := response.read(1024 * 1024):
                    limit -= len(block)
                    if limit < 0:
                        raise ValueError("OCRモデルの取得サイズが上限を超えました。")
                    stream.write(block)
            if not verified(temporary, digest):
                raise ValueError("OCRモデルの検証に失敗しました。取得し直してください。")
            temporary.replace(dest)
        finally:
            temporary.unlink(missing_ok=True)


def acceleration(system, model_dir):
    """OSごとに候補と未選択理由を返す。実際のセッションも起動時に確かめる。"""
    try:
        import onnxruntime
        providers = onnxruntime.get_available_providers()
    except (ImportError, OSError):
        providers = ()
    names = {"Windows": ("rocm", "cuda", "directml", "cpu"), "Darwin": ("coreml", "cpu")}.get(system, ("cpu",))
    choices, issues = {}, {}
    for name in names:
        if PROVIDERS[name] in providers:
            choices[name] = ("onnx", None)
        else:
            issues[name] = "対応するONNX Runtimeの実行プロバイダーがありません。"

    # PyTorchが任意で導入されたWindowsではAMDのROCmも候補にする。
    if system == "Windows" and "rocm" not in choices and all((model_dir / Path(file).name).is_file()
                                                              for file, _ in ARTIFACTS["torch"].values()):
        if find_spec("torch") is not None:
            choices["rocm"] = ("torch", None)
            issues.pop("rocm", None)
        else:
            issues["rocm"] = "PyTorchのROCm版または対応するGPUドライバーを使用できません。"
    elif system == "Windows" and "rocm" not in choices:
        issues["rocm"] = "MIGraphXが見つかりません。PyTorchで試す場合はROCm用モデルを準備してください。"
    return choices, issues


class RapidOCR:
    def __init__(self, directory, device, backend, gpu_index):
        import rapidocr

        # 稼働中のダウンロードを避けるため、全モデルを検証してから明示パスを渡す。
        params = {"Det.ocr_version": rapidocr.OCRVersion.PPOCRV4, "Det.model_type": rapidocr.ModelType.MOBILE,
                  "Rec.ocr_version": rapidocr.OCRVersion.PPOCRV4, "Rec.lang_type": rapidocr.LangRec.JAPAN,
                  "Rec.model_type": rapidocr.ModelType.MOBILE, "Global.return_word_box": True,
                  "Global.return_single_char_box": True, "Global.log_level": "error",
                  "Global.model_root_dir": str(directory)}
        for setting, (reference, digest) in ARTIFACTS[backend].items():
            path = directory / Path(reference).name
            if not verified(path, digest):
                raise ValueError("検証済みの日本語OCRモデルを準備してください。導入手順書を確認してください。")
            params[setting] = str(path)

        if backend == "torch":
            params.update({f"{part}.engine_type": rapidocr.EngineType.TORCH for part in ("Det", "Cls", "Rec")})
            params.update({"EngineConfig.torch.use_cuda": True, "EngineConfig.torch.cuda_ep_cfg.device_id": gpu_index})
        elif device != "cpu":
            params, expected = self._onnx_params(params, directory, device), PROVIDERS[device]
        self.engine = rapidocr.RapidOCR(params=params)
        if backend == "onnx" and device != "cpu":
            parts = (self.engine.text_det, self.engine.text_cls, self.engine.text_rec)
            if any(part.session.session.get_providers()[0] != expected for part in parts):
                raise ValueError("指定したGPUのOCRセッションを起動できませんでした。")

    @staticmethod
    def _onnx_params(params, directory, device):
        if device in {"directml", "cuda", "coreml"}:
            params[f"EngineConfig.onnxruntime.use_{'dml' if device == 'directml' else device}"] = True
            if device == "coreml":
                cache = directory / "coreml-cache"
                cache.mkdir(parents=True, exist_ok=True)
                params["EngineConfig.onnxruntime.coreml_ep_cfg.ModelCacheDirectory"] = str(cache)
            return params

        import onnxruntime
        # RapidOCRの既定設定にはMIGraphXの指定欄がないため、セッションを明示的に渡す。
        for part in ("Det", "Cls", "Rec"):
            params[f"{part}.session"] = onnxruntime.InferenceSession(params[f"{part}.model_path"],
                providers=[PROVIDERS[device], PROVIDERS["cpu"]])
        return params

    def read(self, image):
        import numpy as np

        result = self.engine(np.asarray(image.convert("RGB"))[:, :, ::-1].copy())
        if result.boxes is None or result.txts is None:
            return []

        def region(text, score, polygon):
            points = np.asarray(polygon, dtype=float).reshape(-1, 2)
            return Region(str(text), (float(points[:, 0].min()), float(points[:, 1].min()),
                                      float(points[:, 0].max()), float(points[:, 1].max())), float(score))

        lines = []
        words = result.word_results or []
        for index, (text, score, polygon) in enumerate(zip(result.txts, result.scores, result.boxes, strict=True)):
            result_words = words[index] if index < len(words) else ()
            line = [region(item[0], item[1], item[2]) for item in result_words
                    if isinstance(item, tuple) and len(item) == 3 and isinstance(item[0], str)
                    and item[1] is not None and item[2] is not None]
            lines.append(line or [region(text, score, polygon)])
        return lines

    def detect(self, image):
        import numpy as np

        raster = np.asarray(image.convert("RGB"))[:, :, ::-1].copy()
        result = self.engine(raster, use_det=True, use_cls=False, use_rec=False)
        if result.boxes is None:
            return []
        return [(float(box[:, 0].min()), float(box[:, 1].min()), float(box[:, 0].max()), float(box[:, 1].max()))
                for box in result.boxes]
