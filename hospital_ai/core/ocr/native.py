import asyncio
from io import BytesIO
import shutil
import subprocess

from ..hardware import Region


def png(image):
    output = BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


class WindowsOCR:
    def __init__(self):
        from winrt.windows.globalization import Language
        from winrt.windows.media.ocr import OcrEngine

        self.engine = OcrEngine.try_create_from_language(Language("ja"))
        self.limit = OcrEngine.max_image_dimension
        if self.engine is None:
            raise ValueError("Windowsの日本語OCR言語パックを導入してください。")

    async def _recognize(self, image):
        from winrt.windows.graphics.imaging import BitmapDecoder
        from winrt.windows.security.cryptography import CryptographicBuffer
        from winrt.windows.storage.streams import InMemoryRandomAccessStream

        with InMemoryRandomAccessStream() as stream:
            await stream.write_async(CryptographicBuffer.create_from_byte_array(png(image)))
            stream.seek(0)
            decoder = await BitmapDecoder.create_async(stream)
            with await decoder.get_software_bitmap_async() as bitmap:
                return await self.engine.recognize_async(bitmap)

    def read(self, image):
        width, height = image.size
        scaled = image.copy()
        scaled.thumbnail((self.limit, self.limit))
        result = asyncio.run(self._recognize(scaled))
        sx, sy = width / scaled.width, height / scaled.height
        return [[Region(word.text, (word.bounding_rect.x * sx, word.bounding_rect.y * sy,
                                    (word.bounding_rect.x + word.bounding_rect.width) * sx,
                                    (word.bounding_rect.y + word.bounding_rect.height) * sy), None)
                 for word in line.words] for line in result.lines]


class VisionOCR:
    def __init__(self):
        from Foundation import NSData
        from Vision import VNImageRequestHandler, VNRecognizeTextRequest, VNRequestTextRecognitionLevelAccurate

        self.nsdata = NSData
        self.handler = VNImageRequestHandler
        self.request = VNRecognizeTextRequest
        self.level = VNRequestTextRecognitionLevelAccurate
        request = self._request()
        supported, _ = request.supportedRecognitionLanguagesAndReturnError_(None)
        if not supported or not any(language.startswith("ja") for language in supported):
            raise ValueError("このmacOSのVisionでは日本語OCRを利用できません。")

    def _request(self):
        request = self.request.alloc().init()
        request.setRecognitionLevel_(self.level)
        request.setRecognitionLanguages_(["ja-JP", "en-US"])
        return request

    def read(self, image):
        from Foundation import NSDictionary, NSMakeRange
        from objc import autorelease_pool
        import re

        with autorelease_pool():
            request = self._request()
            image_bytes = png(image)
            data = self.nsdata.dataWithBytes_length_(image_bytes, len(image_bytes))
            handler = self.handler.alloc().initWithData_options_(data, NSDictionary.dictionary())
            ok, _ = handler.performRequests_error_([request], None)
            if not ok:
                raise RuntimeError("Vision OCR failed")

            def bounds(rect):
                return (rect.origin.x * image.width, (1 - rect.origin.y - rect.size.height) * image.height,
                        (rect.origin.x + rect.size.width) * image.width, (1 - rect.origin.y) * image.height)

            lines = []
            for observation in request.results() or []:
                candidates = observation.topCandidates_(1)
                if not candidates:
                    continue
                top = candidates[0]
                text = str(top.string())
                line = []
                # VisionはUTF-16で位置を指定する。日本語は文字、英数字は単語ごとに範囲を取る。
                for match in re.finditer(r"[A-Za-z0-9]+|\S", text):
                    start = len(text[:match.start()].encode("utf-16-le")) // 2
                    length = len(match[0].encode("utf-16-le")) // 2
                    box, _ = top.boundingBoxForRange_error_(NSMakeRange(start, length), None)
                    if box is not None:
                        line.append(Region(match[0], bounds(box.boundingBox()), float(top.confidence())))
                lines.append(line or [Region(text, bounds(observation.boundingBox()), float(top.confidence()))])
            return lines


class TesseractOCR:
    def __init__(self):
        self.executable = shutil.which("tesseract")
        if not self.executable:
            raise ValueError("Tesseractがインストールされていません。")
        output = subprocess.run([self.executable, "--list-langs"], capture_output=True, check=True, timeout=8)
        languages = output.stdout.decode("utf-8", errors="replace").splitlines()
        if "jpn" not in languages:
            raise ValueError("Tesseractの日本語データ（jpn）を導入してください。")
        self.language = "jpn+eng" if "eng" in languages else "jpn"
        self.vertical = "jpn_vert" in languages

    def read(self, image):
        from csv import DictReader

        language = self.language
        if self.vertical and image.height > image.width * 1.65:
            language = "jpn_vert+" + language
        result = subprocess.run([self.executable, "stdin", "stdout", "-l", language, "--dpi", "300", "tsv"],
                                input=png(image), capture_output=True, check=True, timeout=90)
        lines = {}
        for row in DictReader(result.stdout.decode("utf-8").splitlines(), delimiter="\t"):
            if row["level"] != "5" or not row["text"].strip():
                continue
            left, top, width, height = (int(row[key]) for key in ("left", "top", "width", "height"))
            key = tuple(row[key] for key in ("block_num", "par_num", "line_num"))
            lines.setdefault(key, []).append(Region(row["text"], (left, top, left + width, top + height),
                                                     max(0, min(1, float(row["conf"]) / 100))))
        return list(lines.values())
