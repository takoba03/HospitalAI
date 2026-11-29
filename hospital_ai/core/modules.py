from dataclasses import dataclass
from importlib import import_module
import re
from typing import Callable

from fastapi import APIRouter


@dataclass(frozen=True)
class Module:
    key: str
    name: str
    icon: str
    prefix: str
    description: str
    router: APIRouter
    storage_classes: tuple[str, ...] = ()
    admin_items: tuple[tuple[str, str], ...] = ()
    audit_events: tuple[str, ...] = ()
    initialize: Callable | None = None
    jobs: tuple = ()


def discover(keys):
    modules = {}
    for key in keys:
        if not re.fullmatch(r"[a-z][a-z0-9_]*", key) or key in modules:
            raise ValueError("設定の機能名が不正か、重複しています。")
        module = import_module(f"hospital_ai.modules.{key}").register()
        if module.key != key or module.prefix != f"/{key}" or key in {"auth", "jobs", "static", "admin"}:
            raise ValueError("機能の登録名または URL を確認してください。")
        modules[key] = module
    return modules


def allowed(settings, user, key):
    policy = (settings.module_access or {}).get(key, {})
    mode = policy.get("mode", "all")
    return mode == "all" or (mode == "departments" and bool(set(user.depts) & set(policy.get("departments", []))))
