import json
from io import BytesIO
import re
from zipfile import ZipFile

from docx import Document
from docx.enum.style import WD_STYLE_TYPE
from docx.oxml import OxmlElement
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw
import pymupdf

from hospital_ai.app import create_app
from hospital_ai.core.config import Settings
from hospital_ai.core.hardware import Region
from hospital_ai.modules.mask.detect import discover_names, find_matches
from hospital_ai.modules.mask.output import make_output
from hospital_ai.modules.mask.service import load_json
from test_stage1 import ExampleLLM, ORIGIN, csrf, login
from test_stage2 import environment
from test_stage6 import new_work, send_files


class SampleOCR:
    def __init__(self):
        self.calls = 0

    def read(self, image):
        self.calls += 1
        if image.width > 450:
            return [[Region("HEADING", (30, 23, 110, 45), .98)],
                    [Region("sample@example.invalid", (190, 290, 480, 330), .42)]]
        return [[Region("sample@example.invalid", (18, 18, 200, 42), .62)]]


def sample_jpeg():
    image = Image.new("RGB", (320, 160), "white")
    draw = ImageDraw.Draw(image)
    draw.text((18, 18), "sample@example.invalid", fill="black")
    draw.rectangle((220, 55, 280, 120), fill="red")
    exif = image.getexif()
    exif[315] = "private image marker"
    output = BytesIO()
    image.save(output, "JPEG", exif=exif)
    return output.getvalue()


def sample_docx(image):
    doc = Document()
    doc.core_properties.author = "private property marker"
    p = doc.add_paragraph("山田")
    p.add_run("太郎")
    hidden = p.add_run("private hidden marker")
    hidden.font.hidden = True
    hidden_style = doc.styles.add_style("Hidden Sample", WD_STYLE_TYPE.CHARACTER)
    hidden_style.font.hidden = True
    p.add_run("private styled marker", hidden_style)
    deleted = OxmlElement("w:del")
    run = OxmlElement("w:r")
    text = OxmlElement("w:delText")
    text.text = "private deletion marker"
    run.append(text)
    deleted.append(run)
    p._p.append(deleted)
    doc.add_comment(p.runs[0], text="private comment marker", author="Tester")
    doc.sections[0].header.paragraphs[0].text = "連絡先 sample@example.invalid"
    doc.sections[0].footer.paragraphs[0].text = "CASE-777"
    doc.add_picture(BytesIO(image))
    out = BytesIO()
    doc.save(out)
    return out.getvalue()


def sample_scanned_pdf(image):
    with pymupdf.open() as doc:
        first = doc.new_page(width=320, height=160)
        first.insert_image(first.rect, stream=image)
        second = doc.new_page(width=320, height=180)
        second.insert_text((14, 16), "HEADING")
        second.insert_image((40, 58, 260, 168), stream=image)
        return doc.tobytes()


def start(tmp_path, ocr):
    settings = Settings(tmp_path, modules=("mask",), development=True)
    backend = environment(settings, ocr)
    backend.faces = lambda image: ([(.67, .34, .88, .76)], "cpu")
    return create_app(settings, llm=ExampleLLM(), start_worker=False, environment=backend)


def edit(client, path, values, expected=303):
    page = client.get(path)
    assert page.status_code == 200
    revision = re.search(r'name="revision" value="([^"]+)"', page.text)[1]
    result = client.post(path, data={"csrf": csrf(client, path), "revision": revision, **values}, follow_redirects=False)
    assert result.status_code == expected, result.text
    return result


def reviewed(service, path, file, page):
    item = service.storage.expiring(path.rsplit("/", 1)[1])
    return load_json(item, f"candidates-{file}-{page}")


