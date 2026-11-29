from ...core.modules import Module
from .admin import router as admin_router
from .routes import router
from .service import answer_handler, ingest_handler, initialize


def register():
    return Module(key="note", name="院内資料AIノート", icon="book", prefix="/note",
                  description="登録した院内資料に質問し、回答の根拠を確認できます。",
                  router=router, storage_classes=("long_term", "temporary"),
                  admin_items=(("ノートブック一覧", "notebooks"), ("個別閲覧許可", "grants")),
                  audit_events=("notebook_created", "notebook_changed", "notebook_viewed", "notebook_deleted", "notebook_transferred",
                                "source_added", "source_viewed", "source_downloaded", "source_reread", "source_deleted",
                                "question_asked", "grant_added", "grant_removed"),
                  initialize=initialize, jobs=(ingest_handler, answer_handler), admin_router=admin_router)
