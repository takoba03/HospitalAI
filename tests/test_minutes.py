import csv
from pathlib import Path
from io import StringIO
import re

from fastapi.testclient import TestClient
import pytest

from hospital_ai.app import create_app
from hospital_ai.core.config import Settings
from hospital_ai.modules.minutes.audio import Chunk, clean_segments, parse_silences, parse_whisper, plan_chunks
from hospital_ai.modules.minutes.masking import mask_text, restore_text
from hospital_ai.modules.minutes.service import expire, pieces
from test_stage1 import ORIGIN, ExampleLLM, csrf, login
from test_stage2 import environment


SPEECH = [
    "本日は医療安全管理委員会を開催します。",
    "山田太郎さんからインシデントの報告があります。",
    "山田さん、ありがとうございます。佐藤先生はいかがですか。",
    "ご視聴ありがとうございました",
    "次回までに手順書を改訂します。",
]


class FakeTools:
    """FFmpeg・whisper.cpp の代わり。渡された平文ファイルの存在も確かめる。"""

    def __init__(self, duration=4000.0):
        self.length = duration
        self.encoded, self.transcribed, self.hints = [], [], []

    def status(self):
        return {"ffmpeg": True, "ffprobe": True, "whisper": True, "model": True, "japanese_hint": True}

    def duration(self, source):
        assert source.read_bytes() == b"RIFF sample audio"
        return self.length

    def silences(self, source, duration):
        return [(1795.0, 1797.0), (3610.0, 3612.0), (1500.0, 1501.0)]

    def encode(self, source, chunk, target):
        self.encoded.append(chunk)
        target.write_bytes(f"MP3 {chunk.start}-{chunk.end}".encode())

    def transcribe(self, source, workdir, duration, hint=""):
        assert source.read_bytes().startswith(b"MP3 ")
        self.hints.append(hint)
        number = len(self.transcribed)
        self.transcribed.append(source.read_bytes())
        lines = SPEECH if number == 0 else [f"区間{number + 1}の発言です。"]
        return clean_segments([{"start": index * 5.0, "end": index * 5.0 + 4, "text": text}
                               for index, text in enumerate(lines)])


class MinutesLLM(ExampleLLM):
    def __init__(self):
        super().__init__()
        self.calls = []

    def write(self, instructions, material, *, max_tokens=1536):
        self.calls.append((instructions, material))
        if "audio-transcription" in instructions:
            return "## 報告\n" + material["文字起こし"].replace("さんが", "氏が")
        if "action-item-extraction" in instructions:
            if "区間" in material:
                return "手順書を改訂する｜記載なし"
            return "# アクションアイテム一覧\n| A-01 | 手順書を改訂する | 記載なし | 次回会議まで |"
        if "区間" in material:
            return "【決定事項】手順書を改訂する"
        return "# 委員会議事録\n## 4. 決定事項\n手順書を改訂する"


@pytest.fixture
def minutes_app(tmp_path):
    settings = Settings(tmp_path, modules=("minutes",), development=True)
    llm = MinutesLLM()
    app = create_app(settings, llm=llm, start_worker=False, environment=environment(settings))
    with TestClient(app, base_url=ORIGIN) as client:
        services = app.state.services
        services.minutes_tools = FakeTools()
        yield services, client, llm


def run_jobs(services):
    count = 0
    while services.queue.step():
        count += 1
    return count


def new_work(client, name="架空の委員会"):
    reply = client.post("/minutes", data={"name": name, "csrf": csrf(client, "/minutes")}, follow_redirects=False)
    assert reply.status_code == 303
    return reply.headers["location"]


def upload(client, path, transcribe=True, name="meeting.wav", hint="インシデント"):
    data = {"csrf": csrf(client, path), "hint": hint}
    if transcribe:
        data["transcribe"] = "yes"
    return client.post(path + "/audio", data=data, files={"file": (name, b"RIFF sample audio")}, follow_redirects=False)


def test_plan_chunks_cuts_at_nearest_silence():
    chunks = plan_chunks(4000, 1800, [(1795, 1797), (3610, 3612), (1500, 1501)])
    assert chunks == [Chunk(0.0, 1796.0), Chunk(1796.0, 3611.0), Chunk(3611.0, 4000.0)]
    assert plan_chunks(1900, 1800) == [Chunk(0.0, 1900.0)]
    # 無音がなければ目安どおりに区切る。
    assert [chunk.end for chunk in plan_chunks(5400, 1800)] == [1800.0, 3600.0, 5400.0]


