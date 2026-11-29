from dataclasses import replace
import re

from fastapi.testclient import TestClient
import pymupdf
import pytest

from hospital_ai.app import create_app
from hospital_ai.core.config import Settings
from hospital_ai.core.documents import read_document
from hospital_ai.core.hardware import select_hardware
from hospital_ai.core.jobs import JobError
from hospital_ai.core.llm import Ollama
from hospital_ai.modules.note.service import NO_ANSWER


ORIGIN = "http://127.0.0.1"


class ExampleLLM:
    def __init__(self):
        self.passages = []

    def embed(self, texts):
        return [[1.0, 0.25] for _ in texts]

    def answer(self, instructions, question, passages):
        self.passages = passages
        if "存在しない" in question:
            return NO_ANSWER
        return "窓口は午前9時に開きます [1]。参照番号 [99]。"


def login(client, uid="demo"):
    response = client.post("/auth/development", data={"uid": uid}, headers={"Origin": ORIGIN}, follow_redirects=False)
    assert response.status_code == 303
    assert "HttpOnly" in response.headers["set-cookie"]


def csrf(client, path="/note"):
    response = client.get(path)
    assert response.status_code == 200
    return re.search(r'name="csrf" value="([^"]+)"', response.text)[1]


def book(client, title="架空の業務手順"):
    response = client.post("/note", data={"title": title, "csrf": csrf(client)}, follow_redirects=False)
    assert response.status_code == 303
    return response.headers["location"]


def demo_pdf():
    with pymupdf.open() as document:
        document.new_page().insert_text((72, 72), "The sample counter opens at 9 AM.")
        document.new_page()
        return document.tobytes()


@pytest.fixture
def example(tmp_path):
    settings = Settings(data_dir=tmp_path, modules=("note", "sample"), development=True)
    fake = ExampleLLM()
    app = create_app(settings, llm=fake, start_worker=False)
    with TestClient(app, base_url=ORIGIN) as client:
        yield app, client, fake


def test_pdf_question_has_persisted_citations(example):
    app, client, fake = example
    login(client)
    path = book(client)
    file = ("sample.pdf", demo_pdf(), "application/pdf")
    response = client.post(path + "/sources", files={"file": file, "csrf": (None, csrf(client, path))})
    assert response.status_code == 200
    assert "待機中" in response.text
    assert app.state.services.queue.step()
    assert "文字を読み取れなかったページが 1件" in client.get(path + "/status").text
    duplicate = client.post(path + "/sources", files={"file": file, "csrf": (None, csrf(client, path))})
    assert duplicate.status_code == 409
    assert len(list((app.state.services.settings.data_dir / "long_term").iterdir())) == 1

    response = client.post(path + "/questions", data={"question": "窓口は何時に開きますか？", "csrf": csrf(client, path)})
    assert response.status_code == 200
    assert app.state.services.queue.step()
    response = client.get(path + "/status")
    assert "午前9時" in response.text and "[1] sample.pdf" in response.text and "ページ 1" in response.text
    assert "[99]" not in response.text and "出典不明" in response.text
    assert "9 AM" in fake.passages[0]["本文"]
    with app.state.services.db.connect() as conn:
        citation = conn.execute("SELECT citations FROM note_messages").fetchone()[0]
        assert '"source_id"' in citation and '"start"' in citation

    client.post(path + "/questions", data={"question": "存在しない規程は？", "csrf": csrf(client, path)})
    assert app.state.services.queue.step()
    assert NO_ANSWER in client.get(path + "/status").text


