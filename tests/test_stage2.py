from dataclasses import replace
from html import unescape
from io import BytesIO
import json
import re

from fastapi.testclient import TestClient
import pytest
from PIL import Image

from hospital_ai.app import create_app
from hospital_ai.core.config import Settings
from hospital_ai.core.documents import read_document
from hospital_ai.core.fixtures import MIXED_TEXT, SAMPLE_LINES, sample_image, sample_pdf
from hospital_ai.core.hardware import Hardware, Region
from hospital_ai.core.imaging import read_image
from hospital_ai.core.jobs import JobError
from hospital_ai.core.llm import Ollama
from hospital_ai.core.ocr.service import Environment
from hospital_ai.modules.note.evidence import highlights, locate_highlights, preview_annotations
from test_stage1 import ExampleLLM, ORIGIN, book, csrf, login


class ExampleOCR:
    def __init__(self):
        self.text = "窓口は午前9時に開きます。"
        self.calls = 0

    def read(self, image):
        self.calls += 1
        return [[Region(self.text, (50, 50, 450, 110), 0.67)]]


def environment(settings, engine=None):
    return Environment(Hardware("Test", "rapidocr" if engine else None, None, "cpu"),
                       {"rapidocr": engine} if engine else {}, {}, {}, settings)


def file_upload(client, path, name, value):
    response = client.post(path + "/sources", files={"file": (name, value), "csrf": (None, csrf(client, path))})
    assert response.status_code == 200
    return re.search(r'href="(/note/\w+/sources/\w+)"', response.text)[1]


def test_existing_citations_and_source_access(tmp_path):
    settings = Settings(tmp_path, development=True)
    app = create_app(settings, llm=ExampleLLM(), start_worker=False, environment=environment(settings))
    with TestClient(app, base_url=ORIGIN) as client:
        login(client)
        path = book(client)
        source = file_upload(client, path, "sample.pdf", sample_pdf())
        queue = app.state.services.queue
        assert queue.step()
        assert client.post(path + "/questions", data={"question": "窓口は何時に開きますか？", "csrf": csrf(client, path)}).status_code == 200
        assert queue.step()
        response = client.get(path)
        url = unescape(re.search(r'href="([^\"]+)"[^>]*>\[1\] sample.pdf', response.text)[1])
        assert url.startswith(source + "?") and "page=1" in url
        reader = client.get(url)
        assert reader.status_code == 200 and "<mark>" in reader.text and "午前9時" in reader.text
        assert "<mark>窓口は午前9時に開きます</mark>" in reader.text
        assert "架空の院内窓口案内" not in re.search(r"<mark>(.*?)</mark>", reader.text, re.DOTALL)[1]
        assert "page-preview" in reader.text and '"kind": "quote"' in reader.text
        assert client.get(source + "/preview/1").headers["content-type"] == "image/jpeg"
        assert "attachment" in client.get(source + "/original").headers["content-disposition"]
        assert client.get(url.replace("page=1", "page=2")).status_code == 404

        # 第1段階の出典形式とページ未作成状態を再現する。アップグレード後も同じ回答から開ける。
        with app.state.services.db.connect() as conn:
            conn.execute("DELETE FROM note_pages")
            conn.execute("DELETE FROM note_migrations")
            row = conn.execute("SELECT id,citations FROM note_messages").fetchone()
            old = json.loads(row["citations"])
            for item in old:
                item.pop("page")
                item.pop("quote")
                item.pop("highlights")
            conn.execute("UPDATE note_messages SET citations=? WHERE id=?", (json.dumps(old), row["id"]))

    resumed = create_app(settings, llm=ExampleLLM(), start_worker=False, environment=environment(settings))
    with TestClient(resumed, base_url=ORIGIN) as client:
        login(client)
        assert "回答時の引用" in client.get(url).text
        assert resumed.state.services.queue.step()
        assert "<mark>" in client.get(url).text
        login(client, "check")
        assert client.get(url).status_code == 404
        assert client.get(source + "/preview/1").status_code == 404
        assert client.get(source + "/original").status_code == 404
        assert client.get("/admin/environment").status_code == 403


