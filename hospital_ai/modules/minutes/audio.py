"""音声の変換・分割（FFmpeg）と、ローカルでの文字起こし（whisper.cpp）。

外部のコマンドはすべてこのファイルから呼ぶ。テストでは Tools を差し替える。
"""
from dataclasses import dataclass
import json
import platform
from pathlib import Path
import re
import shutil
import subprocess

from ...core.jobs import JobError


AUDIO_KINDS = ("mp3", "m4a", "wav", "aac", "ogg", "oga", "opus", "flac", "wma", "webm", "mp4", "mov", "3gp", "amr")
# 仕様：モノラル・16kHz・48kbps の MP3。
ENCODE = ("-vn", "-ac", "1", "-ar", "16000", "-c:a", "libmp3lame", "-b:a", "48k")
SILENCE_FILTER = "silencedetect=noise=-35dB:d=0.6"
# 区切りの目安の前後で、この秒数以内の無音を探して区切る（言葉の途中で切らない）。
SILENCE_WINDOW = 60
# Whisper が無音部分で出しやすい定型の誤認識。
HALLUCINATIONS = re.compile(
    r"^(?:ご視聴(?:いただき)?ありがとうございました|チャンネル登録.*|字幕(?:作成|提供).*|おやすみなさい|"
    r"(?:\(|（)?(?:音楽|拍手|笑い|無音)(?:\)|）)?|♪+)[。！!]?$"
)


@dataclass(frozen=True)
class Chunk:
    start: float
    end: float

    @property
    def duration(self):
        return self.end - self.start


def command_path(name):
    if not name:
        return None
    path = Path(name)
    if path.is_absolute():
        return str(path) if path.is_file() else None
    return shutil.which(name)


