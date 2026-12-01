"""统一资源接口：查询、导出、登记和动作按模块 key 分派到领域服务。"""
from __future__ import annotations

import csv
import io
from typing import Any

from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from app.schemas import ActionPayload, ActionResult, EntryPayload, PageResult
from app.services import service_for

router = APIRouter(prefix="/api", tags=["业务资源"])


def require_service(module: str):
    service = service_for(module)
    if service is None:
        raise HTTPException(status_code=404, detail=f"未知业务模块：{module}")
    return service


@router.get("/{module}", response_model=PageResult[dict])
def list_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    size: int = Query(default=20, ge=1, le=200),
) -> PageResult[dict]:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, total = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=page, size=size)
    return PageResult(items=items, total=total, page=page, size=size)


@router.get("/{module}/rule-credentials", response_model=dict)
def rule_credentials(module: str) -> dict[str, Any]:
    """规则的当前启停凭据；扫描报告和风险交接据此核对实际消费的规则。"""
    service = require_service(module)
    if module != "rule_set":
        raise HTTPException(status_code=404, detail=f"{module} 没有规则启停凭据")
    return {"items": service.get_rule_credentials()}


@router.get("/{module}/export")
def export_entries(
    module: str,
    request: Request,
    keyword: str | None = Query(default=None),
    status: str | None = Query(default=None),
) -> StreamingResponse:
    service = require_service(module)
    filters = {
        key: value.strip()
        for key, value in request.query_params.items()
        if key in service.LIST_FIELDS and value.strip()
    }
    items, _ = service.list_entries(
        filters=filters, keyword=keyword, status=status, page=1, size=1_000_000)
    output = io.StringIO()
    output.write("\ufeff")
    writer = csv.writer(output, lineterminator="\n")
    writer.writerow(["id", *service.LIST_FIELDS, "status"])
    for item in items:
        values = [item.get("id"), *(item.get(field, "") for field in service.LIST_FIELDS),
                  item.get("status", "")]
        writer.writerow([
            "'" + str(value) if str(value or "").startswith(("=", "+", "-", "@")) else value
            for value in values
        ])
    return StreamingResponse(
        iter([output.getvalue()]), media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{module}.csv"'},
    )


@router.get("/{module}/{entry_id}", response_model=dict)
def get_entry(module: str, entry_id: int) -> dict[str, Any]:
    service = require_service(module)
    entry = service.get_entry(entry_id)
    if entry is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY} {entry_id} 不存在或已归档")
    return entry


@router.post("/{module}", response_model=ActionResult)
def create_entry(module: str, payload: EntryPayload) -> ActionResult:
    service = require_service(module)
    if module == "clause_scanner" and payload.values.get("_restore"):
        values = dict(payload.values)
        values.pop("_restore", None)
        result = service.restore_scan(
            str(values.get("被扫合同", "")),
            str(values.get("扫描结果", "")),
            values.get("_rule_states"),
        )
        entry = service.get_entry(result["scan_id"]) if result.get("scan_id") else None
        return ActionResult(
            ok=entry is not None,
            message=(
                f"扫描报告已恢复（第 {result['scan_id']} 号，{result['findings_count']} 项风险）"
                if result.get("restored") else "扫描报告已登记"
            ),
            entry=entry,
        )
    entry, missing = service.create_entry(payload.values)
    if missing:
        return ActionResult(ok=False, message=f"缺少必填字段：{'、'.join(missing)}")
    return ActionResult(ok=True, message=f"{service.ENTITY}已登记", entry=entry)


@router.get("/{module}/{entry_id}/rule-credential", response_model=dict)
def entry_rule_credential(module: str, entry_id: int) -> dict[str, Any]:
    """扫描报告或风险记录的规则启停凭据，用于交接时核对命中的来源轮次。"""
    service = require_service(module)
    if module == "clause_scanner":
        payload = service.get_scan_rule_credential(entry_id)
    elif module == "risk_entry":
        payload = service.get_scan_provenance(entry_id)
    else:
        raise HTTPException(status_code=404, detail=f"{module} 没有规则启停凭据")
    if payload is None:
        raise HTTPException(status_code=404, detail=f"{service.ENTITY} {entry_id} 不存在或已归档")
    return payload


@router.post("/{module}/{entry_id}/actions", response_model=ActionResult)
def run_action(module: str, entry_id: int, payload: ActionPayload) -> ActionResult:
    service = require_service(module)
    if module == "rule_set":
        try:
            entry, message = service.run_action(entry_id, payload.action.strip())
        except RuntimeError as error:
            return ActionResult(ok=False, message=str(error))
        return ActionResult(ok=entry is not None, message=message, entry=entry)
    entry, message = service.run_action(entry_id, payload.action.strip())
    return ActionResult(ok=entry is not None, message=message, entry=entry)
