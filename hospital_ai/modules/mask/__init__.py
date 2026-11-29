from ...core.modules import Module
from .routes import admin_router, router
from .service import expire, initialize, process_files


def register():
    return Module(
        key="mask", name="情報マスキング", icon="mask", prefix="/mask",
        description="資料から個人情報の候補を見つけ、代替テキストに置き換えます。",
        router=router, admin_router=admin_router, storage_classes=("expiring",),
        admin_items=(("マスキングの保管状況", "works"),),
        audit_events=("mask_created", "mask_deleted", "mask_exported", "mask_downloaded"),
        initialize=initialize, maintain=expire, jobs=(process_files,),
    )
