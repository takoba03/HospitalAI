from fastapi import APIRouter, Request

from ...core.modules import Module
from ...core.web import render


def register():
    router = APIRouter()

    @router.get("")
    def home(request: Request):
        return render(request, "sample.html")

    return Module(key="sample", name="登録確認用の機能", icon="puzzle", prefix="/sample",
                  description="設定から機能を追加できることを確認します。", router=router)
