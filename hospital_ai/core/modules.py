from dataclasses import dataclass
from importlib import import_module
import json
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
    admin_router: APIRouter | None = None
    maintain: Callable | None = None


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


def policy_for(conn, settings, key):
    row = conn.execute("SELECT mode,departments FROM core_module_access WHERE module=?", (key,)).fetchone()
    if row:
        return row["mode"], tuple(json.loads(row["departments"]))
    policy = (settings.module_access or {}).get(key, {})
    return policy.get("mode", "all"), tuple(policy.get("departments", []))


def allowed(conn, settings, user, key):
    mode, departments = policy_for(conn, settings, key)
    if mode == "all":
        return True
    if mode != "departments":
        return False
    inactive = {row["code"] for row in conn.execute("SELECT code FROM core_departments WHERE active=0")}
    return bool((set(user.depts) & set(departments)) - inactive)