def test_parse_ffmpeg_and_whisper_output():
    log = "[silencedetect @ 0x1] silence_start: 12.5\n[silencedetect @ 0x1] silence_end: 14.25 | silence_duration: 1.75\n"
    assert parse_silences(log) == [(12.5, 14.25)]
    data = {"transcription": [
        {"offsets": {"from": 0, "to": 2000}, "text": " おはようございます。"},
        {"offsets": {"from": 2000, "to": 4000}, "text": " おはようございます。"},
        {"offsets": {"from": 4000, "to": 6000}, "text": "ご視聴ありがとうございました"},
        {"offsets": {"from": 6000, "to": 8000}, "text": "（拍手）"},
    ]}
    assert parse_whisper(data) == [{"start": 0.0, "end": 4.0, "text": "おはようございます。"}]


def test_pieces_keep_lines_within_limit():
    text = "\n".join(f"発言{number:03d}" + "あ" * 40 for number in range(100))
    parts = pieces(text, 500)
    assert all(len(part) <= 500 for part in parts)
    assert "\n".join(parts) == text


def test_surname_choice_and_restore():
    text = "山田太郎さんから報告です。山田さん、ありがとうございます。佐藤先生はいかがですか。電話は03-1234-5678です。"
    kept, replacements, count = mask_text(text, surnames="keep")
    assert "山田太郎" not in kept and "山田さん" in kept and "佐藤先生" in kept and "03-1234-5678" not in kept
    masked, replacements, count = mask_text(text, surnames="mask")
    assert "山田" not in masked and "佐藤" not in masked
    # 同じ苗字が1人だけなら、フルネームと同じ代替テキストにそろえる。
    assert masked.startswith("人名Aさんから報告です。人名Aさん、")
    restored, number = restore_text("人名Aが説明し、人名Bが了承した。電話番号Aに連絡する。", replacements)
    assert restored == "山田太郎が説明し、佐藤が了承した。03-1234-5678に連絡する。" and number == 3
    extra, _, _ = mask_text("やまださんが説明した。院長が承認した。", surnames="keep", extra=["やまだ"], exclude=["院長"])
    assert "やまだ" not in extra and "院長" in extra


