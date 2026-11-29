from fastapi import HTTPException

from ...core.web import current_user
from .service import can_view


def open_notebook(conn, request, key):
    row = conn.execute("SELECT * FROM note_notebooks WHERE id=?", (key.hex,)).fetchone()
    if not can_view(current_user(request), row):
        raise HTTPException(404, "ノートブックが見つかりません。一覧から開き直してください。")
    return row
