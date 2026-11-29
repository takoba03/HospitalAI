from concurrent.futures import ThreadPoolExecutor
import csv
from dataclasses import replace
import io
import json
import re
import time
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest

from hospital_ai.app import create_app
from hospital_ai.core.audit import prune
from hospital_ai.core.config import Settings
from hospital_ai.core.filemaker import make_token, read_keys
from test_stage1 import ExampleLLM, csrf, demo_pdf
from test_stage2 import environment, file_upload


HTTPS = "https://127.0.0.1"
# 既知のバイト列を使う自動テスト用の値。設定ファイルに流用しない。
KEY = bytes(range(32))
OLD_KEY = bytes(reversed(range(32)))


def issue(uid="fm-a", depts=("D01",), role="user", **fields):
    key = fields.pop("key", KEY)
    payload = {"v": 1, "kid": "k1", "uid": uid, "name": "架空の職員 " + uid, "depts": list(depts),
               "role": role, "iat": int(time.time()), "nonce": str(uuid4()), **fields}
    return make_token(payload, key)


def signed_login(client, **claims):
    response = client.get("/auth/fm", params={"token": issue(**claims)}, follow_redirects=False)
    assert response.status_code == 303
    return response


def write(client, path, token_page, **data):
    return client.post(path, data={"csrf": csrf(client, token_page), **data}, follow_redirects=False)


def create_book(client, title, visibility="private", department=""):
    result = write(client, "/note", "/note", title=title, visibility=visibility, department=department, confirm_share="yes")
    assert result.status_code == 303
    return result.headers["location"]


@pytest.fixture
def system(tmp_path):
    settings = Settings(tmp_path, filemaker_keys={"k1": KEY.hex(), "old": OLD_KEY.hex()}, modules=("note", "sample"))
    app = create_app(settings, llm=ExampleLLM(), start_worker=False, environment=environment(settings))
    with TestClient(app, base_url=HTTPS) as client:
        yield app, client


def test_signed_sessions_direct_dest_and_rotation(system):
    app, client = system
    assert "FileMakerから起動してください" in client.get("/").text
    assert "FileMakerから起動してください" in client.get("/note").text
    assert client.get("/auth/token-test").status_code == 404
    assert client.post("/auth/development", data={"uid": "demo"}).status_code == 404

    token = issue(uid="fm-jp", name="山田 はな", depts=("D010", "D025"), dest="note", kid="old", key=OLD_KEY)
    response = client.get("/auth/fm", params={"token": token}, follow_redirects=False)
    assert response.status_code == 303 and response.headers["location"] == "/note"
    assert response.headers["referrer-policy"] == "no-referrer"
    cookie = response.headers["set-cookie"]
    assert all(item in cookie for item in ("Secure", "HttpOnly", "SameSite=lax"))
    page = client.get("/note")
    assert "山田 はな" in page.text and "D010、D025" in page.text and token not in page.text
    assert client.get("/admin").status_code == 403
    with app.state.services.db.connect() as conn:
        row = conn.execute("SELECT * FROM core_users WHERE uid='fm-jp'").fetchone()
        assert json.loads(row["depts"]) == ["D010", "D025"]
        assert len(conn.execute("SELECT id FROM core_sessions").fetchone()["id"]) == 64
    assert write(client, "/auth/logout", "/note").status_code == 303
    assert client.get("/note").status_code == 401
    assert signed_login(client, depts=()).headers["location"] == "/"
    assert "所属部署なし" in client.get("/").text