def test_model_quotes_have_to_match_original_and_limit_highlight(tmp_path):
    class FocusedLLM(ExampleLLM):
        def answer(self, instructions, question, passages):
            return ('窓口は午前9時に開き、午後5時に閉まります。[1]\n'
                    '根拠JSON:[{"番号":1,"引用":"午前9時"},{"番号":1,"引用":"午後5時"},'
                    '{"番号":1,"引用":"午前11時"}]')

    settings = Settings(tmp_path, development=True)
    app = create_app(settings, llm=FocusedLLM(), start_worker=False, environment=environment(settings))
    with TestClient(app, base_url=ORIGIN) as client:
        login(client)
        path = book(client)
        file_upload(client, path, "sample.pdf", sample_pdf())
        assert app.state.services.queue.step()
        assert client.post(path + "/questions", data={"question": "開閉の時刻は？", "csrf": csrf(client, path)}).status_code == 200
        assert app.state.services.queue.step()
        answer = client.get(path).text
        assert "根拠JSON" not in answer
        url = unescape(re.search(r'href="([^\"]+)"[^>]*>\[1\] sample.pdf', answer)[1])
        reader = client.get(url).text
        assert re.findall(r"<mark>(.*?)</mark>", reader) == ["午前9時", "午後5時"]
        annotations = json.loads(unescape(re.search(r"data-regions='([^']*)'", reader)[1]))
        assert len([item for item in annotations if item["kind"] == "quote"]) == len("午前9時午後5時")
        assert 'title="ポータルに戻る">院内AI基盤</a>' in reader and 'brand-mark' not in reader


def test_wrapped_evidence_and_coarse_ocr_coordinates():
    quote = '院内の窓口に関する案内。土曜はお休みです。受付番号は見本\n42を使用します。'
    reference = dict(number=1, start=0, quote=quote)
    reference['highlights'] = highlights(reference, '受付番号は見本42です。[1]')
    spans = locate_highlights(quote, reference)
    assert [quote[a:b] for a, b in spans] == ['受付番号は見本\n42']
    line = dict(start=quote.index('受付番号'), end=len(quote), bounds=[5, 8, 180, 27], confidence=None)
    assert preview_annotations([line], spans, None) == [{"kind": "quote-coarse", "bounds": line['bounds']}]
    assert preview_annotations([line], [], (0, len(quote))) == [{"kind": "context", "bounds": line['bounds']}]


def test_patient_table_uses_coordinates_for_model_and_citation(tmp_path):
    class TableOCR:
        def read(self, image):
            columns = (
                ((30, 120, 30, "病院名"), (30, 145, 75, "見本さくら病院"),
                 (30, 145, 105, "見本みどり病院"), (30, 145, 135, "見本あおぞら病院")),
                ((190, 230, 30, "入院"), (190, 230, 75, "1,234"), (190, 230, 105, "2,345")),
                ((285, 325, 34, "外来"), (285, 325, 76, "3,456"), (285, 325, 107, "4,567"),
                 (285, 325, 136, "5,678")),
            )
            return [[Region(text, (left, y, right, y + 14), 0.97)]
                    for column in columns for left, right, y, text in column]

    class TableLLM(ExampleLLM):
        def answer(self, instructions, question, passages):
            assert passages == [{"番号": 1, "本文": "病院名 | 入院 | 外来\n見本みどり病院 | 2,345 | 4,567"}]
            return "見本みどり病院は入院2,345人、外来4,567人です。[1]"

    settings = Settings(tmp_path, development=True)
    app = create_app(settings, llm=TableLLM(), start_worker=False, environment=environment(settings, TableOCR()))
    with TestClient(app, base_url=ORIGIN) as client:
        login(client)
        path = book(client)
        png = BytesIO()
        sample_image().save(png, format="PNG")
        file_upload(client, path, "table.png", png.getvalue())
        queue = app.state.services.queue
        assert queue.step()
        assert client.post(path + "/questions", data={"question": "見本みどりの患者実績は？", "csrf": csrf(client, path)}).status_code == 200
        assert queue.step()
        answer = client.get(path).text
        assert "入院2,345人、外来4,567人" in answer
        url = unescape(re.search(r'href="([^\"]+)"[^>]*>\[1\] table.png', answer)[1])
        reader = client.get(url).text
        assert re.findall(r"<mark>(.*?)</mark>", reader) == ["見本みどり病院", "2,345", "4,567"]

        assert client.post(path + "/questions", data={"question": "見本あおぞらの患者数は？", "csrf": csrf(client, path)}).status_code == 200
        assert queue.step()
        assert "登録された資料には該当する記載が見つかりませんでした。" in client.get(path).text


