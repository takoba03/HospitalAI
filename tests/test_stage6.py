from contextlib import closing
from dataclasses import replace
from io import BytesIO
import sqlite3

from fastapi.testclient import TestClient
from PIL import Image
from pypdf import PdfReader
import pymupdf
import pytest

from hospital_ai.app import create_app
from hospital_ai.core.config import Settings
from hospital_ai.core.web import ROOT
from hospital_ai.modules.mask.detect import find_matches, normalized
from hospital_ai.modules.mask.service import expire
from test_stage1 import ORIGIN, ExampleLLM, csrf, login
from test_stage2 import environment


def new_work(client, name="架空の作業"):
    reply = client.post("/mask", data={"name": name, "csrf": csrf(client, "/mask")}, follow_redirects=False)
    assert reply.status_code == 303
    return reply.headers["location"]


def send_files(client, path, files):
    return client.post(path + "/files", data={"csrf": csrf(client, path)},
                       files=[("files", file) for file in files], follow_redirects=False)


def example_pdf():
    with pymupdf.open() as doc:
        page = doc.new_page(width=400, height=180)
        page.insert_text((40, 50), "Contact: sample@example.invalid", fontsize=15)
        page.add_text_annot((40, 75), "private marker")
        doc.embfile_add("private.txt", b"private marker")
        doc.set_metadata({"author": "private marker"})
        return doc.tobytes()


@pytest.fixture
def application(tmp_path):
    settings = Settings(tmp_path, modules=("mask",), development=True)
    app = create_app(settings, llm=ExampleLLM(), start_worker=False, environment=environment(settings))
    with TestClient(app, base_url=ORIGIN) as client:
        yield app.state.services, client


def test_mask_process_owner_download_and_delete(application):
    services, client = application
    login(client, "check")
    assert "情報マスキング" in client.get("/").text
    path = new_work(client, "private work name")
    raw = example_pdf()
    files = [("original-name.pdf", raw), ("original-name.txt", "氏名：架空 太郎\n連絡先 sample@example.invalid".encode()),
             ("same.csv", "名前,備考\n架空太郎,見本".encode())]
    assert send_files(client, path, files).status_code == 303
    assert "処理待ち" in client.get(path + "/status").text
    login(client, "demo")
    assert client.get(path).status_code == 404
    assert client.get(path + "/status").status_code == 404
    assert client.get(path + "/preview/1").status_code == 404
    assert client.post(path + "/retry", data={"csrf": csrf(client, "/mask")}).status_code == 404
    assert client.post(path + "/download/1", data={"csrf": csrf(client, "/mask"), "confirmed": "yes"}).status_code == 404
    management = client.get("/admin/mask/works")
    assert management.status_code == 200 and "保管中 1件" in management.text
    assert "private work name" not in management.text
    assert services.queue.step()
    login(client, "check")
    assert "出力の確認" in client.get(path).text
    assert "人名A" in client.get(path + "/preview/3").text
    assert client.get(path + "/preview/1").headers["content-type"] == "image/png"

    work_id = path.rsplit("/", 1)[-1]
    item = services.storage.expiring(work_id)
    ciphertext = (item.directory / "input-0").read_bytes()
    assert b"%PDF" not in ciphertext and ciphertext != raw and item.read("input-0") == raw
    with closing(sqlite3.connect(item.key_db)) as conn:
        assert len(conn.execute("SELECT key FROM item_key").fetchone()[0]) == 32
    token = csrf(client, path)
    assert client.post(path + "/download/1", data={"csrf": token}).status_code == 403
    output = client.post(path + "/download/1", data={"csrf": token, "confirmed": "yes"})
    assert output.status_code == 200 and "document-01_masked.pdf" in output.headers["content-disposition"]
    assert b"sample@example.invalid" not in output.content and b"private marker" not in output.content
    with pymupdf.open(stream=output.content) as pdf:
        assert pdf[0].get_text().strip() == ""
        assert not pdf.metadata["author"] and not pdf.embfile_count()
        assert not list(pdf[0].annots())
        assert len(pdf[0].get_images()) == 1
        pix = pdf[0].get_pixmap()
        assert len(Image.frombytes("RGB", (pix.width, pix.height), pix.samples).getcolors(10000)) > 2
    independent = PdfReader(BytesIO(output.content))
    assert independent.pages[0].extract_text().strip() == "" and not independent.attachments
    lookup = client.post(path + "/download/replacements", data={"csrf": token, "confirmed": "yes"})
    assert {row["代替テキスト"] for row in lookup.json()} == {"人名A", "メールアドレスA"}
    assert client.post(path + "/delete", data={"csrf": token, "reason": "complete"}, follow_redirects=False).status_code == 303
    assert not item.directory.exists()
    with services.db.connect() as conn:
        for table, key in (("mask_works", "id"), ("core_jobs", "target"), ("core_storage_items", "id")):
            assert not conn.execute(f"SELECT 1 FROM {table} WHERE {key}=?", (work_id,)).fetchone()
        audit = " ".join(row["details"] for row in conn.execute("SELECT details FROM core_audit_logs WHERE module='mask'"))
    assert all(value not in audit for value in ("private work name", "original-name", "sample@example.invalid"))


