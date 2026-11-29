from functools import lru_cache
from math import ceil
from pathlib import Path

from .ocr.rapid import PROVIDERS


MODEL = Path(__file__).resolve().parents[1] / "assets/face/face_detection_yunet_2026may.onnx"
STRIDES = (8, 16, 32)
OUTPUTS = [f"{kind}_{step}" for kind in ("cls", "obj", "bbox") for step in STRIDES]


@lru_cache(maxsize=5)
def session(provider):
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.log_severity_level = 3
    options.enable_mem_pattern = provider != PROVIDERS["directml"]
    providers = [provider] if provider == PROVIDERS["cpu"] else [provider, PROVIDERS["cpu"]]
    return ort.InferenceSession(MODEL.read_bytes(), sess_options=options, providers=providers)


def detect_faces(image, environment):
    """Return normalized boxes and the provider, or an unavailable result."""
    import cv2
    import numpy as np
    import onnxruntime as ort
    from onnxruntime.capi.onnxruntime_pybind11_state import EPFail, Fail, InvalidArgument, InvalidGraph, RuntimeException

    sample = image.copy()
    sample.thumbnail((960, 960))
    width, height = sample.size
    padded_width, padded_height = ceil(width / 32) * 32, ceil(height / 32) * 32
    blob = np.zeros((1, 3, padded_height, padded_width), dtype=np.float32)
    blob[0, :, :height, :width] = np.asarray(sample)[:, :, ::-1].transpose(2, 0, 1)
    available = ort.get_available_providers()
    options = {"Windows": ("rocm", "cuda", "directml", "cpu"), "Darwin": ("coreml", "cpu")}
    devices = options.get(environment.hardware.system, ("cpu",))
    if environment.settings.device != "auto":
        devices = (environment.settings.device,)
    for device in devices:
        provider = PROVIDERS[device]
        if provider not in available:
            continue
        try:
            engine = session(provider)
            predictions = engine.run(OUTPUTS, {"input": blob})
            if engine.get_providers()[0] == provider:
                break
        except (OSError, ValueError, RuntimeError, EPFail, Fail, InvalidArgument, InvalidGraph, RuntimeException):
            continue
    else:
        return [], None

    # YuNet predicts offsets from a grid at three strides. The output is in input pixels.
    boxes, scores = [], []
    for i, step in enumerate(STRIDES):
        confidence = np.sqrt(np.clip(predictions[i].ravel(), 0, 1) * np.clip(predictions[i + 3].ravel(), 0, 1))
        for index in np.flatnonzero(confidence >= 0.65):
            row, column = divmod(int(index), padded_width // step)
            dx, dy, dw, dh = predictions[i + 6][0, index]
            center_x, center_y = (column + dx) * step, (row + dy) * step
            box_width, box_height = np.exp([dw, dh]) * step
            if center_x >= width or center_y >= height:
                continue
            boxes.append([float(center_x - box_width / 2), float(center_y - box_height / 2),
                          float(box_width), float(box_height)])
            scores.append(float(confidence[index]))
    found = []
    for index in cv2.dnn.NMSBoxes(boxes, scores, 0.64, 0.3, top_k=100):
        x, y, w, h = boxes[index]
        found.append((max(0, (x - w * 0.12) / width), max(0, (y - h * 0.22) / height),
                      min(1, (x + w * 1.12) / width), min(1, (y + h * 1.12) / height)))
    return sorted(found), device