@pytest.mark.parametrize(("filename", "question", "labels", "expected", "other"), [
    ("ledger.png", "消耗品費の決算額は？", ("科目", "予算額", "決算額"),
     ("消耗品費", "12,000", "9,000"), ("通信費", "3,000", "2,500")),
    ("roster.png", "見本花子の所属と役職は？", ("職員名", "所属", "役職"),
     ("見本花子", "総務課", "係長"), ("架空太郎", "情報課", "主任")),
    ("ledger.csv", "消耗品費の決算額は？", ("科目", "予算額", "決算額"),
     ("消耗品費", "12,000", "9,000"), ("通信費", "3,000", "2,500")),
    ("ledger.xlsx", "消耗品費の決算額は？", ("科目", "予算額", "決算額"),
     ("消耗品費", None, "9,000"), ("通信費", "3,000", "2,500")),
])
def test_generic_table_supplies_headers_and_target_row(tmp_path, filename, question, labels, expected, other):
    import csv
    from io import StringIO

    class TableOCR:
        def read(self, image):
            return [[Region(records[y][x], (30 + 110*x, 30 + 23*y, 100 + 110*x, 44 + 23*y), 0.97)]
                    for x in range(3) for y in range(3)]

    class TableLLM(ExampleLLM):
        def answer(self, instructions, question, passages):
            assert passages[0]["本文"].splitlines() == [" | ".join(labels),
                                                     " | ".join(value or "（空欄）" for value in expected)]
            return f"{expected[0]}は{expected[-1]}です。[1]"

    records = (labels, other, expected)
    buffer = BytesIO()
    if filename.endswith(".png"):
        sample_image().save(buffer, format="PNG")
    elif filename.endswith(".csv"):
        csv_text = StringIO()
        csv.writer(csv_text).writerows(records)
        buffer.write(csv_text.getvalue().encode("utf-8"))
    else:
        from openpyxl import Workbook

        book_file = Workbook()
        book_file.active.append(("架空の決算報告書",))
        book_file.active.append(labels)
        for index in range(25):
            book_file.active.append((f"科目{index}", *other[1:]))
        book_file.active.append(expected)
        book_file.save(buffer)
        book_file.close()

    settings = Settings(tmp_path, development=True)
    app = create_app(settings, llm=TableLLM(), start_worker=False, environment=environment(settings, TableOCR()))
    with TestClient(app, base_url=ORIGIN) as client:
        login(client)
        path = book(client)
        file_upload(client, path, filename, buffer.getvalue())
        queue = app.state.services.queue
        assert queue.step()
        assert client.post(path + "/questions", data={"question": question, "csrf": csrf(client, path)}).status_code == 200
        assert queue.step()
        answer = client.get(path).text
        assert f"{expected[0]}は{expected[-1]}です。" in answer
        url = unescape(re.search(r'href="([^\"]+)"[^>]*>\[1\] ' + re.escape(filename), answer)[1])
        reader = client.get(url).text
        assert any(expected[-1] in quote for quote in re.findall(r"<mark>(.*?)</mark>", reader, re.DOTALL))
        if filename.endswith(".xlsx"):
            assert "page=2" in url