def test_upload_convert_transcribe_minutes_and_mask(minutes_app):
    services, client, llm = minutes_app
    login(client)
    path = new_work(client)
    reply = upload(client, path)
    assert reply.status_code == 303
    assert run_jobs(services) == 4  # 変換・分割1件と、3区間の文字起こし
    tools = services.minutes_tools
    assert [chunk.end for chunk in tools.encoded] == [1796.0, 3611.0, 4000.0]
    assert tools.hints == ["インシデント"] * 3
    item = services.storage.expiring(path.rsplit("/", 1)[1])
    assert item.read("input") == b""  # 変換後は元の音声を残さない
    assert not list(item.directory.glob("work-*"))  # 平文の作業ファイルを残さない

    page = client.get(path).text
    assert "区間3：01:00:11〜01:06:40" in page
    assert "[00:00:05] 山田太郎さんからインシデントの報告があります。" in page
    assert "ご視聴ありがとうございました" not in page
    assert "[01:00:11] 区間3の発言です。" in page

    token = csrf(client, path)
    audio = client.post(path + "/download/chunk-2", data={"csrf": token})
    assert audio.status_code == 200 and audio.content == b"MP3 1796.0-3611.0"

    reply = client.post(path + "/transcript", data={"csrf": token, "text": "[00:00:00] 山田太郎さんが報告した。\n[00:00:05] 佐藤先生が了承した。"},
                        follow_redirects=False)
    assert reply.status_code == 303
    assert client.post(path + "/minutes", data={"csrf": token}, follow_redirects=False).status_code == 400
    reply = client.post(path + "/minutes", data={"csrf": token, "guidance": "短く", "outputs": ["minutes"]},
                        follow_redirects=False)
    assert reply.status_code == 303
    assert run_jobs(services) == 1
    instructions, material = llm.calls[-1]
    assert "meeting-minutes" in instructions and "短く" in instructions
    assert material == {"文字起こし": "山田太郎さんが報告した。\n佐藤先生が了承した。"}
    page = client.get(path).text
    assert "# 委員会議事録" in page and "アクションアイテム一覧" not in page

    # 整文を選ぶと、議事録・アクションアイテムは整文した本文から作る。
    llm.calls.clear()
    reply = client.post(path + "/minutes", data={"csrf": token, "outputs": ["cleaned", "actions"]}, follow_redirects=False)
    assert reply.status_code == 303 and run_jobs(services) == 1
    assert ["audio-transcription" in call[0] for call in llm.calls] == [True, False]
    assert llm.calls[1][1] == {"文字起こし": "## 報告\n山田太郎氏が報告した。\n佐藤先生が了承した。"}
    page = client.get(path).text
    assert "山田太郎氏が報告した。" in page and "| A-01 | 手順書を改訂する |" in page and "# 委員会議事録" in page
    actions = client.post(path + "/download/actions", data={"csrf": token})
    assert actions.headers["content-disposition"] == 'attachment; filename="actions.md"'
    reply = client.post(path + "/output/cleaned/edit", data={"csrf": token, "text": "## 報告\n山田太郎氏が報告した。"},
                        follow_redirects=False)
    assert reply.status_code == 303

    reply = client.post(path + "/mask", data={"csrf": token, "source": "transcript", "surnames": "keep",
                                              "categories": ["人名", "電話番号"]}, follow_redirects=False)
    assert reply.status_code == 303
    page = client.get(path).text
    assert "人名Aさんが報告した。" in page and "佐藤先生が了承した。" in page
    refused = client.post(path + "/download/masked", data={"csrf": token, "prompt": "yes"})
    assert refused.status_code == 400
    masked = client.post(path + "/download/masked", data={"csrf": token, "prompt": "yes", "confirmed": "yes"})
    body = masked.content.decode("utf-8-sig")
    assert body.startswith("以下は院内の会議の文字起こしです。") and "山田" not in body and "人名Aさんが報告した。" in body
    listing = client.post(path + "/download/replacements", data={"csrf": token, "confirmed": "yes"})
    rows = list(csv.reader(StringIO(listing.content.decode("utf-8-sig"))))
    assert rows == [["代替テキスト", "元の語", "種類", "件数"], ["人名A", "山田太郎", "人名", "1"]]
    restored = client.post(path + "/restore", data={"csrf": token, "text": "■決定事項\n人名Aが報告した。"})
    assert "山田太郎が報告した。" in restored.text

    reply = client.post(path + "/mask", data={"csrf": token, "source": "cleaned", "surnames": "mask",
                                              "categories": ["人名"]}, follow_redirects=False)
    assert reply.status_code == 303
    assert "人名A氏が報告した。" in client.get(path).text

    with services.db.connect() as conn:
        actions = [row["action"] for row in conn.execute("SELECT action FROM core_audit_logs WHERE module='minutes' ORDER BY id")]
    assert actions[:4] == ["minutes_created", "minutes_prepared", "minutes_transcribed", "minutes_downloaded"]
    assert "minutes_summarized" in actions and actions.count("minutes_masked") == 2


def test_convert_only_then_transcribe_later_and_isolation(minutes_app):
    services, client, _ = minutes_app
    services.minutes_tools.length = 600.0
    login(client)
    path = new_work(client)
    assert upload(client, path, transcribe=False, name="voice.m4a").status_code == 303
    assert run_jobs(services) == 1
    page = client.get(path).text
    assert "1区間" in page and "このサーバーで文字起こしを開始する" in page

    login(client, "check")
    assert client.get(path).status_code == 404

    login(client)
    reply = client.post(path + "/transcribe", data={"csrf": csrf(client, path)}, follow_redirects=False)
    assert reply.status_code == 303
    assert run_jobs(services) == 1
    assert "3. 文字起こし" in client.get(path).text


def test_rejects_wrong_files_and_expires(minutes_app):
    services, client, _ = minutes_app
    login(client)
    path = new_work(client)
    reply = upload(client, path, name="notes.pdf")
    assert reply.status_code == 400
    assert upload(client, path).status_code == 303
    assert upload(client, path).status_code == 409
    with services.db.connect() as conn:
        conn.execute("UPDATE minutes_works SET expires=0")
    assert expire(services) == 1
    services.storage.cleanup(services.db)
    assert client.get(path).status_code == 404
    assert not any((services.settings.data_dir / "expiring").iterdir())


def test_failed_transcription_can_resume(minutes_app):
    services, client, _ = minutes_app
    tools = services.minutes_tools
    original = tools.transcribe
    calls = []

    def flaky(source, workdir, duration, hint=""):
        calls.append(1)
        if len(calls) == 2:
            from hospital_ai.core.jobs import JobError
            raise JobError("文字起こしができませんでした。モデルと空きメモリを確認してください。")
        return original(source, workdir, duration, hint)

    tools.transcribe = flaky
    login(client)
    path = new_work(client)
    upload(client, path)
    run_jobs(services)
    page = client.get(path).text
    assert "文字起こしができませんでした" in page and "（文字起こし済み）" in page
    reply = client.post(path + "/retry", data={"csrf": csrf(client, path)}, follow_redirects=False)
    assert reply.status_code == 303
    assert run_jobs(services) == 2
    assert re.search(r"3\. 文字起こし", client.get(path).text)


