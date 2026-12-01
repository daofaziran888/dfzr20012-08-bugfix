"""规则身份与启停凭据的纯函数工具。

规则引擎里的 RULES 是静态元数据；规则的启停决定必须落在可持久化的
rule_state 记录里，扫描只消费带凭据的快照。本模块不依赖 store，
避免存储层初始化时出现循环导入。
"""
from __future__ import annotations

from datetime import datetime, timezone
import re
from typing import Any
import uuid

ENABLED_STATUS = "已确认"
DISABLED_STATUS = "草稿"
RULE_STATUSES = {"草稿", "待确认", "已确认", "已撤回"}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _rules() -> list[dict[str, Any]]:
    # 规则目录是纯静态元数据，不依赖 store，可在模块顶层安全导入。
    from app.rule_catalog import RULES

    return RULES


def normalize_rule_key(value: str) -> str:
    digits = re.sub(r"\D", "", value)
    return f"R{int(digits):03d}" if digits else ""


def rule_key_for_row(row: dict[str, Any]) -> str | None:
    """从一条规则配置行解析出对应的引擎规则编号。

    历史配置里同一规则可能来自种子数据或多次导入，登记编号/名称可能重复，
    但「生效版本」和导入备注里的引擎规则ID 始终指向唯一规则。优先使用
    显式引擎ID，其次生效版本，最后才回退到规则名称。
    """
    note = str(row.get("备注说明") or "")
    match = re.search(r"(?:引擎规则ID|规则ID|engine[_ ]?id)\s*[：:=]\s*(R?\d+)", note, re.I)
    if match:
        return normalize_rule_key(match.group(1))

    version = str(row.get("生效版本") or "").strip()
    match = re.fullmatch(r"v\s*(R?\d+)", version, re.I)
    if match:
        key = normalize_rule_key(match.group(1))
        if key in {rule["id"] for rule in _rules()}:
            return key

    name = str(row.get("规则名称") or "").strip()
    return _name_key_map().get(name)


def _name_key_map() -> dict[str, str]:
    return {rule["name"]: rule["id"] for rule in _rules()}


def new_credential(rule_key: str, revision: int) -> str:
    """一次启停决定签发的凭据；扫描只能引用已持久化的凭据。"""
    return f"CRED-{rule_key}-r{revision}-{uuid.uuid4().hex[:8]}"


def decision_pending(status: str) -> bool:
    return status not in (ENABLED_STATUS, "已撤回")


def _legacy_row(row: dict[str, Any]) -> dict[str, Any]:
    """原样保留历史配置行；不裁剪字段，避免丢失旧配置的原貌。"""
    return dict(row)


def derive_state_records(rule_rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从历史规则行推导出唯一一份启停状态。

    同一引擎规则的多份旧行/导入行只产生一条状态记录；实际选中的行、全部
    历史行原貌、以及最终凭据都记录在状态里。若历史行本身的启停字段互相
    矛盾，按选中行的决定收敛，并把这些冲突行记入 conflicting_aliases，
    让审计能看到「原貌」而不是被静默改写。
    """
    grouped: dict[str, list[dict[str, Any]]] = {}
    for row in rule_rows:
        key = rule_key_for_row(row)
        if key:
            grouped.setdefault(key, []).append(row)

    records: list[dict[str, Any]] = []
    for index, rule in enumerate(_rules(), start=1):
        key = rule["id"]
        aliases = grouped.get(key, [])
        chosen = max(aliases, key=lambda row: int(row.get("id") or 0)) if aliases else None
        if chosen is not None:
            raw_status = str(chosen.get("status") or "")
            enabled = raw_status == ENABLED_STATUS and not chosen.get("abnormal")
            status = raw_status if raw_status in RULE_STATUSES else (
                ENABLED_STATUS if enabled else DISABLED_STATUS
            )
        else:
            enabled = bool(rule.get("enabled", True))
            status = ENABLED_STATUS if enabled else DISABLED_STATUS

        conflicts = [
            row.get("id") for row in aliases
            if row.get("status") != chosen.get("status")
        ]
        records.append({
            "id": index,
            "rule_key": key,
            "rule_name": rule["name"],
            "enabled": enabled,
            "status": status,
            "pending": decision_pending(status),
            "revision": 1,
            "credential": new_credential(key, 1),
            "decided_at": now_iso(),
            "source_row_id": chosen.get("id") if chosen else None,
            "source_reg_no": chosen.get("登记编号") if chosen else None,
            "selected_row_id": chosen.get("id") if chosen else None,
            "aliases": [row.get("id") for row in aliases],
            "conflicting_aliases": conflicts,
            "legacy_rows": [_legacy_row(row) for row in aliases],
        })
    return records



def apply_state_to_rows(
    rule_rows: list[dict[str, Any]],
    state_records: list[dict[str, Any]],
    *,
    expose_credential: bool = True,
) -> None:
    """把所有别名行（含重复的旧行/导入行）显示成同一条生效决定。

    只改启停相关字段，规则名称、编号、版本、备注等历史内容保持原样。
    """
    by_key = {record["rule_key"]: record for record in state_records}
    for row in rule_rows:
        key = rule_key_for_row(row)
        record = by_key.get(key) if key else None
        if record is None:
            continue
        row["status"] = record["status"]
        row["pending"] = record["pending"]
        if expose_credential:
            row["规则凭据"] = record["credential"]