def test_mask_expires_and_rejects_invalid_files(application):
    services, client = application
    login(client)
    path = new_work(client)
    assert send_files(client, path, [("image.jpg", b"invalid")]).status_code == 400
    assert send_files(client, path, [("image.pdf", b"not a pdf")]).status_code == 303
    assert services.queue.step()
    assert "PDFのファイル形式を確認" in client.get(path).text
    key = path.rsplit("/", 1)[-1]
    with services.db.connect() as conn:
        conn.execute("UPDATE mask_works SET expires=0 WHERE id=?", (key,))
    assert client.get(path).status_code == 404
    expire(services)
    services.storage.cleanup(services.db)
    assert not services.storage.expiring(key).directory.exists()
    with services.db.connect() as conn:
        assert not conn.execute("SELECT 1 FROM mask_works WHERE id=?", (key,)).fetchone()
        assert conn.execute("SELECT details FROM core_audit_logs WHERE action='mask_deleted'").fetchone()


def test_mask_download_requires_secondary_inspection_outside_development(application):
    services, client = application
    login(client)
    path = new_work(client)
    assert send_files(client, path, [("sample.txt", b"sample@example.invalid")]).status_code == 303
    assert services.queue.step()
    with services.db.connect() as conn:
        conn.execute("UPDATE core_sessions SET method='filemaker'")
    services.settings = replace(services.settings, development=False)
    assert "メールアドレスA" in client.get(path + "/preview/1").text
    token = csrf(client, path)
    for part in ("1", "replacements"):
        assert client.post(path + "/download/" + part, data={"csrf": token, "confirmed": "yes"}).status_code == 403
    assert client.post(path + "/delete", data={"csrf": token}, follow_redirects=False).status_code == 303
    assert not services.storage.expiring(path.rsplit("/", 1)[-1]).directory.exists()


def test_mask_rules_check_digit_and_unicode():
    text = "メール：ｓａｍｐｌｅ＠ｅｘａｍｐｌｅ．ｉｎｖａｌｉｄ\n電話：０３−００００−００００\nカード 4111 1111 1111 1111\n番号 4111 1111 1111 1112"
    assert [match.category for match in find_matches(text)] == ["メールアドレス", "電話番号", "カード番号"]


def test_mask_finds_unlabelled_names_in_pdf_and_can_reprocess(application):
    services, client = application
    login(client)
    path = new_work(client)
    with pymupdf.open() as doc:
        page = doc.new_page(width=420, height=150)
        page.insert_font(fontname="jp", fontfile=str(ROOT / "assets/fonts/NotoSansCJKjp-Regular.otf"))
        page.insert_text((30, 60), "山田 太郎", fontname="jp", fontsize=16)
        page.insert_text((30, 100), "佐藤 花子", fontname="jp", fontsize=16)
        pdf = doc.tobytes()
    files = [("names.pdf", pdf), ("table.txt", "山田太郎\n受付の案内".encode())]
    assert send_files(client, path, files).status_code == 303
    assert services.queue.step()
    token = csrf(client, path)
    assert client.post(path + "/retry", data={"csrf": token}, follow_redirects=False).status_code == 303
    assert client.get(path + "/preview/1").status_code == 404
    assert client.post(path + "/retry", data={"csrf": token}).status_code == 409
    assert services.queue.step()
    entries = client.post(path + "/download/replacements", data={"csrf": token, "confirmed": "yes"}).json()
    assert {(normalized(entry["元の語"]), entry["代替テキスト"]) for entry in entries} == {
        ("山田 太郎", "人名A"), ("山田太郎", "人名A"), ("佐藤 花子", "人名B"),
    }
    assert "人名A" in client.get(path + "/preview/2").text