@pytest.mark.parametrize("case,reason", [
    ("tampered", "signature"), ("expired", "expired"), ("future", "future"), ("kid", "key"),
    ("dest", "dest"), ("invalid_dept", "format"), ("missing", "missing"), ("malformed", "format"),
])
def test_rejected_tokens_have_private_audit_reasons(system, case, reason):
    app, client = system
    if case == "tampered":
        token = issue()
        payload, signature = token.split(".")
        token = payload + "." + ("B" if signature[0] == "A" else "A") + signature[1:]
    else:
        token = {
            "expired": lambda: issue(iat=int(time.time()) - 65), "future": lambda: issue(iat=int(time.time()) + 35),
            "kid": lambda: issue(kid="missing-key"), "dest": lambda: issue(dest="unregistered"),
            "invalid_dept": lambda: issue(depts=("D1", 11)), "malformed": lambda: "malformed.token",
            "missing": lambda: "",
        }[case]()
    response = client.get("/auth/fm", params={"token": token})
    assert response.status_code == 401 and "FileMakerから起動してください" in response.text
    assert reason not in response.text and (not token or token not in response.text)
    with app.state.services.db.connect() as conn:
        row = conn.execute("SELECT uid,details FROM core_audit_logs WHERE action='login_failed'").fetchone()
        assert row["uid"] is None
        assert json.loads(row["details"]) == {"reason": reason, "method": "filemaker"}


def test_concurrent_token_use_and_session_limits(system):
    app, client = system
    token = issue(uid="fm-race")

    def consume(_):
        browser = TestClient(app, base_url=HTTPS)
        try:
            return browser.get("/auth/fm", params={"token": token}, follow_redirects=False).status_code
        finally:
            browser.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(consume, [1, 2])) == [303, 401]
    with app.state.services.db.connect() as conn:
        assert conn.execute("SELECT count(*) FROM core_used_nonces").fetchone()[0] == 1
        assert json.loads(conn.execute("SELECT details FROM core_audit_logs WHERE action='login_failed'").fetchone()[0])["reason"] == "used"

    signed_login(client, uid="fm-race")
    with app.state.services.db.connect() as conn:
        conn.execute("UPDATE core_sessions SET last_seen=? WHERE uid='fm-race'", (time.time() - 1801,))
    assert client.get("/note").status_code == 401
    signed_login(client, uid="fm-race")
    with app.state.services.db.connect() as conn:
        conn.execute("UPDATE core_sessions SET created=? WHERE uid='fm-race'", (time.time() - 28801,))
    assert client.get("/note").status_code == 401


def test_department_books_and_old_sessions_after_transfer(system):
    app, client = system
    signed_login(client, uid="creator", depts=("D01", "D02"))
    dept_one = create_book(client, "部署1のノート", "dept", "D01")
    dept_two = create_book(client, "部署2のノート", "dept", "D02")
    private = create_book(client, "本人専用")
    private_source = file_upload(client, private, "private.pdf", demo_pdf())
    assert app.state.services.queue.step()
    assert client.get(dept_one).status_code == client.get(dept_two).status_code == 200

    other_browser = TestClient(app, base_url=HTTPS)
    signed_login(other_browser, uid="creator", depts=("D02",))
    assert client.get(private).status_code == 401
    assert other_browser.get(dept_one).status_code == 404
    assert other_browser.get(dept_two).status_code == other_browser.get(private).status_code == 200
    assert other_browser.get(dept_one + "/settings").status_code == 404
    other_browser.close()

    signed_login(client, uid="successor", depts=("D01",))
    assert client.get(dept_one).status_code == 200
    assert client.get(dept_one + "/settings").status_code == 403
    assert client.get(private).status_code == client.get(private_source + "/original").status_code == 404
    assert client.get(private_source + "/preview/1").status_code == 404
    signed_login(client, uid="administrator", role="admin", depts=("D03",))
    assert client.get(dept_one).status_code == 404
    assert client.get(dept_one + "/settings").status_code == 200
    assert client.get(private).status_code == 404