def test_ocr_reread_updates_page_and_index(tmp_path):
    settings = Settings(tmp_path, development=True)
    native = ExampleOCR()
    app = create_app(settings, llm=ExampleLLM(), start_worker=False, environment=environment(settings, native))
    with TestClient(app, base_url=ORIGIN) as client:
        login(client)
        path = book(client)
        png = BytesIO()
        sample_image().save(png, format="TIFF", save_all=True, append_images=[sample_image()])
        source = file_upload(client, path, "sample.tiff", png.getvalue())
        assert "順番待ち" in client.get(path + "/status").text
        queue = app.state.services.queue
        assert queue.step()
        assert "午前9時" in client.get(source).text
        assert '"kind": "low"' in client.get(source).text
        assert "午前9時" in client.get(source + "?page=2").text
        native.text = "窓口は午後1時に開きます。これは架空の窓口の案内です。"
        calls_before_reread = native.calls
        response = client.post(source + "/reread/1", data={"mode": "ocr", "csrf": csrf(client, path)}, follow_redirects=False)
        assert response.status_code == 303 and queue.step()
        assert native.calls == calls_before_reread + 1
        assert "午後1時" in client.get(source + "?page=1").text
        assert "午前9時" in client.get(source + "?page=2").text
        with app.state.services.db.connect() as conn:
            pages = conn.execute("SELECT page_number,text FROM note_chunks ORDER BY page_number").fetchall()
        assert "午後1時" in pages[0]["text"] and "午前9時" in pages[1]["text"]


def test_pdf_detection_and_image_classes(tmp_path, monkeypatch):
    import hospital_ai.core.pdf
    import hospital_ai.core.imaging

    path = tmp_path / "synthetic.pdf"
    path.write_bytes(sample_pdf())
    supplied = iter([
        [[Region(line, (50, 40 + n * 100, 600, 80 + n * 100), 0.97)] for n, line in enumerate(SAMPLE_LINES)],
        [[Region(SAMPLE_LINES[1], (330, 130, 850, 200), 0.93)]],
        [[Region("架空の順番待ち案内", (165, 200, 900, 310), 0.98)],
         [Region(MIXED_TEXT, (180, 645, 980, 729), 0.97)]],
    ])
    monkeypatch.setattr(hospital_ai.core.pdf, "ocr_lines", lambda *args, **kwargs: (next(supplied), "sample"))
    settings = Settings(tmp_path)
    fake = environment(settings, ExampleOCR())
    pages = read_document(path, "pdf", environment=fake)
    assert [page.method for page in pages] == ["text", "ocr", "mixed"]
    assert MIXED_TEXT in pages[2].text and pages[0].evidence["agreement"] >= 0.85
    assert pages[0].regions[0].bounds[2] > pages[0].regions[0].bounds[0]
    monkeypatch.setattr(hospital_ai.core.imaging, "ocr_lines", lambda *args, **kwargs: ([], None))
    assert read_image(Image.new("RGB", (800, 600), "white"), 1, fake, "auto").evidence["classification"] == "none"
    monkeypatch.setattr(hospital_ai.core.imaging, "ocr_lines", lambda *args, **kwargs: ([[Region("名札", (4, 9, 42, 30), 0.88)]], "sample"))
    assert read_image(Image.new("RGB", (800, 600), "white"), 1, fake, "auto").evidence["classification"] == "partial"


def test_windows_image_ocr_retries_split_latin_letters(tmp_path, monkeypatch):
    import hospital_ai.core.imaging

    bounds = (18, 25, 120, 55)
    lines = [[Region("l<odaira", bounds, None), Region("City", (135, 25, 190, 55), None)],
             [Region("l<other", (18, 70, 120, 100), None)]]
    monkeypatch.setattr(hospital_ai.core.imaging, "ocr_lines", lambda *args, **kwargs: (lines, "windows"))

    class CroppedOCR:
        def __init__(self):
            self.results = iter(["Kodaira", "Unexpected"])

        def read(self, image):
            assert image.size == (118, 46)
            return [[Region(next(self.results), (8, 8, 110, 38), None)]]

    engine = CroppedOCR()
    env = Environment(Hardware("Windows", "windows", None, "cpu"), {"windows": engine}, {}, {}, Settings(tmp_path))
    page = read_image(Image.new("RGB", (240, 140)), 1, env, "auto")
    assert page.text == "Kodaira City\nl<other\n"
    assert page.regions[0].bounds == bounds
    assert page.text[page.regions[0].start:page.regions[0].end] == "Kodaira"


def test_no_text_region_skips_recognition(tmp_path):
    class Detector(ExampleOCR):
        def detect(self, image):
            return []

    engine = Detector()
    page = read_image(Image.new("RGB", (800, 600), "white"), 1, environment(Settings(tmp_path), engine), "auto")
    assert page.method == "skip" and page.evidence["classification"] == "none"
    assert engine.calls == 0


