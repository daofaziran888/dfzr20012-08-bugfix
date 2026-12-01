"""风险记录领域服务：接收扫描结果、触发修正建议生成、支持按合同和风险等级查询。"""
from __future__ import annotations

from typing import Any

from app.services.base import BaseModuleService
from app.store import store


class RiskEntryService(BaseModuleService):
    MODULE = "risk_entry"
    ENTITY = "风险条目"
    OPERATION_TERM = "登记风险"
    LIST_FIELDS = ["风险类型", "涉及条款", "严重程度", "处置状态", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["风险类型", "涉及条款", "严重程度"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"登记风险": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    @staticmethod
    def _with_provenance(row: dict[str, Any]) -> dict[str, Any]:
        """在风险条目上附上扫描轮次与规则启停凭据。

        法务登记风险时据此判断该命中是否来自一笔有效的原始扫描；
        停用规则之后这里仍显示当初扫描消费的凭据，历史证据不丢。
        """
        item = dict(row)
        if row.get("_rule_credential"):
            item["规则凭据"] = row["_rule_credential"]
            item["扫描轮次"] = row.get("_scan_id")
            item["规则启停"] = row.get("_rule_status")
        return item

    def list_entries(self, **kwargs: Any):
        items, total = super().list_entries(**kwargs)
        return [self._with_provenance(row) for row in items], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = super().get_entry(entry_id)
        return self._with_provenance(entry) if entry else None

    def query_by_contract(self, contract_name: str) -> list[dict[str, Any]]:
        """按合同名称查询关联的所有风险记录。"""
        rows = store.rows(self.MODULE)
        return [
            row for row in rows
            if contract_name in str(row.get("涉及条款", ""))
        ]

    def query_by_risk_level(self, risk_level: str) -> list[dict[str, Any]]:
        """按风险等级查询风险记录。"""
        rows = store.rows(self.MODULE)
        return [
            row for row in rows
            if row.get("严重程度") == risk_level
        ]

    def get_risk_statistics(self) -> dict[str, Any]:
        """返回风险统计汇总：按等级和处置状态分组。"""
        rows = store.rows(self.MODULE)
        by_level = {"高风险": 0, "中风险": 0, "低风险": 0}
        by_disposal: dict[str, int] = {}
        for row in rows:
            level = row.get("严重程度", "")
            if level in by_level:
                by_level[level] += 1
            disposal = row.get("处置状态", "未处置")
            by_disposal[disposal] = by_disposal.get(disposal, 0) + 1

        return {
            "total": len(rows),
            "by_level": by_level,
            "by_disposal": by_disposal,
            "pending": sum(1 for row in rows if row.get("pending")),
            "abnormal": sum(1 for row in rows if row.get("abnormal")),
        }

    def run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        """重写以支持在 edit 上下文外执行跨模块操作。"""
        with store.edit(self.MODULE):
            entry, msg = self._run_action(entry_id, action)
        # 在 edit 上下文外创建跨模块记录
        if entry and action == "登记风险":
            self._create_replacement_suggestion(entry)
        return entry, msg

    def _run_action(self, entry_id: int, action: str) -> tuple[dict[str, Any] | None, str]:
        return super()._run_action(entry_id, action)

    def _create_replacement_suggestion(self, risk_entry: dict[str, Any]) -> None:
        """根据风险记录生成修正建议。"""
        resolution = risk_entry.get("_resolution", "")
        note = risk_entry.get("备注说明", "")

        with store.edit("replacement"):
            repl_rows = store.rows("replacement")
            max_id = max((int(row.get("id", 0)) for row in repl_rows), default=0) + 1

            repl_record = {
                "id": max_id,
                "原文摘录": str(risk_entry.get("涉及条款", "")),
                "风险说明": f"风险类型：{risk_entry.get('风险类型', '')}，严重程度：{risk_entry.get('严重程度', '')}",
                "修正方案": resolution or "请根据风险提示调整相关条款",
                "增补条款": "",
                "登记编号": f"REPL-{max_id:04d}",
                "负责人": risk_entry.get("负责人", "系统自动"),
                "生效版本": risk_entry.get("生效版本", ""),
                "备注说明": f"基于风险记录 {risk_entry.get('登记编号', '')} 自动生成\n{note}",
                "status": "草稿",
                "pending": True,
                "abnormal": risk_entry.get("严重程度") == "高风险",
                "_risk_id": risk_entry.get("id"),
                "_linked_risk": risk_entry.get("登记编号", ""),
                # 交接时随风险一起带出：该命中来自哪一轮有效扫描、哪份规则凭据。
                "_scan_id": risk_entry.get("_scan_id"),
                "_rule_id": risk_entry.get("_rule_id"),
                "_rule_credential": risk_entry.get("_rule_credential"),
                "_rule_revision": risk_entry.get("_rule_revision"),
            }
            repl_rows.append(repl_record)

    def get_scan_provenance(self, entry_id: int) -> dict[str, Any] | None:
        """返回一条风险记录对应的扫描与规则凭据，供法务核对来源。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None
        return {
            "risk_id": entry.get("id"),
            "scan_id": entry.get("_scan_id"),
            "rule_id": entry.get("_rule_id"),
            "rule_status": entry.get("_rule_status"),
            "rule_revision": entry.get("_rule_revision"),
            "rule_credential": entry.get("_rule_credential"),
        }

