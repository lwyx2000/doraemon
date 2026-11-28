"""Holdings router — 多券商统一持仓：查询/导入/变更/删除/快照。"""

import csv
import io
from typing import Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile

from models import (
    ApiResponse,
    HoldingImportRequest,
    HoldingUpdate,
    HoldingUploadRequest,
    ManualAccountRequest,
    ManualHoldingRequest,
)
from services.holdings_service import (
    HOLDING_TYPES,
    add_manual_holding,
    build_holdings_view,
    count_account_holdings,
    delete_holding,
    delete_manual_holding,
    get_holding_history,
    get_holdings_archive,
    get_snapshots,
    import_holdings,
    take_snapshot,
    update_holding,
)
from services.manual_account_service import (
    create_manual_account,
    delete_manual_account,
    ensure_manual_account,
    find_by_id as find_manual_account,
    list_manual_accounts,
)
from services.external_upload_service import split_by_account, resolve_groups
from services.import_log_service import add_import_log
from core.deps import get_current_user, resolve_external_user_id

router = APIRouter(prefix="/holdings", tags=["holdings"])


@router.get("", response_model=ApiResponse[dict])
def list_holdings(
    type: str | None = None,
    broker: str | None = None,
    account: str | None = None,
    broker_account: str | None = None,
    refresh: int = 0,
    user_id: str = Depends(get_current_user),
):
    """持仓明细 + 行情盈亏 + 汇总统计，支持按类型/券商/子账户/资金账号过滤。

    2026-11-14 起 type 不再做白名单校验（外部程序会传 repo / bond_cb 等）。
    ``refresh=1`` 跳过 30s 行情缓存，强制向数据网关重新取实时价（页面刷新用）。
    """
    data = build_holdings_view(
        user_id, type_filter=type, broker_filter=broker, account_filter=account,
        broker_account_filter=broker_account, force_quotes=bool(refresh),
    )
    return ApiResponse(data=data)


@router.get("/custom-accounts", response_model=ApiResponse[list[dict]])
def list_custom_accounts(user_id: str = Depends(get_current_user)):
    """自定义账号（手工维护）列表，附带各自持仓条数。"""
    accounts = list_manual_accounts(user_id)
    for a in accounts:
        a["holding_count"] = count_account_holdings(user_id, a["name"])
    return ApiResponse(data=accounts)


@router.post("/custom-accounts", response_model=ApiResponse[dict])
def create_custom_account(
    body: ManualAccountRequest,
    user_id: str = Depends(get_current_user),
):
    """新建自定义账号；同名或空名返回 409。"""
    item = create_manual_account(user_id, body.name, body.broker or "", body.remark or "")
    if item is None:
        raise HTTPException(status_code=409, detail="账号名不能为空，或已存在同名账号")
    return ApiResponse(data={**item, "holding_count": 0})


@router.delete("/custom-accounts/{account_id}", response_model=ApiResponse[dict])
def remove_custom_account(
    account_id: str,
    user_id: str = Depends(get_current_user),
):
    """删除自定义账号；账号下仍有持仓数据时拒绝（先移除数据，避免误删记录）。"""
    acc = find_manual_account(user_id, account_id)
    if acc is None:
        raise HTTPException(status_code=404, detail="自定义账号不存在")
    n = count_account_holdings(user_id, acc["name"])
    if n:
        raise HTTPException(status_code=409,
                            detail=f"该账号下还有 {n} 条持仓数据，请先移除数据再删除账号")
    if not delete_manual_account(user_id, account_id):
        raise HTTPException(status_code=404, detail="自定义账号不存在")
    return ApiResponse(data={"deleted": True})


@router.post("/manual", response_model=ApiResponse[dict])
def add_manual_holding_endpoint(
    body: ManualHoldingRequest,
    user_id: str = Depends(get_current_user),
):
    """自定义账号手工新增一条持仓（账号不存在时自动创建）。"""
    acc = ensure_manual_account(user_id, body.account, body.broker or "")
    fields = body.model_dump()
    if not fields.get("broker"):
        fields["broker"] = acc.get("broker") or ""
    try:
        item = add_manual_holding(user_id, fields)
    except ValueError as e:
        if str(e) == "duplicate":
            raise HTTPException(status_code=409,
                                detail="该账号已有同一标的，请直接在下方列表编辑数量/成本") from e
        raise HTTPException(status_code=422,
                            detail="请填写账号、代码、名称，且数量 > 0、成本价 ≥ 0") from e
    return ApiResponse(data=item)