def test_registered_sample_and_notebook_access(example):
    _, client, _ = example
    assert client.get("/note").status_code == 401
    assert client.post("/auth/development", data={"uid": "demo"}, headers={"Origin": "http://untrusted.invalid"}).status_code == 403
    login(client)
    assert 'href="/sample"' in client.get("/").text
    assert "機能の登録を確認" in client.get("/sample").text
    assert client.post("/note", data={"title": "test", "csrf": "invalid"}).status_code == 403
    path = book(client, "<script>test</script>")
    assert "&lt;script&gt;test&lt;/script&gt;" in client.get(path).text
    token = csrf(client, path)
    source = client.post(path + "/sources", data={"title": "見本", "text": "窓口は午前9時からです。", "csrf": token})
    assert source.status_code == 200
    assert client.post("/auth/logout", data={"csrf": token}).status_code == 200
    assert client.get(path).status_code == 401
    login(client, "check")
    assert client.get(path).status_code == client.get(path + "/status").status_code == 404
    assert client.post(path + "/questions", data={"csrf": csrf(client), "question": "本文は？"}).status_code == 404
    assert client.get("/jobs").text.count("資料の取り込み") == 0


def test_disabled_and_development_login_closed(tmp_path):
    settings = Settings(tmp_path, development=True, modules=("note", "sample"),
                        module_access={"sample": {"mode": "disabled"}})
    with TestClient(create_app(settings, start_worker=False), base_url=ORIGIN) as client:
        login(client)
        assert 'href="/sample"' not in client.get("/").text
        assert client.get("/sample").status_code == 403
    with TestClient(create_app(replace(settings, development=False), start_worker=False), base_url=ORIGIN) as client:
        assert "FileMakerから起動してください" in client.get("/").text
        assert client.post("/auth/development", data={"uid": "demo"}, headers={"Origin": ORIGIN}).status_code == 404


def test_queued_ingest_survives_restart(tmp_path):
    settings = Settings(tmp_path, development=True)
    with TestClient(create_app(settings, llm=ExampleLLM(), start_worker=False), base_url=ORIGIN) as client:
        login(client)
        path = book(client)
        client.post(path + "/sources", data={"title": "見本", "text": "架空の手順を登録します。", "csrf": csrf(client, path)})
        app = client.app
        with app.state.services.db.connect() as conn:
            conn.execute("UPDATE core_jobs SET status='running'")
    restarted = create_app(settings, llm=ExampleLLM(), start_worker=False)
    with TestClient(restarted, base_url=ORIGIN) as client:
        login(client)
        queue = restarted.state.services.queue
        queue.recover()
        assert queue.step()
        assert "完了" in client.get(path).text


def test_read_files(tmp_path):
    doc = tmp_path / "text"
    doc.write_bytes("架空のテキスト\r\n\r\n次の段落".encode("cp932"))
    assert read_document(doc, "txt")[1].text == "次の段落"
    with pytest.raises(JobError, match="ファイル形式"):
        read_document(doc, "pdf")
    with pymupdf.open() as document:
        document.new_page()
        doc.write_bytes(document.tobytes())
    with pytest.raises(JobError, match="読み取れる文字"):
        read_document(doc, "pdf")


def test_ocr_and_device_selection(tmp_path):
    settings = Settings(tmp_path)
    mac = select_hardware(settings, system="Darwin", ocr_engines=("vision", "rapidocr"), devices=("coreml", "cpu"))
    assert (mac.primary, mac.secondary, mac.device) == ("vision", "rapidocr", "coreml")
    windows = select_hardware(settings, system="Windows", ocr_engines=("rapidocr", "tesseract"), devices=("directml", "cpu"))
    assert (windows.primary, windows.secondary, windows.device) == ("rapidocr", "tesseract", "directml")
    with pytest.raises(ValueError, match="別々"):
        select_hardware(replace(settings, primary_ocr="rapidocr", secondary_ocr="rapidocr"))
    with pytest.raises(ValueError, match="利用できません"):
        select_hardware(replace(settings, device="rocm"))


def test_ollama_refuses_to_send_data_if_cloud_enabled(tmp_path, monkeypatch):
    client = Ollama(Settings(tmp_path))
    paths = []

    def simulate(path, body=None):
        paths.append(path)
        return {"cloud": {"disabled": False}}

    monkeypatch.setattr(client, "_request", simulate)
    with pytest.raises(JobError, match="クラウド"):
        client.embed(["架空の資料"])
    with pytest.raises(JobError, match="クラウド"):
        client.answer("回答", "架空の質問", [])
    assert paths == ["/api/status", "/api/status"]