def test_shared_chat_and_citation_history_are_per_user(system):
    app, client = system
    signed_login(client, uid="first", depts=("D01",))
    path = create_book(client, "部署で共有", "dept", "D01")
    source = file_upload(client, path, "shared.pdf", demo_pdf())
    assert app.state.services.queue.step()
    assert write(client, path + "/questions", path, question="他の人に見えない質問").status_code == 303
    assert write(client, "/auth/logout", path).status_code == 303
    assert app.state.services.queue.step()
    signed_login(client, uid="first", depts=("D01",))
    answer = client.get(path).text
    assert "他の人に見えない質問" in answer
    citation = re.search(r'href="([^"]+message=[^"]+)"', answer)[1].replace("&amp;", "&")
    signed_login(client, uid="second", depts=("D01",))
    assert "他の人に見えない質問" not in client.get(path).text
    assert client.get(citation).status_code == 404
    assert client.get(source).status_code == 200
    assert write(client, path + "/questions", path, question="別の職員の質問").status_code == 303
    assert app.state.services.queue.step()
    assert "別の職員の質問" in client.get(path).text
    signed_login(client, uid="first", depts=("D01",))
    history = client.get(path + "/settings").text
    assert "second" in history and "資料閲覧" in history and "別の職員の質問" not in history


def test_module_policy_department_csv_and_audit_export(system):
    app, client = system
    signed_login(client, uid="settings-admin", role="admin", depts=("D01",))
    dept = "/admin/departments"
    upload = {"file": ("dept.csv", "code,name,active\nD01,架空の部署,1\nD02,別の部署,1".encode("cp932")), "csrf": (None, csrf(client, dept))}
    assert client.post(dept, files=upload, follow_redirects=False).status_code == 303
    assert "架空の部署" in client.get(dept).text
    access = "/admin/access"
    assert write(client, access + "/note", access, mode="departments", department="D01").status_code == 303
    signed_login(client, uid="other", depts=("D02",), dest="note")
    assert 'href="/note"' not in client.get("/").text and client.get("/note").status_code == 403
    assert client.get("/sample").status_code == 200
    signed_login(client, uid="settings-admin", role="admin", depts=("D01",))
    assert 'href="/note"' in client.get("/").text
    assert write(client, access + "/note", access, mode="disabled").status_code == 303
    assert client.get("/note").status_code == 403 and client.get("/sample").status_code == 200
    assert write(client, access + "/note", access, mode="all").status_code == 303
    assert client.get("/note").status_code == 200
    filtered = client.get("/admin/audit.csv", params={"uid": "settings-admin", "action": "module_access_changed"})
    rows = list(csv.DictReader(io.StringIO(filtered.content.decode("utf-8-sig"))))
    assert len(rows) == 3 and all(row["対象"] == "note" for row in rows)
    assert "設定対象" not in filtered.text
    assert "機能の利用許可を変更" in client.get("/admin/audit?action=module_access_changed").text
    with app.state.services.db.connect() as conn:
        conn.execute("UPDATE core_audit_logs SET happened=? WHERE action='departments_imported'", (time.time() - 2 * 86400,))
    prune(app.state.services.db, 1)
    with app.state.services.db.connect() as conn:
        assert not conn.execute("SELECT 1 FROM core_audit_logs WHERE action='departments_imported'").fetchone()


def test_grant_expiry_revoke_and_private_handover(system):
    app, client = system
    signed_login(client, uid="owner")
    path = create_book(client, "限定ノート")
    key = path.rsplit("/", 1)[1]
    source = file_upload(client, path, "test-private-paper.pdf", demo_pdf())
    assert app.state.services.queue.step()
    assert write(client, path + "/questions", path, question="引き継ぎ対象外の質問").status_code == 303
    assert app.state.services.queue.step()
    signed_login(client, uid="recipient")
    assert client.get(source).status_code == 404
    signed_login(client, uid="operator", role="admin")
    assert "限定ノート" in client.get("/admin/note/notebooks").text
    assert client.get(path).status_code == 404
    grant = "/admin/note/grants"
    assert write(client, grant, grant, notebook=key, uid="operator", action="add").status_code == 303
    assert client.get(source).status_code == 200
    assert write(client, source + "/reread/1", source, mode="ocr").status_code == 403
    with app.state.services.db.connect() as conn:
        conn.execute("UPDATE note_grants SET expires=?", (time.time() - 1,))
    assert client.get(path).status_code == 404
    assert write(client, grant, grant, notebook=key, uid="operator", action="add").status_code == 303
    assert write(client, grant, grant, notebook=key, uid="operator", action="remove").status_code == 303
    assert client.get(path).status_code == 404
    recover = f"/admin/note/notebooks/{key}/recover"
    assert write(client, recover, "/admin/note/notebooks", owner="recipient", action="transfer", confirmed="yes").status_code == 303
    signed_login(client, uid="recipient")
    assert client.get(path).status_code == 200 and client.get(source + "/original").status_code == 200
    assert "引き継ぎ対象外の質問" not in client.get(path).text
    signed_login(client, uid="owner")
    assert client.get(path).status_code == 404


