import argparse
import json
from pathlib import Path

from .core.config import load_settings
from .core.documents import read_document
from .core.fixtures import MIXED_TEXT, SAMPLE_LINES, write_reading_samples
from .core.imaging import normalized
from .core.ocr.rapid import prepare_models
from .core.ocr.service import discover_environment


def main():
    parser = argparse.ArgumentParser(description="読み取り用のモデル準備と、架空資料による両OSの比較")
    parser.add_argument("--config", default="config.toml", type=Path)
    sub = parser.add_subparsers(dest="task", required=True)
    install = sub.add_parser("prepare-models", help="初期設定時に固定ハッシュで公開モデルを照合・取得する")
    install.add_argument("--rocm", action="store_true", help="追加でPyTorch ROCm用のモデルを取得する")
    compare = sub.add_parser("compare", help="同じ架空資料で読み取り結果を確認する")
    compare.add_argument("--directory", default=Path("data/reading-samples"), type=Path)
    args = parser.parse_args()
    settings = load_settings(args.config)
    if args.task == "prepare-models":
        prepare_models(settings.ocr_models, "onnx")
        if args.rocm:
            prepare_models(settings.ocr_models, "torch")
        print("OCRモデルの準備が完了しました。")
        return

    environment = discover_environment(settings)
    summary = {"os": environment.hardware.system, "primary": environment.hardware.primary,
               "secondary": environment.hardware.secondary, "device": environment.hardware.device, "files": {}}
    expected = [normalized(SAMPLE_LINES[1]), normalized(MIXED_TEXT)]
    for file in write_reading_samples(args.directory):
        pages = read_document(file, file.suffix.lstrip("."), environment=environment)
        summary["files"][file.name] = [dict(number=page.number, method=page.method, evidence=page.evidence,
                                            contains_sample=[sample in normalized(page.text) for sample in expected]) for page in pages]
    output = args.directory / f"results-{environment.hardware.system}.json"
    output.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(output)


if __name__ == "__main__":
    main()