def test_pause_after_current_section_and_resume(minutes_app):
    services, client, _ = minutes_app
    tools = services.minutes_tools
    original = tools.transcribe
    login(client)
    path = new_work(client)
    upload(client, path)
    assert services.queue.step()  # 変換・分割。文字起こしは処理待ちに入る。
    assert "この区間で中断する" in client.get(path + "/status").text
    # 始まる前の区間は、処理待ちから外してすぐに止める。
    reply = client.post(path + "/pause", data={"csrf": csrf(client, path)}, follow_redirects=False)
    assert reply.status_code == 303
    assert run_jobs(services) == 0 and "文字起こしを開始する" in client.get(path).text

    def pause_during(source, workdir, duration, hint=""):
        # 処理中の区間は最後まで文字起こししてから止める。
        reply = client.post(path + "/pause", data={"csrf": csrf(client, path)}, follow_redirects=False)
        assert reply.status_code == 303
        assert "区間が終わったら中断します" in client.get(path + "/status").text
        return original(source, workdir, duration, hint)

    tools.transcribe = pause_during
    client.post(path + "/transcribe", data={"csrf": csrf(client, path)})
    assert run_jobs(services) == 1
    page = client.get(path).text
    assert "途中までの文字起こし（1 / 3 区間）" in page and "文字起こしを再開する" in page
    assert "[00:00:00]" in page and "3. 文字起こし" not in page
    tools.transcribe = original
    client.post(path + "/transcribe", data={"csrf": csrf(client, path)})
    assert run_jobs(services) == 2
    page = client.get(path).text
    assert "3. 文字起こし" in page and "途中までの文字起こし" not in page
    assert client.post(path + "/pause", data={"csrf": csrf(client, path)}).status_code == 409


def test_finalize_partial_transcript_and_make_minutes(minutes_app):
    services, client, llm = minutes_app
    tools = services.minutes_tools
    original = tools.transcribe
    login(client)
    path = new_work(client)
    upload(client, path)
    # 全区間が終わる前、処理中には確定できない。
    assert client.post(path + "/finalize", data={"csrf": csrf(client, path)}).status_code == 409
    assert services.queue.step()

    def pause_during(source, workdir, duration, hint=""):
        client.post(path + "/pause", data={"csrf": csrf(client, path)})
        return original(source, workdir, duration, hint)

    tools.transcribe = pause_during
    assert run_jobs(services) == 1
    page = client.get(path).text
    assert "ここまでで確定して次へ進む" in page and "4-A." not in page
    reply = client.post(path + "/finalize", data={"csrf": csrf(client, path)}, follow_redirects=False)
    assert reply.status_code == 303
    page = client.get(path).text
    assert "途中で確定した文字起こしです。3区間のうち区間1〜1（00:29:56 まで）" in page
    assert "4-A." in page and "途中までの文字起こし" not in page and "文字起こしを再開する" not in page
    assert client.post(path + "/finalize", data={"csrf": csrf(client, path)}).status_code == 409
    assert client.post(path + "/transcribe", data={"csrf": csrf(client, path)}).status_code == 409
    # 修正しても途中分であることは残る。
    client.post(path + "/transcript", data={"csrf": csrf(client, path), "text": "[00:00:00] 修正した発言"})
    assert "途中で確定した文字起こしです" in client.get(path).text
    client.post(path + "/minutes", data={"csrf": csrf(client, path), "outputs": ["minutes"]})
    run_jobs(services)
    assert "00:29:56 までの途中分" in llm.calls[-1][0]
    assert "&gt; 注：録音の 00:29:56 までの文字起こし（3区間のうち1区間）" in client.get(path).text
    with services.db.connect() as conn:
        details = conn.execute("SELECT details FROM core_audit_logs WHERE action='minutes_transcribed'").fetchone()[0]
    assert '"partial": 1' in details or '"partial":1' in details