def test_pdf_with_unmatched_text_layer_uses_ocr(tmp_path, monkeypatch):
    import hospital_ai.core.pdf

    path = tmp_path / "mixed.pdf"
    path.write_bytes(sample_pdf())
    regions = [[Region("示された情報は設備点検の案内です。", (40, 40, 570, 150), 0.98)]]
    monkeypatch.setattr(hospital_ai.core.pdf, "ocr_lines", lambda *args, **kwargs: (regions, "sample"))
    pages = read_document(path, "pdf", environment=environment(Settings(tmp_path), ExampleOCR()))
    assert pages[0].method == "ocr" and pages[0].evidence["agreement"] < 0.62
    assert "設備点検" in pages[0].text and "午前9時" not in pages[0].text


def test_office_documents_keep_locations(tmp_path):
    from docx import Document
    from openpyxl import Workbook
    from pptx import Presentation
    from pptx.util import Inches

    word = tmp_path / "word.docx"
    document = Document()
    document.add_heading("受付の説明", level=1)
    document.add_paragraph("窓口は1階です。")
    document.sections[0].header.paragraphs[0].text = "架空のヘッダー"
    document.add_table(rows=1, cols=1).cell(0, 0).text = "架空の表"
    png = BytesIO()
    sample_image().save(png, format="PNG")
    document.add_picture(png)
    document.save(word)
    ocr = ExampleOCR()
    pages = read_document(word, "docx", environment=environment(Settings(tmp_path), ocr))
    assert any("受付の説明" in page.label and "窓口" in page.text for page in pages)
    assert any("ヘッダー" in page.label and "架空のヘッダー" in page.text for page in pages)
    assert any("架空の表" == page.text for page in pages)
    assert any("埋め込み画像" in page.label and "午前9時" in page.text for page in pages)

    xlsx = tmp_path / "table.xlsx"
    spreadsheet = Workbook()
    spreadsheet.active.title = "見本表"
    spreadsheet.active["B2"] = "窓口の位置"
    spreadsheet.save(xlsx)
    page = read_document(xlsx, "xlsx")[0]
    assert "見本表・A2:B2" == page.label and "B2: 窓口の位置" in page.text

    pptx = tmp_path / "slides.pptx"
    slides = Presentation()
    slide = slides.slides.add_slide(slides.slide_layouts[6])
    slide.shapes.add_textbox(Inches(1), Inches(1), Inches(6), Inches(1)).text = "架空の案内"
    slides.save(pptx)
    page = read_document(pptx, "pptx")[0]
    assert page.label == "スライド 1" and "架空の案内" in page.text
    with pytest.raises(JobError, match="Office文書"):
        read_document(xlsx, "docx")


def test_ocr_fallback_and_manual_policy(tmp_path):
    class Broken:
        def read(self, image):
            raise RuntimeError("device unavailable")

    settings = Settings(tmp_path)
    auto = Environment(Hardware("Windows", "windows", "rapidocr", "cpu"),
                       {"windows": Broken(), "rapidocr": ExampleOCR()}, {}, {}, settings)
    assert auto.recognize(sample_image())[1] == "rapidocr"
    manual = replace(auto, settings=replace(settings, primary_ocr="windows"))
    with pytest.raises(JobError, match="読み取れませんでした"):
        manual.recognize(sample_image())


def test_admin_diagnostics_runs_via_queue(tmp_path):
    settings = Settings(tmp_path, development=True, modules=())
    native = ExampleOCR()
    app = create_app(settings, llm=ExampleLLM(), start_worker=False, environment=environment(settings, native))
    with TestClient(app, base_url=ORIGIN) as client:
        login(client)
        url = "/admin/environment"
        assert "動作環境の確認" in client.get(url).text
        assert client.post(url, data={"task": "check", "csrf": csrf(client, url)}, follow_redirects=False).status_code == 303
        assert 'hx-trigger="load delay:2s"' in client.get(url).text
        assert app.state.services.queue.step()
        fragment = client.get(url, headers={"HX-Request": "true"}).text
        assert "見本文字を検出" in fragment and "<html" not in fragment