def test_formats_face_and_safe_outputs(tmp_path):
    ocr = SampleOCR()
    app = start(tmp_path, ocr)
    services = app.state.services
    with TestClient(app, base_url=ORIGIN) as client:
        login(client, "check")
        path = new_work(client)
        jpg = sample_jpeg()
        files = [("scan.pdf", sample_scanned_pdf(jpg)), ("photo.jpg", jpg), ("word.docx", sample_docx(jpg)),
                 ("text.txt", "山田 太郎\nCASE-777".encode("utf-8"))]
        assert send_files(client, path, files).status_code == 303
        assert services.queue.step()
        assert "確認・調整を始める" in client.get(path).text
        assert "混在" in client.get(path + "/review/1/2").text
        image_path = path + "/review/2/1"
        assert "文字が一部に写った写真" in client.get(image_path).text
        assert client.get(image_path + "/image").headers["content-type"] == "image/jpeg"
        face = next(candidate for candidate in reviewed(services, path, 2, 1) if candidate["category"] == "顔")
        assert not face["enabled"]
        calls = ocr.calls
        edit(client, image_path, {"action": "candidate", "target": face["id"], "enabled": "yes", "method": "black"})
        assert services.queue.step() and ocr.calls == calls
        edit(client, image_path, {"action": "mode", "mode": "ocr"})
        assert services.queue.step() and ocr.calls == calls + 1
        edit(client, image_path, {"action": "keyword", "kind": "regex", "keyword": r"CASE-\d{3}"})
        assert services.queue.step()
        state = client.get(path + "/review/2/1?tab=list").text
        assert "CASE-777" in state and "2 / 2" in state and "人名A" in state

        token = csrf(client, path)
        def download(number):
            response = client.post(f"{path}/download/{number}", data={"csrf": token, "confirmed": "yes"})
            assert response.status_code == 200
            return response.content

        with Image.open(BytesIO(download(2))) as clean:
            assert not clean.getexif()
            assert max(clean.getpixel((250, 80))) < 15
        with ZipFile(BytesIO(download(3))) as package:
            xml = b"\n".join(package.read(name) for name in package.namelist() if name.endswith(".xml"))
            for marker in (b"sample@example.invalid", b"private hidden marker", b"private property marker",
                           b"private styled marker", b"private deletion marker", b"private comment marker", b"CASE-777"):
                assert marker not in xml
            assert not any(name.startswith("word/comments") for name in package.namelist())
            assert any(name.startswith("word/media/") for name in package.namelist())
        with pymupdf.open(stream=download(1)) as pdf:
            assert len(pdf) == 2 and all(not page.get_text() for page in pdf)
        assert "人名A" in download(4).decode("utf-8-sig")


def test_manual_masks_groups_and_resume(tmp_path):
    app = start(tmp_path, SampleOCR())
    services = app.state.services
    with TestClient(app, base_url=ORIGIN) as client:
        login(client, "check")
        path = new_work(client)
        jpg = sample_jpeg()
        assert send_files(client, path, [("photo.jpg", jpg), ("same.txt", b"sample@example.invalid")]).status_code == 303
        assert services.queue.step()
        review = path + "/review/1/1"
        assert "確認 0/2ページ済み" in client.get("/mask").text
        assert ">確認待ち</span>" in client.get("/mask").text
        edit(client, review, {"action": "manual", "method": "black", "x0": ".65", "y0": ".3", "x1": ".95", "y1": ".8"})
        assert services.queue.step()
        candidate = next(row for row in reviewed(services, path, 1, 1) if row["category"] == "メールアドレス")
        edit(client, review, {"action": "group", "target": candidate["group"], "enabled": "no", "tab": "list"})
        assert services.queue.step()
        assert "sample@example.invalid" in client.get(path + "/preview/2").text
        edit(client, review, {"action": "check", "enabled": "yes"})
        assert "確認 1/2ページ済み" in client.get("/mask").text
        assert ">確認中</span>" in client.get("/mask").text
        second = path + "/review/2/1"
        edit(client, second, {"action": "check-file", "enabled": "yes"})
        assert "確認 2/2ページ済み" in client.get("/mask").text
        assert ">確認済み</span>" in client.get("/mask").text
        edit(client, second, {"action": "check-file", "enabled": "no"})
        assert "確認 1/2ページ済み" in client.get("/mask").text
        response = client.post("/auth/logout", data={"csrf": csrf(client, review)}, follow_redirects=False)
        assert response.status_code == 303
        login(client, "demo")
        assert client.get(review + "/image").status_code == 404
        assert client.post(review, data={"csrf": csrf(client, "/mask"), "action": "check"}).status_code == 404
        login(client, "check")
        assert "前回のページから再開" in client.get(path).text
        assert "確認済みを取り消す" in client.get(review).text
        manual = next(row for row in reviewed(services, path, 1, 1) if row["category"] == "手動範囲")
        assert manual["enabled"]
        with Image.open(BytesIO(client.get(path + "/preview/1").content)) as output:
            assert max(output.getpixel((250, 80))) < 15