def test_long_transcript_is_processed_in_sections(tmp_path):
    settings = Settings(tmp_path, modules=("minutes",), development=True, context_length=2048)
    llm = MinutesLLM()
    app = create_app(settings, llm=llm, start_worker=False, environment=environment(settings))
    with TestClient(app, base_url=ORIGIN) as client:
        services = app.state.services
        services.minutes_tools = FakeTools(duration=600.0)
        login(client)
        path = new_work(client)
        upload(client, path)
        run_jobs(services)
        lines = [f"[00:{number // 60:02d}:{number % 60:02d}] 発言{number:03d}" + "あ" * 60 for number in range(50)]
        token = csrf(client, path)
        client.post(path + "/transcript", data={"csrf": token, "text": "\n".join(lines)})
        client.post(path + "/minutes", data={"csrf": token, "outputs": ["cleaned", "minutes", "actions"]})
        run_jobs(services)
        cleaned = [call for call in llm.calls if "audio-transcription" in call[0]]
        assert len(cleaned) == 3 and all(len(call[1]["文字起こし"]) <= 1200 for call in cleaned)
        assert "[00:" not in cleaned[0][1]["文字起こし"]
        # 議事録とアクションアイテムは、区間ごとのメモを作ってから1回ずつまとめる。
        for skill in ("meeting-minutes", "action-item-extraction"):
            calls = [call for call in llm.calls if skill in call[0]]
            sections = [call for call in calls if "区間" in call[1]]
            assert len(sections) >= 3 and len(calls) - len(sections) == 1
            assert "区間ごとのメモ" in calls[-1][1]


def test_summarize_shows_progress_and_cleaned_draft(tmp_path):
    settings = Settings(tmp_path, modules=("minutes",), development=True, context_length=2048)
    llm = MinutesLLM()
    app = create_app(settings, llm=llm, start_worker=False, environment=environment(settings))
    with TestClient(app, base_url=ORIGIN) as client:
        services = app.state.services
        services.minutes_tools = FakeTools(duration=600.0)
        login(client)
        path = new_work(client)
        upload(client, path)
        run_jobs(services)
        lines = [f"[00:{number // 60:02d}:{number % 60:02d}] 発言{number:03d}" + "あ" * 60 for number in range(50)]
        token = csrf(client, path)
        client.post(path + "/transcript", data={"csrf": token, "text": "\n".join(lines)})
        reply =client.post(path + "/minutes", data={"csrf": token, "outputs": ["cleaned", "minutes"]},
                            follow_redirects=False)
        assert reply.headers["location"].endswith("#organize")
        seen = []
        original = llm.write

        def watch(instructions, material, *, max_tokens=1536):
            if len(llm.calls) == 1:
                # 2回目の呼び出し中：1区間目の整文が読め、残り時間の見積もりが出ている。
                seen.append(client.get(path).text)
                seen.append(client.get(path + "/status").text)
            return original(instructions, material, max_tokens=max_tokens)

        llm.write = watch
        run_jobs(services)
        page, status = seen
        assert "作成途中：1 / 3 区間" in page and "発言000" in page
        assert "進み具合は" in page and page.count('id="minutes-status"') == 1
        assert "残り約" in status and "全体 1 / " in status
        page = client.get(path).text
        assert "作成途中" not in page and "整文した文字起こしをダウンロード" in page


def test_whisper_runs_in_model_folder_and_skips_japanese_hint_on_windows(tmp_path, monkeypatch):
    from hospital_ai.modules.minutes import audio
    model = tmp_path / "モデル" / "ggml-test.bin"
    model.parent.mkdir()
    model.write_bytes(b"model")
    settings = Settings(tmp_path, modules=("minutes",), whisper_model=str(model))
    calls = []

    def fake_run(self, args, *, timeout, message, cwd=None):
        calls.append((args, cwd))
        if args[0] == settings.whisper_cli:
            (Path(args[args.index("-of") + 1]).with_suffix(".json")).write_text(
                '{"transcription": [{"offsets": {"from": 0, "to": 1000}, "text": "了解です"}]}', "utf-8")

    monkeypatch.setattr(audio.Tools, "_run", fake_run)
    for system, expected in (("Windows", False), ("Darwin", True)):
        monkeypatch.setattr(audio.platform, "system", lambda: system)
        calls.clear()
        source = tmp_path / "chunk.mp3"
        source.write_bytes(b"MP3")
        segments = audio.Tools(settings).transcribe(source, tmp_path, 1.0, "医療安全")
        args, cwd = calls[-1]
        assert segments == [{"start": 0.0, "end": 1.0, "text": "了解です"}]
        assert args[args.index("-m") + 1] == "ggml-test.bin" and cwd == model.parent
        assert ("--prompt" in args) is expected
