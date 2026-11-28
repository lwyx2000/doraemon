"""自定义账号服务 — 手工维护的资金账号（不依赖券商客户端上传）。

与 account_name_service / terminal_broker_service 一致：
- mock 模式使用进程内存存储；
- DuckDB 模式首次使用时懒创建 biz_manual_accounts 表。

自定义账号的持仓数据直接写 biz_holdings（broker_account = 账号名，
biz = 'manual' 作为来源标记），因此会自然进入汇总 / 当前持仓 / 集中度
等全部口径，不需要另建一套表。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from core.config import USE_MOCK_DATA
from database.sqlite_connection import get_biz_db

_TABLES_READY = False

# mock 模式内存存储
_mock_accounts: dict[str, list[dict]] = {}


# ============================================================
# DuckDB 懒建表
# ============================================================

def _ensure_tables() -> None:
    global _TABLES_READY
    if _TABLES_READY or USE_MOCK_DATA:
        return
    db = get_biz_db()
    db.execute(
        """
        CREATE TABLE IF NOT EXISTS biz_manual_accounts (
            id         VARCHAR PRIMARY KEY,
            fk_user    BIGINT NOT NULL,
            name       VARCHAR(50) NOT NULL,
            broker     VARCHAR(50),
            remark     VARCHAR(200),
            created_at VARCHAR,
            updated_at VARCHAR
        )
        """
    )
    _TABLES_READY = True


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ============================================================
# CRUD
# ============================================================

def _load(user_id: str) -> list[dict]:
    if USE_MOCK_DATA:
        return _mock_accounts.setdefault(user_id, [])
    _ensure_tables()
    db = get_biz_db()
    rows = db.fetchall(
        "SELECT id, name, broker, remark, created_at, updated_at "
        "FROM biz_manual_accounts WHERE fk_user = ? ORDER BY created_at",
        [user_id],
    )
    return [
        {
            "id": r[0], "name": r[1], "broker": r[2] or "",
            "remark": r[3] or "", "created_at": r[4], "updated_at": r[5],
        }
        for r in rows
    ]


def _save(user_id: str, item: dict) -> None:
    if USE_MOCK_DATA:
        items = _mock_accounts.setdefault(user_id, [])
        for i, a in enumerate(items):
            if a["id"] == item["id"]:
                items[i] = item
                return
        items.append(item)
        return
    _ensure_tables()
    db = get_biz_db()
    db.execute("DELETE FROM biz_manual_accounts WHERE id = ?", [item["id"]])
    db.execute(
        "INSERT INTO biz_manual_accounts (id, fk_user, name, broker, remark, created_at, updated_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        [item["id"], user_id, item["name"], item.get("broker") or "",
         item.get("remark") or "", item["created_at"], item["updated_at"]],
    )


def list_manual_accounts(user_id: str) -> list[dict]:
    return _load(user_id)


def find_by_name(user_id: str, name: str) -> dict | None:
    name = (name or "").strip()
    if not name:
        return None
    for a in _load(user_id):
        if a["name"] == name:
            return a
    return None


def find_by_id(user_id: str, account_id: str) -> dict | None:
    for a in _load(user_id):
        if a["id"] == account_id:
            return a
    return None


def create_manual_account(
    user_id: str, name: str, broker: str = "", remark: str = ""
) -> dict | None:
    """新增自定义账号；同名已存在时返回 None（路由返回 409）。"""
    name = (name or "").strip()
    if not name:
        return None
    if find_by_name(user_id, name) is not None:
        return None
    now = _now_iso()
    item = {
        "id": str(uuid.uuid4()), "name": name,
        "broker": (broker or "").strip(), "remark": (remark or "").strip(),
        "created_at": now, "updated_at": now,
    }
    _save(user_id, item)
    return item


def ensure_manual_account(user_id: str, name: str, broker: str = "") -> dict:
    """账号不存在时自动建（手工加数据时允许直接输入新账号名）。"""
    exist = find_by_name(user_id, name)
    if exist is not None:
        return exist
    created = create_manual_account(user_id, name, broker)
    if created is not None:
        return created
    return find_by_name(user_id, name) or {"id": "", "name": name, "broker": broker or ""}


def delete_manual_account(user_id: str, account_id: str) -> bool:
    item = find_by_id(user_id, account_id)
    if item is None:
        return False
    if USE_MOCK_DATA:
        items = _mock_accounts.setdefault(user_id, [])
        items[:] = [a for a in items if a["id"] != account_id]
        return True
    _ensure_tables()
    db = get_biz_db()
    db.execute("DELETE FROM biz_manual_accounts WHERE id = ?", [account_id])
    return True
