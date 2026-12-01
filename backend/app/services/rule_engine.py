"""AI 审查规则引擎：基于本地规则的合同条款风险扫描。

实现关键词匹配、正则模式匹配和风险等级计算，将扫描结果写入 risk_entry。
"""

from __future__ import annotations

import re
from typing import Any

from app.rule_catalog import RULES


# 风险等级权重
RISK_WEIGHTS = {"高风险": 3, "中风险": 2, "低风险": 1}


def get_rule_states() -> list[dict[str, Any]]:
    """返回全部规则状态记录（含停用），供扫描报告完整快照。"""
    from app.store import store

    return list(store.rule_states())


def get_enabled_rule_states() -> list[dict[str, Any]]:
    """返回实际生效的规则状态记录（含启停凭据）。

    启停决定只认已持久化的 rule_state，不读 RULES 里的默认值：
    RULES 只是规则元数据，进程重启不会保留任何内存修改。
    """
    return [
        record for record in get_rule_states()
        if record.get("enabled") and not record.get("pending")
    ]


def get_enabled_rules() -> list[dict[str, Any]]:
    """按实际生效的规则状态返回引擎规则元数据（供展示/统计）。"""
    by_key = {rule["id"]: rule for rule in RULES}
    return [
        by_key[record["rule_key"]]
        for record in get_enabled_rule_states()
        if record["rule_key"] in by_key
    ]


def scan_clause(
    clause_text: str,
    rule_states: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """对单条合同条款执行规则扫描，返回命中的风险列表。"""
    findings, _ = scan_clause_with_snapshot(clause_text, rule_states)
    return findings


def scan_clause_with_snapshot(
    clause_text: str,
    rule_states: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """执行规则扫描，同时返回本次消费的规则快照。

    返回 (命中列表, 规则快照)。快照里每条规则都带有启停凭据、生效决定
    和决定版本，随扫描报告一起保存，报告因此可以自证「这次命中是不是
    按当时有效的规则扫出来的」。
    """
    by_key = {rule["id"]: rule for rule in RULES}
    if rule_states is None:
        rule_states = get_enabled_rule_states()

    snapshot: list[dict[str, Any]] = []
    active: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for state in rule_states:
        rule = by_key.get(state.get("rule_key"))
        if rule is None:
            continue
        snapshot.append({
            "rule_id": rule["id"],
            "rule_name": rule["name"],
            "decision": "已启用" if state.get("enabled") else "已停用",
            "status": state.get("status"),
            "revision": state.get("revision"),
            "credential": state.get("credential"),
            "decided_at": state.get("decided_at"),
        })
        if state.get("enabled") and not state.get("pending"):
            active.append((rule, state))

    findings: list[dict[str, Any]] = []
    for rule, state in active:
        matched_keywords: list[str] = []
        matched_patterns: list[str] = []
        matched_excerpts: list[str] = []

        # 关键词匹配
        for kw in rule["keywords"]:
            if kw in clause_text:
                matched_keywords.append(kw)
                # 提取关键词附近的上下文片段
                idx = clause_text.find(kw)
                start = max(0, idx - 15)
                end = min(len(clause_text), idx + len(kw) + 15)
                excerpt = clause_text[start:end].strip()
                if start > 0:
                    excerpt = "..." + excerpt
                if end < len(clause_text):
                    excerpt = excerpt + "..."
                matched_excerpts.append(excerpt)

        # 正则模式匹配
        for pattern in rule["patterns"]:
            for match in re.finditer(pattern, clause_text):
                matched_patterns.append(pattern)
                if match.group() not in matched_excerpts:
                    matched_excerpts.append(match.group())

        if matched_keywords or matched_patterns:
            # 判断命中程度：没有正则命中但有3个以上关键词命中才升级
            hit_level = "pattern_match" if matched_patterns else "keyword_match"
            findings.append({
                "rule_id": rule["id"],
                "rule_name": rule["name"],
                "risk_level": rule["risk_level"],
                "risk_category": rule["category"],
                "matched_keywords": matched_keywords,
                "matched_patterns": matched_patterns,
                "matched_excerpts": matched_excerpts[:3],
                "suggestion": rule["suggestion"],
                "resolution": rule["resolution"],
                "hit_level": hit_level,
                # 命中项同样带上消费到的凭据，交接风险时可直接核对。
                "rule_status": state.get("status"),
                "rule_revision": state.get("revision"),
                "rule_credential": state.get("credential"),
            })

    return findings, snapshot



def calculate_overall_risk(
    findings: list[dict[str, Any]],
) -> dict[str, Any]:
    """根据扫描发现计算合同整体风险等级和统计。"""
    if not findings:
        return {
            "overall_risk": "无风险",
            "risk_score": 0,
            "high_count": 0,
            "medium_count": 0,
            "low_count": 0,
            "by_category": {},
        }

    high_count = sum(1 for f in findings if f["risk_level"] == "高风险")
    medium_count = sum(1 for f in findings if f["risk_level"] == "中风险")
    low_count = sum(1 for f in findings if f["risk_level"] == "低风险")

    # 按类别汇总
    by_category: dict[str, int] = {}
    for f in findings:
        cat = f["risk_category"]
        by_category[cat] = by_category.get(cat, 0) + 1

    risk_score = (
        high_count * RISK_WEIGHTS["高风险"]
        + medium_count * RISK_WEIGHTS["中风险"]
        + low_count * RISK_WEIGHTS["低风险"]
    )

    if risk_score >= 6:
        overall_risk = "高风险"
    elif risk_score >= 3:
        overall_risk = "中风险"
    else:
        overall_risk = "低风险"

    return {
        "overall_risk": overall_risk,
        "risk_score": risk_score,
        "high_count": high_count,
        "medium_count": medium_count,
        "low_count": low_count,
        "by_category": by_category,
    }


SAMPLE_CONTRACT_CLAUSES: list[dict[str, str]] = [
    {
        "title": "第1条 违约责任",
        "content": "任何一方违反本合同约定，应向对方支付违约金，违约金金额为合同总额的50%。因违约给对方造成损失的，违约方应赔偿全部损失，包括但不限于直接损失、间接损失和预期利益损失。",
    },
    {
        "title": "第2条 知识产权",
        "content": "合同履行过程中产生的所有技术成果、文档、软件代码等知识产权归属尚未明确约定，双方应在后续协商确定知识产权的分配方式。",
    },
    {
        "title": "第3条 保密义务",
        "content": "甲乙双方应对合同内容及履行过程中知悉的对方一切商业秘密承担无限期保密义务，保密信息包括对方所有的商业、技术、财务等一切信息。",
    },
    {
        "title": "第4条 争议解决",
        "content": "因本合同产生的任何争议，双方应友好协商解决；协商不成的，任何一方均有权直接向对方住所地有管辖权的人民法院提起诉讼，诉讼费用由败诉方承担。",
    },
    {
        "title": "第5条 付款方式",
        "content": "合同价款支付方式待双方协商后另行约定，付款条件和验收标准亦未在合同中明确。",
    },
    {
        "title": "第6条 合同解除",
        "content": "甲方有权根据自身业务需要随时单方解除本合同，无需说明理由，且不承担任何违约责任。",
    },
    {
        "title": "第7条 担保条款",
        "content": "本合同未要求乙方提供任何形式的履约担保或保证，双方基于信任建立合作关系。",
    },
    {
        "title": "第8条 赔偿范围",
        "content": "因乙方违约导致甲方损失的赔偿范围在本合同中未作明确规定，双方同意按实际发生的损失计算。",
    },
]