from datetime import datetime, timedelta, timezone
import json
import time


JST = timezone(timedelta(hours=9))
AUTH_REASONS = {
    "missing": "トークンなし", "format": "形式不正", "key": "鍵不明", "signature": "署名不一致",
    "expired": "期限切れ", "future": "未来の発行時刻", "used": "使用済み", "dest": "機能名不正",
    "https": "HTTPSが必要",
}
ACTION_NAMES = {
    "login_success": "ログイン成功", "login_failed": "ログイン失敗", "logout": "ログアウト",
    "module_access_changed": "機能の利用許可を変更", "departments_imported": "部署マスタを登録・更新",
    "answer_model_changed": "回答用モデルを変更",
    "notice_created": "お知らせ登録", "notice_closed": "お知らせ終了",
    "notebook_created": "ノートブック作成", "notebook_changed": "ノートブック設定変更",
    "notebook_viewed": "ノートブック閲覧", "notebook_deleted": "ノートブック削除",
    "notebook_transferred": "ノートブック引き継ぎ", "source_added": "資料登録", "source_deleted": "資料削除",
    "source_viewed": "資料閲覧", "source_downloaded": "原本ダウンロード", "source_reread": "資料の読み直し",
    "question_asked": "質問", "grant_added": "個別閲覧許可の付与", "grant_removed": "個別閲覧許可の取消",
    "mask_created": "マスキング作業の作成", "mask_deleted": "マスキング作業の削除",
    "mask_exported": "マスキング出力の作成", "mask_downloaded": "マスキング出力のダウンロード",
    "minutes_created": "音声作業の作成", "minutes_deleted": "音声作業の削除",
    "minutes_prepared": "音声の変換・分割", "minutes_transcribed": "文字起こし",
    "minutes_summarized": "議事録の作成（ローカルAI）", "minutes_masked": "外部AI用のマスキング",
    "minutes_downloaded": "音声作業のダウンロード",
}


def record(conn, module, action, *, request=None, uid=None, target=None, details=None, notebook=None):
    ip = request.client.host if request is not None and request.client else None
    conn.execute("""
        INSERT INTO core_audit_logs(happened,uid,module,action,target,details,ip,notebook) VALUES(?,?,?,?,?,?,?,?)
    """, (time.time(), uid, module, action, target, json.dumps(details or {}, ensure_ascii=False), ip, notebook))


def prune(db, days):
    with db.connect() as conn:
        now = time.time()
        conn.execute("DELETE FROM core_audit_logs WHERE happened<?", (now - days * 86400,))
        conn.execute("DELETE FROM core_used_nonces WHERE expires<?", (int(now),))


def timestamp(value):
    return datetime.fromtimestamp(value, JST).strftime("%Y-%m-%d %H:%M:%S") if value is not None else ""


def local_datetime(value):
    result = datetime.fromisoformat(value)
    if result.tzinfo is not None:
        raise ValueError("時刻は日本標準時で指定してください。")
    return result.replace(tzinfo=JST).timestamp()
