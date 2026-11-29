from functools import lru_cache
import json
import subprocess
from time import perf_counter
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from PIL import Image
import pymupdf

from .fixtures import sample_image, sample_pdf
from .hardware import ENGINE_NAMES
from .imaging import normalized, text_and_regions
from .jobs import JobError, JobHandler, STATES
from .llm import ollama_backend
from .web import get_services, render, require_admin, verify_csrf


router = APIRouter(prefix="/admin/environment")
DEVICE_NAMES = {"rocm": "ROCm", "directml": "DirectML", "coreml": "CoreML", "cuda": "CUDA", "cpu": "CPU"}
PROBES = {"check": "動作テスト", "speed": "速度テスト"}


def initialize(db):
    with db.connect() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS core_diagnostics (id TEXT PRIMARY KEY, task TEXT NOT NULL, result TEXT)")


@lru_cache(maxsize=1)
def gpu_names(system):
    if system == "Windows":
        import winreg
        address = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
        names = []
        try:
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, address) as key:
                for index in range(winreg.QueryInfoKey(key)[0]):
                    part = winreg.EnumKey(key, index)
                    if not part.isdecimal():
                        continue
                    try:
                        with winreg.OpenKey(key, part) as device:
                            name = winreg.QueryValueEx(device, "DriverDesc")[0]
                        if name not in names:
                            names.append(name)
                    except OSError:
                        continue
        except OSError:
            pass
        return names
    if system == "Darwin":
        try:
            output = subprocess.run(["/usr/sbin/system_profiler", "SPDisplaysDataType", "-json"], capture_output=True, timeout=8, check=True)
            return [entry["sppci_model"] for entry in json.loads(output.stdout)["SPDisplaysDataType"] if "sppci_model" in entry]
        except (OSError, subprocess.SubprocessError, ValueError, KeyError):
            pass
    return []


def inspect_ollama(services):
    try:
        disabled, installed, running = services.llm.inspect()
    except (JobError, AttributeError, TypeError, ValueError):
        return None
    models = [item.get("name") for item in installed if isinstance(item, dict) and isinstance(item.get("name"), str)]
    mode = ollama_backend(services.settings.ollama_log_path)
    uses_gpu = any(isinstance(item, dict) and type(item.get("size_vram")) is int and item["size_vram"] > 0 for item in running)
    return {"local": disabled, "models": models, "backend": mode, "loaded": bool(running), "uses_gpu": uses_gpu}


def _check_engine(engine, image):
    start = perf_counter()
    recognized, _ = text_and_regions(engine.read(image))
    elapsed = (perf_counter() - start) * 1000
    return round(elapsed), "午前9時" in normalized(recognized)


def diagnostics_job(services):
    def run(job):
        with services.db.connect() as conn:
            row = conn.execute("SELECT task FROM core_diagnostics WHERE id=?", (job["target"],)).fetchone()
        if not row:
            raise JobError("動作確認をやり直してください。")
        environment = services.environment
        photo = sample_image()
        if row["task"] == "check":
            variants = [(ENGINE_NAMES[name], lambda chosen=engine: chosen) for name, engine in environment.engines.items()]
            images = [photo]
        else:
            variants = [(DEVICE_NAMES[name], factory) for name, factory in environment.rapid_variants.items()]
            with pymupdf.open(stream=sample_pdf(), filetype="pdf") as pdf:
                images = [photo]
                for page in pdf:
                    pix = page.get_pixmap(matrix=pymupdf.Matrix(2, 2), colorspace=pymupdf.csRGB)
                    images.append(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))
        outcomes = []
        for label, factory in variants:
            try:
                engine = factory()
                if row["task"] == "speed":
                    engine.read(photo)
                results = [_check_engine(engine, image) for image in images]
                outcomes.append({"label": label, "times": [total for total, _ in results], "recognized": results[0][1]})
            except Exception:
                outcomes.append({"label": label, "error": "この部品で見本を処理できませんでした。"})
        with services.db.connect() as conn:
            conn.execute("UPDATE core_diagnostics SET result=? WHERE id=?", (json.dumps(outcomes, ensure_ascii=False), job["target"]))
    return JobHandler("diagnostics", "動作環境のテスト", run)


@router.get("")
def diagnostics(request: Request, user=Depends(require_admin)):
    services = get_services(request)
    environment = services.environment
    with services.db.connect() as conn:
        history = conn.execute("SELECT d.task,d.result,j.status,j.error FROM core_diagnostics d "
                               "JOIN core_jobs j ON j.target=d.id AND j.module='core' AND j.kind='diagnostics' "
                               "WHERE j.uid=? ORDER BY j.created DESC LIMIT 5", (user.uid,)).fetchall()
    rows = [dict(row, outcomes=json.loads(row["result"] or "[]")) for row in history]
    if request.headers.get("HX-Request") == "true":
        return render(request, "environment_results.html", probes=PROBES, states=STATES, runs=rows)
    return render(request, "environment.html", hardware=environment.hardware, settings=services.settings,
                  issues=dict(environment.issues), engines=ENGINE_NAMES, devices=DEVICE_NAMES, probes=PROBES, states=STATES,
                  gpus=gpu_names(environment.hardware.system), ollama=inspect_ollama(services), runs=rows)


@router.post("")
async def test_environment(request: Request, user=Depends(require_admin)):
    services = get_services(request)
    async with request.form(max_files=0, max_fields=2) as form:
        verify_csrf(request, form)
        task = form.get("task")
    if not isinstance(task, str) or task not in PROBES:
        raise HTTPException(400, "動作テストまたは速度テストを選んでください。")
    key = uuid4().hex
    try:
        with services.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            services.queue.enqueue(conn, "core", "diagnostics", user.uid, key, priority=30)
            conn.execute("INSERT INTO core_diagnostics(id,task) VALUES(?,?)", (key, task))
    except JobError as exc:
        raise HTTPException(409, str(exc)) from None
    services.queue.wake.set()
    return RedirectResponse("/admin/environment#diagnostic-results", status_code=303)
