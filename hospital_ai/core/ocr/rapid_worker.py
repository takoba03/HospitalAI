import argparse
from base64 import b64decode, b64encode
from contextlib import redirect_stdout
from dataclasses import asdict
from io import BytesIO
import json
from pathlib import Path
from queue import Empty, Queue
import subprocess
import sys
from threading import Thread

from PIL import Image

from ..fixtures import sample_image
from ..hardware import Region
from .native import png
from .rapid import RapidOCR


class IsolatedRapidOCR:
    """GPUドライバーが停止してもアプリと処理待ちを維持する。"""

    def __init__(self, directory, device, backend):
        self.results = Queue()
        self.process = subprocess.Popen(
            [sys.executable, "-m", "hospital_ai.core.ocr.rapid_worker", str(directory), device, backend],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
            creationflags=subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0,
        )
        Thread(target=self._receive, daemon=True).start()
        try:
            self._result()
        except Exception:
            self.close()
            raise ValueError("ROCmでOCRの初期テストが失敗しました。PyTorchとGPUドライバーを確認してください。") from None

    def _receive(self):
        try:
            for line in self.process.stdout:
                try:
                    packet = json.loads(line)
                    if isinstance(packet, dict) and "ok" in packet:
                        self.results.put(packet)
                except ValueError:
                    continue
        finally:
            self.results.put(None)

    def _result(self):
        try:
            packet = self.results.get(timeout=55)
        except Empty:
            self.close()
            raise RuntimeError("OCRの応答がタイムアウトしました。") from None
        if not packet or packet.get("ok") is not True:
            self.close()
            raise RuntimeError("GPUによるOCRが停止しました。")
        return packet.get("result")

    def _send(self, image, task):
        if self.process.poll() is not None:
            raise RuntimeError("GPUによるOCRが停止しました。")
        packet = {"task": task, "image": b64encode(png(image)).decode("ascii")}
        self.process.stdin.write(json.dumps(packet) + "\n")
        self.process.stdin.flush()
        return self._result()

    def read(self, image):
        return [[Region(**item) for item in line] for line in self._send(image, "read")]

    def detect(self, image):
        return self._send(image, "detect")

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("directory", type=Path)
    parser.add_argument("device")
    parser.add_argument("backend")
    args = parser.parse_args()
    output = sys.stdout
    with redirect_stdout(sys.stderr):
        try:
            index = None
            if args.backend == "torch":
                import torch
                if not torch.version.hip or not torch.cuda.is_available():
                    raise RuntimeError("ROCm unavailable")
                index = max(range(torch.cuda.device_count()), key=lambda key: torch.cuda.get_device_properties(key).total_memory)
            engine = RapidOCR(args.directory, args.device, args.backend, index)
            if not engine.read(sample_image()):
                raise RuntimeError("OCR initialization failed")
        except Exception:
            print('{"ok":false}', file=output, flush=True)
            return
        print('{"ok":true}', file=output, flush=True)
        for line in sys.stdin:
            try:
                packet = json.loads(line)
                with Image.open(BytesIO(b64decode(packet["image"], validate=True)), formats=["PNG"]) as image:
                    if packet["task"] == "detect":
                        result = engine.detect(image)
                    else:
                        result = [[asdict(item) for item in row] for row in engine.read(image)]
                print(json.dumps({"ok": True, "result": result}), file=output, flush=True)
            except Exception:
                print('{"ok":false}', file=output, flush=True)
                return


if __name__ == "__main__":
    main()
