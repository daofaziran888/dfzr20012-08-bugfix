"""条款扫描领域服务：集成规则引擎，扫描合同时自动关联风险记录和审查规则。"""
from __future__ import annotations

import hashlib
from typing import Any

from app.rule_defs import now_iso
from app.services.base import BaseModuleService
from app.services.rule_engine import (
    calculate_overall_risk,
    get_enabled_rule_states,
    get_rule_states,
    scan_clause_with_snapshot,
)
from app.store import store


class ClauseScannerService(BaseModuleService):
    MODULE = "clause_scanner"
    ENTITY = "扫描报告"
    OPERATION_TERM = "确认扫描"
    LIST_FIELDS = ["被扫合同", "扫描范围", "扫描结果", "风险等级", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["被扫合同", "扫描范围", "扫描结果"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"确认扫描": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]

    @staticmethod
    def _with_credential(row: dict[str, Any]) -> dict[str, Any]:
        """在列表/详情上附一行本报告实际消费的规则启停凭据。

        历史报告沿用保存时的快照，不因规则后来被停用而丢失证据。
        """
        item = dict(row)
        credentials = row.get("_rule_credentials")
        if credentials:
            hit_ids = {
                f.get("rule_id") for f in row.get("_findings", [])
            }
            hit = [c for c in credentials if c.get("rule_id") in hit_ids]
            chosen = hit or credentials
            item["规则凭据"] = "；".join(
                f"{c.get('rule_id')}:{c.get('credential')}" for c in chosen
            )
            item["规则凭据摘要"] = {
                "已启用": sum(1 for c in credentials if c.get("decision") == "已启用"),
                "已停用": sum(1 for c in credentials if c.get("decision") == "已停用"),
                "命中": len(hit),
            }
        return item

    def list_entries(self, **kwargs: Any):
        items, total = super().list_entries(**kwargs)
        return [self._with_credential(row) for row in items], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = super().get_entry(entry_id)
        return self._with_credential(entry) if entry else None

    def _create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super()._create_entry(values)
        if entry is None:
            return None, missing

        # 自动执行扫描：根据「扫描结果」字段中的条款内容执行规则匹配
        clause_text = str(values.get("扫描结果", ""))
        contract_name = str(values.get("被扫合同", ""))

        if clause_text and clause_text != "—":
            # 一次扫描只消费一份规则快照；调用方若已算好，必须原样复用。
            # 没有预计算时（例如登记接口直接创建报告），即时取当前规则状态。
            precomputed = values.get("_precomputed")
            if precomputed:
                findings = precomputed["findings"]
                rule_snapshot = precomputed["rule_snapshot"]
                scanned_at = precomputed["scanned_at"]
            else:
                findings, rule_snapshot = scan_clause_with_snapshot(
                    clause_text, get_rule_states()
                )
                scanned_at = now_iso()
            risk_summary = calculate_overall_risk(findings)

            # 更新扫描报告
            entry["扫描结果"] = f"共发现{len(findings)}项风险"
            entry["风险等级"] = risk_summary["overall_risk"]
            entry["备注说明"] = (
                f"扫描完成：高风险{risk_summary['high_count']}项、"
                f"中风险{risk_summary['medium_count']}项、"
                f"低风险{risk_summary['low_count']}项"
            )

            entry["_findings"] = findings
            entry["_risk_summary"] = risk_summary
            entry["_rule_snapshot"] = rule_snapshot
            entry["_rule_credentials"] = [
                {
                    "rule_id": item["rule_id"],
                    "rule_name": item["rule_name"],
                    "decision": item["decision"],
                    "credential": item["credential"],
                    "revision": item["revision"],
                }
                for item in rule_snapshot
            ]
            entry["_scanned_at"] = scanned_at

        return entry, []

    def scan_contract(
        self,
        contract_name: str,
        clause_text: str,
        rule_states: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """对指定合同执行条款扫描，返回扫描结果和风险发现。

        rule_states 用于恢复一笔在重启前已进入应用、已捕获规则快照的扫描：
        调用方传入它当时实际消费的规则状态，报告就固定在同一轮命中和凭据上。
        扫描报告与它派生的风险记录在同一事务里落盘，服务在两步之间重启
        也不会留下半份结果。
        """
        if rule_states is None:
            rule_states = get_rule_states()
        findings, rule_snapshot = scan_clause_with_snapshot(clause_text, rule_states)
        risk_summary = calculate_overall_risk(findings)
        scanned_at = now_iso()

        values = {
            "被扫合同": contract_name,
            "扫描范围": "全部条款",
            "扫描结果": clause_text,
            "_precomputed": {
                "findings": findings,
                "rule_snapshot": rule_snapshot,
                "scanned_at": scanned_at,
            },
        }
        with store.edit(self.MODULE, "risk_entry"):
            entry, _ = self._create_entry(values)
            scan_result = entry or {}
            scan_id = scan_result.get("id", 0)
            if scan_id:
                scan_result["_idempotency_key"] = self._idempotency_key(
                    contract_name, clause_text
                )
            if findings and scan_id:
                self._write_risk_entries(contract_name, scan_id, findings)

        if scan_id:
            scan_result["风险等级"] = risk_summary["overall_risk"]
            snapshot_credentials = {
                c["rule_id"]: c for c in scan_result.get("_rule_credentials", [])
            }
            entry_findings = []
            for f in findings:
                cred = snapshot_credentials.get(f["rule_id"], {})
                entry_findings.append({
                    "rule_id": f["rule_id"],
                    "rule_name": f["rule_name"],
                    "risk_level": f["risk_level"],
                    "category": f["risk_category"],
                    "suggestion": f["suggestion"],
                    "resolution": f["resolution"],
                    "excerpts": f["matched_excerpts"],
                    # 扫描列表据此显示本报告实际消费的规则启停凭据。
                    "rule_decision": cred.get("decision"),
                    "rule_credential": f["rule_credential"],
                    "rule_revision": f["rule_revision"],
                })
            scan_result["findings"] = entry_findings

        return {
            "scan_id": scan_id,
            "contract_name": contract_name,
            "risk_summary": risk_summary,
            "findings_count": len(findings),
            "findings": findings,
            "enabled_rules_count": len(get_enabled_rule_states()),
            "rule_snapshot": rule_snapshot,
        }

    @staticmethod
    def _idempotency_key(contract_name: str, clause_text: str) -> str:
        return hashlib.sha256(
            f"{contract_name}\x00{clause_text}".encode("utf-8")
        ).hexdigest()

    def restore_scan(
        self,
        contract_name: str,
        clause_text: str,
        rule_states: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """恢复一笔可能因重启中断的扫描，并确认它属于哪一轮。

        - 已完整落盘的同一笔扫描：直接返回原报告和原命中的规则凭据，
          不追加新报告、不产生重复风险记录，也不按重启后的规则重新扫描。
        - 报告存在但风险记录缺失（异常中断留下的半成品）：用报告里保存
          的规则快照补齐风险记录，仍然保持原一轮的命中与凭据。
        - 完全不存在：若调用方捕获了重启前消费的规则快照，就按那份快照
          生成报告；否则按当前持久化的规则状态执行一笔新扫描。
        """
        key = self._idempotency_key(contract_name, clause_text)
        existing = next(
            (
                row for row in store.rows(self.MODULE)
                if row.get("_idempotency_key") == key
                and str(row.get("被扫合同")) == contract_name
            ),
            None,
        )
        if existing is not None:
            self._ensure_risk_entries(existing)
            return {
                "scan_id": existing.get("id"),
                "restored": True,
                "contract_name": contract_name,
                "risk_summary": existing.get("_risk_summary"),
                "findings_count": len(existing.get("_findings", [])),
                "findings": existing.get("_findings", []),
                "enabled_rules_count": len(get_enabled_rule_states()),
                "rule_snapshot": existing.get("_rule_snapshot", []),
            }
        result = self.scan_contract(contract_name, clause_text, rule_states)
        result["restored"] = False
        return result

    def _ensure_risk_entries(self, report: dict[str, Any]) -> None:
        """按报告自带的命中补齐风险记录；已存在的风险不重复写入。"""
        scan_id = report.get("id")
        findings = report.get("_findings", [])
        if not scan_id or not findings:
            return
        with store.edit("risk_entry"):
            existing = store.rows("risk_entry")
            done = {
                row.get("_rule_id") for row in existing
                if row.get("_scan_id") == scan_id
            }
            missing = [f for f in findings if f.get("rule_id") not in done]
            if missing:
                self._write_risk_entries(
                    str(report.get("被扫合同", "")), scan_id, missing
                )

    def _write_risk_entries(
        self, contract_name: str, scan_id: int, findings: list[dict[str, Any]]
    ) -> None:
        """把扫描发现写入 risk_entry；调用方负责开启事务。"""
        risk_rows = store.rows("risk_entry")
        max_id = max((int(row.get("id", 0)) for row in risk_rows), default=0)

        for finding in findings:
            max_id += 1
            risk_record = {
                "id": max_id,
                "风险类型": finding["rule_name"],
                "涉及条款": contract_name,
                "严重程度": finding["risk_level"],
                "处置状态": "待处置",
                "登记编号": f"RISK-{max_id:04d}",
                "负责人": "系统自动",
                "生效版本": f"scan-{scan_id}",
                "备注说明": f"扫描发现：{finding['suggestion'][:50]}...",
                "status": "草稿",
                "pending": True,
                "abnormal": finding["risk_level"] == "高风险",
                "_scan_id": scan_id,
                "_rule_id": finding["rule_id"],
                "_resolution": finding["resolution"],
                # 交接风险时，法务可据此确认命中来自哪一次有效扫描。
                "_rule_status": finding.get("rule_status"),
                "_rule_revision": finding.get("rule_revision"),
                "_rule_credential": finding.get("rule_credential"),
            }
            risk_rows.append(risk_record)

    def get_scan_rule_credential(self, scan_id: int) -> dict[str, Any] | None:
        """读取某份扫描报告保存的规则凭据快照（用于历史报告复核）。"""
        entry = store.find(self.MODULE, scan_id)
        if entry is None:
            return None
        return {
            "scan_id": entry.get("id"),
            "scanned_at": entry.get("_scanned_at"),
            "rules": entry.get("_rule_snapshot", []),
            "credentials": entry.get("_rule_credentials", []),
            "findings": entry.get("_findings", []),
        }
