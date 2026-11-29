import argparse
import os
from pathlib import Path
import platform
import shutil
import subprocess

from .core.config import load_settings


def server_environment(settings):
    mode, system = settings.ollama_device, platform.system()
    if (mode in {"rocm", "vulkan"} and system != "Windows") or (mode == "metal" and system != "Darwin"):
        raise ValueError("指定したOllama計算方式をこのOSでは利用できません。autoを指定してください。")
    env = dict(os.environ, OLLAMA_HOST=f"127.0.0.1:{settings.ollama_port}", OLLAMA_NO_CLOUD="1",
               OLLAMA_DEBUG="0", OLLAMA_DEBUG_LOG_REQUESTS="0")
    if mode == "rocm":
        env["OLLAMA_VULKAN"] = "0"
    if mode in {"vulkan", "cpu"}:
        env.update(OLLAMA_VULKAN="1" if mode == "vulkan" else "0", HIP_VISIBLE_DEVICES="-1",
                   ROCR_VISIBLE_DEVICES="-1", CUDA_VISIBLE_DEVICES="-1")
    if mode == "cpu":
        env["OLLAMA_LLM_LIBRARY"] = "cpu"
        env["GGML_VK_VISIBLE_DEVICES"] = "-1"
    return env


def main():
    parser = argparse.ArgumentParser(description="院内専用のローカルOllamaを起動する")
    parser.add_argument("--config", default="config.toml", type=Path)
    args = parser.parse_args()
    settings = load_settings(args.config)
    executable = shutil.which("ollama")
    if not executable:
        parser.error("先にOllamaを導入してください。")
    path = settings.ollama_log_path
    path.parent.mkdir(parents=True, exist_ok=True)
    env = server_environment(settings)
    print(f"Ollama を 127.0.0.1:{settings.ollama_port} で起動します。起動記録: {path}", flush=True)
    try:
        with path.open("wb") as log:
            return subprocess.run([executable, "serve"], env=env, stdout=log, stderr=subprocess.STDOUT).returncode
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