def test_dev_token_test_does_not_consume_and_questions_can_be_redacted(tmp_path):
    settings = Settings(tmp_path, development=True, filemaker_keys={"k1": KEY.hex()}, audit_questions=False)
    app = create_app(settings, llm=ExampleLLM(), start_worker=False, environment=environment(settings))
    with TestClient(app, base_url=HTTPS) as client:
        token = issue(uid="viewer")
        route = "/auth/token-test"
        response = client.post(route, headers={"Origin": HTTPS}, data={"token": token})
        assert "検証に成功しました" in response.text and token not in response.text
        assert client.get("/auth/fm", params={"token": token}, follow_redirects=False).status_code == 303
        assert "使用済み" in client.post(route, headers={"Origin": HTTPS}, data={"token": token}).text
        path = create_book(client, "監査ログ確認")
        file_upload(client, path, "do-not-log-this.pdf", demo_pdf())
        assert app.state.services.queue.step()
        assert write(client, path + "/questions", path, question="質問文は監査ログに出さない").status_code == 303
        assert app.state.services.queue.step()
        with app.state.services.db.connect() as conn:
            assert conn.execute("SELECT details FROM core_audit_logs WHERE action='question_asked'").fetchone()[0] == "{}"
        log = (tmp_path / "operations.log").read_text(encoding="utf-8")
        assert "elapsed_ms=" in log and all(part not in log for part in (token, "viewer", "do-not-log-this.pdf", "監査ログに出さない"))


def test_invalid_key_is_rejected():
    for value in ("a0", "-" * 64, "f" * 63):
        with pytest.raises(ValueError):
            read_keys({"example": value})


def test_visibility_confirmation_and_source_cleanup(system):
    app, client = system
    signed_login(client, uid="author")
    path = create_book(client, "公開範囲テスト")
    settings = path + "/settings"
    assert write(client, settings, settings, title="変更後の名前", visibility="all").status_code == 400
    assert write(client, settings, settings, title="変更後の名前", visibility="all", confirm_share="yes").status_code == 303
    source = file_upload(client, path, "removable.pdf", demo_pdf())
    assert app.state.services.queue.step()
    signed_login(client, uid="reader", depts=("D02",))
    assert client.get(path).status_code == 200 and client.get(source + "/original").status_code == 200
    assert write(client, source + "/delete", source, confirmed="yes").status_code == 403
    signed_login(client, uid="author")
    assert write(client, path + "/questions", path, question="削除対象の資料について").status_code == 303
    assert app.state.services.queue.step()
    assert write(client, source + "/delete", source, confirmed="yes").status_code == 303
    assert client.get(source).status_code == 404 and "削除対象の資料について" not in client.get(path).text
    with app.state.services.db.connect() as conn:
        for table in ("note_sources", "note_chunks", "note_fts", "note_pages", "note_messages", "core_storage_items"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    assert not list((app.state.services.settings.data_dir / "long_term").iterdir())
    assert write(client, path + "/delete", settings, confirmed="yes").status_code == 303
    assert client.get(path).status_code == 404