@router.delete("/manual/{holding_id}", response_model=ApiResponse[dict])
def remove_manual_holding_endpoint(
    holding_id: str,
    user_id: str = Depends(get_current_user),
):
    """硬删除自定义账号的手工持仓（券商上传的数据不允许走这里）。"""
    if not delete_manual_holding(user_id, holding_id):
        raise HTTPException(status_code=404, detail="手工持仓不存在（仅自定义账号录入的数据可删除）")
    return ApiResponse(data={"deleted": True})


@router.get("/history", response_model=ApiResponse[list[dict]])
def list_holding_history(user_id: str = Depends(get_current_user)):
    """历史持仓（已平仓）：含平仓价与已实现盈亏，按平仓时间倒序。"""
    return ApiResponse(data=get_holding_history(user_id))


@router.get("/history/archive", response_model=ApiResponse[list[dict]])
def list_holding_archive(hold_id: str | None = None, user_id: str = Depends(get_current_user)):
    """覆盖更新前的持仓旧行快照（biz_holdings_history）：按归档时间倒序。
    hold_id 非空时仅看某持仓被覆盖的历史。
    """
    return ApiResponse(data=get_holdings_archive(user_id, hold_id=hold_id))


@router.post("/import", response_model=ApiResponse[dict])
def import_holdings_endpoint(
    body: HoldingImportRequest,
    user_id: str = Depends(get_current_user),
):
    """JSON 文档批量导入：按 code+type+account 去重，重复导入为覆盖更新。"""
    result = import_holdings(user_id, [item.model_dump() for item in body.items], source="web")
    return ApiResponse(data=result)


@router.post("/import/api", response_model=ApiResponse[dict])
def import_holdings_api(body: HoldingUploadRequest):
    """【无鉴权】外部程序批量上传持仓（按资金账号）。

    - 顶层 ``account`` 是整批默认资金账号；逐条 ``broker_account`` 可覆盖，
      因此**一次请求可以传多个资金账号**（多账号预留，不影响单人使用）；
    - 每个账号独立解析 / 自动建券商，逐条回填 ``broker``；
    - 去重键含资金账号，不同账号持有同一标的不会互相覆盖；
    - ``mode=replace`` 按账号全量快照（清仓自动归档）；``dry_run=1`` 只校验不写库；
    - ``type`` 自由字符串：逆回购 / 可转债 / 标准券原样保存；
    - 旧调用（只带顶层 account）行为完全兼容。
    """
    user_id = resolve_external_user_id(body.user_id, body.username)
    default_account = (body.account or body.broker_code or "").strip()
    source = body.source or "api"
    dry = int(body.dry_run or 0) == 1
    mode = str(body.mode or "merge").strip().lower()
    if mode not in ("merge", "replace"):
        mode = "merge"

    items = [it.model_dump() for it in body.items]
    groups, failed = split_by_account(items, default_account)
    resolved, resolve_failed = resolve_groups(
        user_id, groups, body.broker_name, body.remark, body.terminal)
    failed.extend(resolve_failed)

    totals = {"added": 0, "updated": 0, "removed": 0, "failed": list(failed),
              "by_account": [], "dry_run": dry}
    for acc, g in resolved.items():
        res = import_holdings(
            user_id, g["items"], source=source, default_account=acc,
            mode=mode, dry_run=dry,
        )
        for k in ("added", "updated", "removed"):
            totals[k] += res.get(k, 0)
        totals["failed"].extend(res.get("failed", []))
        totals["by_account"].append({
            "account": acc, "broker": g["broker_name"],
            "added": res.get("added", 0), "updated": res.get("updated", 0),
            "removed": res.get("removed", 0),
            "failed": len(res.get("failed", [])),
        })
        if not dry:
            add_import_log(user_id, "holdings", source, acc, g["broker_name"],
                           res, total=len(g["items"]))
    if not resolved:
        add_import_log(user_id, "holdings", source, default_account, "",
                       {"failed": failed}, total=len(items))
    if dry:
        totals["would_add"] = totals["added"]
        totals["would_update"] = totals["updated"]
        totals["added"] = totals["updated"] = totals["removed"] = 0
    return ApiResponse(data=totals)


