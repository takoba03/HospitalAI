from ...core.modules import Module
from .routes import admin_router, router
from .service import expire, initialize, prepare_audio, summarize, transcribe_chunk


def register():
    return Module(
        key="minutes", name="音声文字起こし・議事録", icon="mic", prefix="/minutes",
        description="会議の音声をこのPC内で文字起こしし、議事録の作成や外部AI用のマスキングを行います。",
        router=router, admin_router=admin_router, storage_classes=("expiring",),
        admin_items=(("音声作業の保管状況", "works"),),
        audit_events=("minutes_created", "minutes_deleted", "minutes_prepared", "minutes_transcribed",
                      "minutes_summarized", "minutes_masked", "minutes_downloaded"),
        initialize=initialize, maintain=expire, jobs=(prepare_audio, transcribe_chunk, summarize),
    )