def test_admin_selects_installed_local_answer_model(tmp_path, monkeypatch):
    settings = Settings(tmp_path, development=True)
    primary, alternate = settings.answer_model, "sample-chat:4b"
    embedding = settings.embedding_model
    models = {
        primary: {"capabilities": ["completion", "thinking"]},
        alternate: {"capabilities": ["completion"]},
        embedding: {"capabilities": ["embedding"]},
        "remote-alias": {"capabilities": ["completion"], "remote_host": "https://example.invalid"},
        "sample:cloud": {"capabilities": ["completion"]},
    }
    calls = []
    cloud_disabled = True

    def respond(self, path, body=None, *, timeout=None):
        if path == "/api/status":
            return {"cloud": {"disabled": cloud_disabled}}
        if path == "/api/tags":
            return {"models": [{"name": name} for name in models]}
        if path == "/api/show":
            return models[body["model"]]
        calls.append((path, body["model"]))
        if path == "/api/embed":
            return {"embeddings": [[1.0, 0.25] for _ in body["input"]]}
        assert path == "/api/chat"
        return {"message": {"content": "窓口は午前9時に開きます。[1]"}}

    monkeypatch.setattr(Ollama, "_request", respond)
    app = create_app(settings, start_worker=False, environment=environment(settings))
    url = "/admin/environment"
    target = url + "/answer-model"
    with TestClient(app, base_url=ORIGIN) as client:
        login(client)
        page = client.get(url).text
        assert "モデルの読み込み" not in page and "読み込み中のモデルなし" not in page
        assert "<dt>インストール済み</dt>" in page
        assert f'<option value="{primary}" selected>' in page
        assert f'<option value="{alternate}">' in page
        for invalid in (embedding, "remote-alias", "sample:cloud", "uninstalled"):
            assert f'<option value="{invalid}"' not in page
            assert client.post(target, data={"answer_model": invalid, "csrf": csrf(client, url)}).status_code == 400
        assert client.post(target, data={"answer_model": alternate}).status_code == 403
        cloud_disabled = False
        assert f'<option value="{alternate}">' not in client.get(url).text
        assert client.post(target, data={"answer_model": alternate, "csrf": csrf(client, url)}).status_code == 400
        cloud_disabled = True
        assert client.post(target, data={"answer_model": alternate, "csrf": csrf(client, url)}, follow_redirects=False).status_code == 303
        assert f'<option value="{alternate}" selected>' in client.get(url).text
        path = book(client)
        file_upload(client, path, "sample.txt", "窓口は午前9時に開きます。".encode())
        assert app.state.services.queue.step()
        assert client.post(path + "/questions", data={"question": "窓口は何時に開きますか？", "csrf": csrf(client, path)}).status_code == 200
        assert app.state.services.queue.step()
        assert ("/api/chat", alternate) in calls and ("/api/chat", primary) not in calls
        assert {model for endpoint, model in calls if endpoint == "/api/embed"} == {embedding}
        login(client, "check")
        assert client.post(target, data={"answer_model": primary, "csrf": csrf(client, "/")}).status_code == 403

    restarted = create_app(settings, start_worker=False, environment=environment(settings))
    with TestClient(restarted, base_url=ORIGIN) as client:
        login(client)
        assert f'<option value="{alternate}" selected>' in client.get(url).text
        with restarted.state.services.db.connect() as conn:
            records = conn.execute("SELECT details FROM core_audit_logs WHERE action='answer_model_changed'").fetchall()
        assert [json.loads(row["details"]) for row in records] == [{"previous": primary, "current": alternate}]


def test_explicit_ollama_backend_requires_confirmation(tmp_path, monkeypatch):
    settings = Settings(tmp_path, ollama_device="rocm")
    settings.ollama_log_path.write_text('inference compute library=Vulkan\n', encoding="utf-8")
    ollama = Ollama(settings)
    reached = []

    def respond(path, body=None):
        reached.append(path)
        return {"cloud": {"disabled": True}}

    monkeypatch.setattr(ollama, "_request", respond)
    with pytest.raises(JobError, match="計算方式"):
        ollama.embed(["見本の資料"])
    assert reached == ["/api/status"]