# CSV 列名映射（兼容华泰 PC 客户端等常见导出表头）
_CSV_HEADER_ALIASES: dict[str, list[str]] = {
    "code": ["code", "证券代码", "代码", " stock code", "基金代码"],
    "name": ["name", "证券名称", "名称", "stock name", "基金名称"],
    "type": ["type", "类型", "品种", "持仓类型"],
    "quantity": ["quantity", "持仓数量", "数量", "持仓/可用", "可用数量", "证券数量"],
    "cost_price": ["cost_price", "成本价", "成本", "买入均价", "持仓成本", "现价/成本"],
    "broker": ["broker", "券商", "券商名称", "渠道"],
    "account": ["account", "账户", "子账户", "资金账户", "账号类型"],
    "open_date": ["open_date", "建仓日期", "开仓日期", "买入日期"],
    "currency": ["currency", "币种", "货币"],
}


def _normalize_csv_row(row: dict[str, Any]) -> dict[str, Any]:
    """把各种中文/英文表头统一成 schema 字段。"""
    out: dict[str, Any] = {}
    lowered = {k.strip().lower(): v for k, v in row.items() if k is not None}
    for field, aliases in _CSV_HEADER_ALIASES.items():
        for alias in aliases:
            if alias in lowered and lowered[alias] not in (None, ""):
                out[field] = lowered[alias]
                break
    return out


@router.post("/import/csv", response_model=ApiResponse[dict])
async def import_holdings_csv(
    file: UploadFile = File(...),
    broker: str = Form(""),
    account: str = Form(""),
    user_id: str = Depends(get_current_user),
):
    """CSV 文件批量导入：从 Excel 另存为的 CSV 或券商客户端导出文件直接上传。
    表单字段 broker / account 可为所有行提供默认值；CSV 行内同名字段优先级更高。
    """
    if not file.filename or not file.filename.lower().endswith((".csv", ".txt")):
        raise HTTPException(status_code=400, detail="仅支持 .csv / .txt 文件")
    content = await file.read()
    # 尝试常见中文编码
    text = None
    for enc in ("utf-8-sig", "gbk", "gb2312", "utf-8"):
        try:
            text = content.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        raise HTTPException(status_code=400, detail="无法识别文件编码")

    reader = csv.DictReader(io.StringIO(text))
    items: list[dict[str, Any]] = []
    for idx, raw in enumerate(reader):
        if not any(v not in (None, "") for v in raw.values()):
            continue
        row = _normalize_csv_row(raw)
        if not row.get("code") or not row.get("name"):
            continue
        # 默认值
        if broker and not row.get("broker"):
            row["broker"] = broker
        if account and not row.get("account"):
            row["account"] = account
        # 未指定类型时根据代码推断
        if not row.get("type"):
            code = str(row.get("code") or "")
            if code.startswith(("1", "5", "0", "2", "3")) and len(code) == 6:
                row["type"] = "etf"  # 场内基金统称 etf（含 ETF/LOF）
            elif code.startswith(("6", "0", "3")) and len(code) == 6:
                row["type"] = "stock"
            else:
                row["type"] = "stock"
        items.append(row)

    if not items:
        raise HTTPException(status_code=400, detail="未解析到有效持仓行")

    result = import_holdings(user_id, items, source="web")
    return ApiResponse(data=result)


@router.put("/{holding_id}", response_model=ApiResponse[dict])
def update_holding_endpoint(
    holding_id: str,
    body: HoldingUpdate,
    user_id: str = Depends(get_current_user),
):
    """手动变更持仓（数量/成本/手动现价/券商等）。"""
    fields = body.model_dump(exclude_unset=True)
    item = update_holding(user_id, holding_id, fields)
    if item is None:
        raise HTTPException(status_code=404, detail="持仓不存在")
    return ApiResponse(data=item)


@router.delete("/{holding_id}", response_model=ApiResponse[dict])
def delete_holding_endpoint(
    holding_id: str,
    user_id: str = Depends(get_current_user),
):
    deleted = delete_holding(user_id, holding_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="持仓不存在")
    return ApiResponse(data={"deleted": True})


@router.get("/snapshots", response_model=ApiResponse[list[dict]])
def list_snapshots(user_id: str = Depends(get_current_user)):
    """历史每日快照（总市值/总盈亏），用于历史盈亏曲线。"""
    return ApiResponse(data=get_snapshots(user_id))


@router.post("/snapshot", response_model=ApiResponse[dict])
def take_snapshot_endpoint(user_id: str = Depends(get_current_user)):
    """手动触发当日快照（重新抓取行情计算后落库）。"""
    snap = take_snapshot(user_id)
    if snap is None:
        raise HTTPException(status_code=400, detail="无持仓或无可定价标的，无法生成快照")
    return ApiResponse(data=snap)
