"""审查规则领域服务：管理审查规则配置，提供规则导入导出、启用禁用和扫描联动。"""
from __future__ import annotations

from typing import Any

from app.rule_defs import (
    DISABLED_STATUS,
    ENABLED_STATUS,
    apply_state_to_rows,
    decision_pending,
    new_credential,
    now_iso,
    rule_key_for_row,
)
from app.services.base import BaseModuleService
from app.services.rule_engine import RULES
from app.store import store


class RuleSetService(BaseModuleService):
    MODULE = "rule_set"
    ENTITY = "规则"
    OPERATION_TERM = "启用规则"
    LIST_FIELDS = ["规则名称", "适用情形", "触发条件", "建议方案", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["规则名称", "适用情形", "触发条件"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {"启用规则": "已确认", "确认启用": "已确认", "提交确认": "待确认", "撤回记录": "已撤回"}
    NEGATIVE_ACTIONS = ["撤回记录"]
    # 撤回规则等于停用：扫描不应再消费这条规则。
    DISABLE_ACTIONS = {"撤回记录"}

    def list_entries(self, **kwargs: Any):
        """列表展示已持久化的启停决定，别名行共享同一个决定与凭据。"""
        items, total = super().list_entries(**kwargs)
        apply_state_to_rows(items, store.rule_states())
        return [self._with_credential(row) for row in items], total

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = super().get_entry(entry_id)
        if entry is None:
            return None
        apply_state_to_rows([entry], store.rule_states())
        return self._with_credential(entry)

    @staticmethod
    def _with_credential(row: dict[str, Any]) -> dict[str, Any]:
        """让规则页面直接显示当前生效决定对应的启停凭据。"""
        item = dict(row)
        key = rule_key_for_row(item)
        if key:
            record = next(
                (r for r in store.rule_states() if r["rule_key"] == key), None
            )
            if record:
                item["规则凭据"] = record["credential"]
                item["启停决定"] = "已启用" if record["enabled"] else "已停用"
        return item

    def import_builtin_rules(self) -> dict[str, Any]:
        """将内置规则引擎中的规则导入到审查规则模块。

        导入会追加新行，可能与历史行同编号。启停决定仍以 rule_state 为准，
        新导入的行不会覆盖或分叉已有决定。
        """
        with store.edit(self.MODULE):
            existing = store.rows(self.MODULE)
            max_id = max((int(row.get("id", 0)) for row in existing), default=0)
            imported_count = 0
            state_by_key = {record["rule_key"]: record for record in store.rule_states()}

            for rule in RULES:
                max_id += 1
                state = state_by_key.get(rule["id"])
                status = state["status"] if state else (
                    ENABLED_STATUS if rule["enabled"] else DISABLED_STATUS
                )
                existing.append({
                    "id": max_id,
                    "规则名称": rule["name"],
                    "适用情形": rule["category"],
                    "触发条件": "、".join(rule["keywords"]),
                    "建议方案": rule["suggestion"],
                    "登记编号": f"RULE-{max_id:04d}",
                    "负责人": "系统导入",
                    "生效版本": f"v{rule['id']}",
                    "备注说明": f"风险等级：{rule['risk_level']}，引擎规则ID：{rule['id']}",
                    "status": status,
                    "pending": state["pending"] if state else not rule["enabled"],
                    "abnormal": False,
                })
                imported_count += 1
            if state_by_key:
                apply_state_to_rows(existing, list(state_by_key.values()))

        return {"imported": imported_count, "total_rules": len(RULES)}

    def get_enabled_rule_names(self) -> list[str]:
        """获取所有已启用规则的名称列表，供扫描引擎参考。"""
        return store.enabled_rule_names()

    def get_rule_credentials(self) -> list[dict[str, Any]]:
        """暴露每条规则当前的启停凭据，便于扫描报告和风险登记核对。"""
        return [
            {
                "rule_id": record["rule_key"],
                "rule_name": record["rule_name"],
                "decision": "已启用" if record["enabled"] else "已停用",
                "status": record["status"],
                "revision": record["revision"],
                "credential": record["credential"],
                "decided_at": record["decided_at"],
                "aliases": record.get("aliases", []),
            }
            for record in store.rule_states()
        ]

    def toggle_rule(
        self,
        rule_id: int,
        enabled: bool,
        *,
        expected_revision: int | None = None,
        credential: str | None = None,
    ) -> dict[str, Any] | None:
        """启用或禁用规则。

        决定写入持久化的 rule_state（同一引擎规则只此一份），并用
        revision 做比较并交换：法务停用与另一位法务的扫描并发时，扫描
        要么消费停用前的旧凭据，要么消费停用后的新凭据，不会两处不一致。
        """
        entry = store.find(self.MODULE, rule_id)
        if entry is None:
            return None
        rule_key = rule_key_for_row(entry)
        if rule_key is None:
            return None

        current = next(
            (record for record in store.rule_states() if record["rule_key"] == rule_key),
            None,
        )
        if current is None:
            return None
        if expected_revision is not None and int(current["revision"]) != expected_revision:
            raise RuntimeError(
                f"规则 {rule_key} 的启停状态已被其他操作更新，请刷新后重试"
            )

        target_status = ENABLED_STATUS if enabled else DISABLED_STATUS
        with store.rule_decision(rule_key, int(current["revision"])) as record:
            record["enabled"] = enabled
            record["status"] = target_status
            record["pending"] = decision_pending(target_status)
            record["revision"] = int(record["revision"]) + 1
            record["credential"] = credential or new_credential(rule_key, record["revision"])
            record["decided_at"] = now_iso()
            record["selected_row_id"] = entry.get("id")
            record["source_row_id"] = entry.get("id")
            record["source_reg_no"] = entry.get("登记编号")
            decided = dict(record)

        # 状态记录与展示行在 rule_decision 同一事务内已同步写出；
        # 这里从持久化结果读回展示行，回执与刷新后的页面必然一致。
        return self.get_entry(rule_id) or decided

    def run_action(
        self, entry_id: int, action: str
    ) -> tuple[dict[str, Any] | None, str]:
        """规则动作经由持久化的启停状态落地，而不是只改展示行。"""
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        target = self.ACTION_RULES.get(action)
        if target is None:
            return None, f"动作「{action}」不属于{self.MODULE}可执行范围"

        if action in self.DISABLE_ACTIONS:
            updated = self.toggle_rule(entry_id, False)
            if updated is None:
                return None, f"{self.ENTITY} {entry_id} 缺少可识别的规则编号"
            return updated, f"{self.ENTITY}已{action}（停用）"

        if target == "已确认":
            updated = self.toggle_rule(entry_id, True)
            if updated is None:
                return None, f"{self.ENTITY} {entry_id} 缺少可识别的规则编号"
            return updated, f"{self.ENTITY}已{action}"

        # 提交确认等仅流转展示状态的动作，不改变启停决定。
        with store.edit(self.MODULE):
            row = store.find(self.MODULE, entry_id)
            row["status"] = target
            row["pending"] = decision_pending(target)
            row["abnormal"] = action in self.NEGATIVE_ACTIONS
            apply_state_to_rows([row], store.rule_states())
        return self.get_entry(entry_id), f"{self.ENTITY}已{action}"