class Tools:
    """サーバーPC内の FFmpeg・whisper.cpp を実行する。"""

    def __init__(self, settings):
        self.settings = settings

    def status(self):
        model = self.settings.whisper_model
        return {
            "ffmpeg": command_path(self.settings.ffmpeg) is not None,
            "ffprobe": command_path(self.settings.ffprobe) is not None,
            "whisper": command_path(self.settings.whisper_cli) is not None,
            "model": bool(model) and Path(model).is_file(),
            "japanese_hint": platform.system() != "Windows",
        }

    def _run(self, args, *, timeout, message, cwd=None):
        executable = command_path(args[0])
        if executable is None:
            raise JobError(message + "（コマンドが見つかりません。導入手順書を確認してください）")
        try:
            # 資料の内容やパスが例外メッセージに入っても画面へ出さない。
            return subprocess.run([executable, *args[1:]], capture_output=True, timeout=timeout, check=True, cwd=cwd,
                                  stdin=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            raise JobError(message + "（時間内に終わりませんでした）") from None
        except (subprocess.CalledProcessError, OSError):
            raise JobError(message) from None

    def duration(self, source):
        result = self._run([self.settings.ffprobe, "-v", "error", "-show_entries", "format=duration",
                            "-of", "default=noprint_wrappers=1:nokey=1", str(source)],
                           timeout=120, message="音声の長さを読み取れませんでした。音声ファイルか確認してください。")
        try:
            value = float(result.stdout.decode("ascii", "replace").strip().splitlines()[0])
        except (IndexError, ValueError):
            raise JobError("音声の長さを読み取れませんでした。音声ファイルか確認してください。") from None
        if not 0 < value < 24 * 3600:
            raise JobError("音声の長さを読み取れませんでした。音声ファイルか確認してください。")
        return value

    def silences(self, source, duration):
        result = self._run([self.settings.ffmpeg, "-hide_banner", "-nostats", "-i", str(source), "-vn",
                            "-af", SILENCE_FILTER, "-f", "null", "-"],
                           timeout=600 + duration, message="無音区間を調べられませんでした。")
        return parse_silences(result.stderr.decode("utf-8", "replace"))

    def encode(self, source, chunk, target):
        self._run([self.settings.ffmpeg, "-hide_banner", "-nostats", "-y", "-ss", f"{chunk.start:.3f}",
                   "-t", f"{chunk.duration:.3f}", "-i", str(source), *ENCODE, str(target)],
                  timeout=600 + chunk.duration, message="音声を変換できませんでした。ファイルが壊れていないか確認してください。")

    def transcribe(self, source, workdir, duration, hint=""):
        settings = self.settings
        if not settings.whisper_model or not Path(settings.whisper_model).is_file():
            raise JobError("文字起こしのモデルが見つかりません。設定の whisper_model を確認してください。")
        wav = workdir / "speech.wav"
        # whisper.cpp が確実に読める 16kHz・16bit の WAV に戻してから渡す。
        self._run([settings.ffmpeg, "-hide_banner", "-nostats", "-y", "-i", str(source), "-ac", "1", "-ar", "16000",
                   "-c:a", "pcm_s16le", str(wav)], timeout=600 + duration, message="文字起こし用の音声を準備できませんでした。")
        output = workdir / "speech"
        model = Path(settings.whisper_model)
        if not model.name.isascii():
            raise JobError("文字起こしのモデルのファイル名には、英数字だけを使ってください。")
        # Windows 版の whisper.cpp は、日本語を含むモデルのパスを開けずに異常終了する。
        # モデルのフォルダで実行し、英数字だけのファイル名で渡す。
        args = [settings.whisper_cli, "-m", model.name, "-f", str(wav), "-l", settings.whisper_language,
                "-oj", "-of", str(output), "-np"]
        if settings.whisper_threads:
            args += ["-t", str(settings.whisper_threads)]
        if settings.whisper_vad_model and Path(settings.whisper_vad_model).is_file():
            vad = Path(settings.whisper_vad_model)
            args += ["--vad", "-vm", vad.name if vad.parent == model.parent else str(vad)]
        if hint and hint_supported(hint):
            args += ["--prompt", hint]
        try:
            self._run(args, timeout=1800 + duration * 6, cwd=model.parent,
                      message="文字起こしができませんでした。モデルと空きメモリを確認してください。")
            try:
                data = json.loads(output.with_suffix(".json").read_text("utf-8", errors="replace"))
            except (OSError, ValueError):
                raise JobError("文字起こしの結果を読み取れませんでした。") from None
        finally:
            wav.unlink(missing_ok=True)
            output.with_suffix(".json").unlink(missing_ok=True)
        return parse_whisper(data)


def hint_supported(hint):
    """Windows 版の whisper.cpp は日本語の引数を文字化けさせるため、英数字以外のヒントは渡さない。"""
    return platform.system() != "Windows" or hint.isascii()


def parse_silences(log):
    silences, start = [], None
    for line in log.splitlines():
        if match := re.search(r"silence_start:\s*(-?[\d.]+)", line):
            start = max(0.0, float(match[1]))
        elif (match := re.search(r"silence_end:\s*([\d.]+)", line)) and start is not None:
            silences.append((start, float(match[1])))
            start = None
    return silences


def plan_chunks(duration, segment_seconds, silences=()):
    """区切りの目安（30分ごと等）に最も近い無音の中央で区切る。無音がなければ目安どおりに区切る。"""
    if duration <= segment_seconds * 1.1:
        return [Chunk(0.0, duration)]
    cuts, previous = [], 0.0
    target = segment_seconds
    while target < duration - segment_seconds * 0.1:
        nearby = [(start + end) / 2 for start, end in silences
                  if abs((start + end) / 2 - target) <= SILENCE_WINDOW and (start + end) / 2 > previous + 60]
        cut = min(nearby, key=lambda point: abs(point - target)) if nearby else target
        cuts.append(cut)
        previous = cut
        target = cut + segment_seconds
    edges = [0.0, *cuts, duration]
    return [Chunk(round(left, 3), round(right, 3)) for left, right in zip(edges, edges[1:])]


def parse_whisper(data):
    segments = []
    for entry in data.get("transcription", []) if isinstance(data, dict) else []:
        offsets = entry.get("offsets", {}) if isinstance(entry, dict) else {}
        text = entry.get("text") if isinstance(entry, dict) else None
        if not isinstance(text, str):
            continue
        start, end = offsets.get("from"), offsets.get("to")
        if not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
            continue
        segments.append({"start": start / 1000, "end": end / 1000, "text": text.strip()})
    return clean_segments(segments)


def clean_segments(segments):
    """定型の誤認識と、同じ文の連続（無音での繰り返し）を除く。"""
    cleaned = []
    for segment in segments:
        text = re.sub(r"\s+", " ", segment["text"]).strip()
        if not text or HALLUCINATIONS.match(text):
            continue
        if cleaned and cleaned[-1]["text"] == text:
            cleaned[-1]["end"] = segment["end"]
            continue
        cleaned.append(dict(segment, text=text))
    return cleaned


def clock(seconds):
    seconds = int(seconds)
    return f"{seconds // 3600:02d}:{seconds % 3600 // 60:02d}:{seconds % 60:02d}"


def transcript_text(segments):
    return "\n".join(f"[{clock(segment['start'])}] {segment['text']}" for segment in segments)