def test_personal_keywords_round_trip(tmp_path):
    app = start(tmp_path, SampleOCR())
    services = app.state.services
    with TestClient(app, base_url=ORIGIN) as client:
        login(client, "check")
        endpoint = "/mask/settings"
        values = [["regex", r"CASE-\d{3}"], ["literal", "見本語"]]
        response = client.post(endpoint, data={"csrf": csrf(client, endpoint), "action": "import"},
                               files={"file": ("example.json", json.dumps(values).encode())}, follow_redirects=False)
        assert response.status_code == 303
        assert client.get(endpoint + "/keywords.json").json() == values
        path = new_work(client)
        assert send_files(client, path, [("text.txt", "CASE-123と見本語".encode("utf-8"))]).status_code == 303
        assert services.queue.step()
        assert "任意キーワードAと任意キーワードB" in client.get(path + "/preview/1").text
        login(client, "demo")
        assert client.get(endpoint + "/keywords.json").json() == []


def test_tiff_frames_and_metadata():
    out = BytesIO()
    first = Image.new("RGB", (41, 28), "white")
    second = Image.new("RGB", (37, 31), "red")
    first.save(out, "TIFF", save_all=True, append_images=[second], tiffinfo={315: "private TIFF author"})
    frames = [({"text": ""}, []), ({"text": ""}, [{
        "enabled": True, "method": "black", "category": "手動範囲", "boxes": [[0, 0, .5, .5]],
    }])]
    result = make_output(out.getvalue(), "tiff", 160, frames, 2)
    with Image.open(BytesIO(result)) as clean:
        assert clean.n_frames == 2 and clean.size == (41, 28)
        assert 315 not in clean.getexif()
        clean.seek(1)
        assert clean.size == (37, 31)
        assert clean.getpixel((2, 2)) == (0, 0, 0) and clean.getpixel((35, 29)) == (255, 0, 0)


def test_local_entity_rules_and_overlapping_keyword():
    text = "株式会社架空商事の所在地\n東京都千代田区丸の内1丁目1番1号\nCASE sample@example.invalid 受付"
    matches = find_matches(text, categories=("組織名", "住所", "メールアドレス"),
                           keywords=[("literal", "CASE sample@example.invalid 受付")])
    assert [(match.category, match.original) for match in matches] == [
        ("組織名", "株式会社架空商事"),
        ("住所", "東京都千代田区丸の内1丁目1番1号"),
        ("任意キーワード", "CASE sample@example.invalid 受付"),
    ]


def test_role_names_and_keyword_spacing(tmp_path):
    text = "座長： 架空　汐音（見本大学）、例原　　栞\n受付の案内\n"
    assert {"架空汐音", "例原栞"} <= discover_names(text)
    app = start(tmp_path, SampleOCR())
    with TestClient(app, base_url=ORIGIN) as client:
        login(client, "check")
        path = new_work(client)
        assert send_files(client, path, [("program.txt", text.encode()), ("same.txt", "架空汐音".encode())]).status_code == 303
        assert app.state.services.queue.step()
        assert "人名A" in client.get(path + "/preview/2").text
        review = path + "/review/1/1"
        for phrase in ("架空汐音", "例原 栞", "該当しない語"):
            edit(client, review, {"action": "keyword", "kind": "literal", "keyword": phrase})
            assert app.state.services.queue.step()
        page = client.get(review).text
        for count in range(3):
            assert f"・{count}件一致" in page
        assert "例原" not in client.get(path + "/preview/1").text

    roster = "座長： 架空　汐音、例原　　栞"
    hits = [0]
    matches = find_matches(roster, discover_names(roster), keywords=[("literal", "架空 汐音、例原 栞")], keyword_hits=hits)
    assert hits == [1]
    assert [(item.category, item.key) for item in matches] == [("人名", "架空汐音"), ("人名", "例原栞")]
