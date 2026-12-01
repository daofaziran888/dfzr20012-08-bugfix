"""规则启停持久化与扫描凭据的回归测试。

覆盖题目要求的关键路径：
- 停用后当场扫描不报、重启后规则页仍停用且扫描仍不报；
- 同一规则的别名/导入重复行共享一个决定，不出现相互矛盾；
- 停用前的历史报告仍可复核原命中，不因停用被当作删除；
- 扫描报告与风险交接携带实际消费的规则启停凭据；
- 扫描中途重启后恢复原扫描，不切轮次、不重复写风险。
"""
from __future__ import annotations

import importlib
import os

import pytest

os.environ["WORKBENCH_DB"] = "runtime/test_workbench.sqlite3"

pytestmark = pytest.mark.usefixtures("clean_db")

SINGLE_PARTY_CLAUSE = "甲方有权根据自身业务需要随时单方解除本合同，无需说明理由。"
MULTI_RISK_CLAUSE = "违约金超过合同总额百分之五十。甲方有权随时单方解除本合同。"


def _restart():
    """模拟服务重启：丢弃全部进程内模块状态，只保留数据库。"""
    for key in list(importlib.sys.modules):
        if key.startswith("app.") or key == "app":
            del importlib.sys.modules[key]


def _scan(contract, clause, **kwargs):
    from app.services.clause_scanner import ClauseScannerService

    return ClauseScannerService().scan_contract(contract, clause, **kwargs)


def _single_party_findings(result):
    return [f for f in result["findings"] if f["rule_id"] == "R008"]


def test_disable_takes_effect_immediately_and_after_restart():
    from app.services.rule_set import RuleSetService

    before = _scan("停用前合同", SINGLE_PARTY_CLAUSE)
    assert _single_party_findings(before), "停用前应命中单方解约规则"

    assert RuleSetService().toggle_rule(5, False)["status"] == "草稿"
    assert not _single_party_findings(_scan("停用后合同", SINGLE_PARTY_CLAUSE))

    _restart()
    from app.services.rule_set import RuleSetService as RestartedRuleSet
    from app.store import store as restarted_store

    row = restarted_store.find("rule_set", 5)
    assert row["status"] == "草稿", "重启后规则页面应仍显示停用"
    assert "单方解约权不平衡" not in RestartedRuleSet().get_enabled_rule_names()
    assert not _single_party_findings(_scan("重启后合同", SINGLE_PARTY_CLAUSE))


def test_disable_is_not_overwritten_by_startup_seed():
    """停用 -> 重启 -> 规则页与扫描报告必须一致，不能被种子重置回启用。"""
    from app.services.rule_set import RuleSetService

    RuleSetService().toggle_rule(5, False)
    _restart()
    from app.store import store as restarted_store

    report = _scan("重启一致性合同", SINGLE_PARTY_CLAUSE)
    assert not _single_party_findings(report)
    enabled = restarted_store.enabled_rule_names()
    assert "单方解约权不平衡" not in enabled


def test_duplicate_legacy_rows_share_one_decision():
    from app.services.rule_set import RuleSetService
    from app.store import store

    # 模拟另一份同编号的旧规则行（历史导入遗留），初始状态与主行矛盾。
    with store.edit("rule_set"):
        rows = store.rows("rule_set")
        rows.append({
            **rows[4], "id": 99, "status": "已确认",
            "备注说明": "风险等级：高风险，引擎规则ID：R008",
        })

    service = RuleSetService()
    # 通过重复行停用，主行也必须同步为停用。
    service.toggle_rule(99, False)
    effective = {r["id"]: r for r in store.effective_rule_rows()}
    assert effective[5]["status"] == "草稿"
    assert effective[99]["status"] == "草稿"
    assert effective[5]["规则凭据"] == effective[99]["规则凭据"]
    assert not _single_party_findings(_scan("重复行停用合同", SINGLE_PARTY_CLAUSE))

    # 重新导入内置规则也不得为同一规则制造相反决定。
    service.import_builtin_rules()
    r008_rows = [
        r for r in store.effective_rule_rows()
        if r.get("生效版本") == "vR008"
    ]
    assert len(r008_rows) >= 3
    assert {r["status"] for r in r008_rows} == {"草稿"}
    assert len({r["规则凭据"] for r in r008_rows}) == 1

    _restart()
    from app.store import store as restarted_store

    again = [r for r in restarted_store.effective_rule_rows() if r.get("生效版本") == "vR008"]
    assert {r["status"] for r in again} == {"草稿"}


def test_historical_report_survives_disable_and_restart():
    from app.services.clause_scanner import ClauseScannerService

    pre = _scan("历史报告合同", SINGLE_PARTY_CLAUSE)
    pre_cred = {f["rule_id"]: f["rule_credential"] for f in pre["findings"]}
    assert "R008" in pre_cred

    from app.services.rule_set import RuleSetService

    RuleSetService().toggle_rule(5, False)
    _restart()
    from app.services.clause_scanner import ClauseScannerService as RestartedScanner

    restored = RestartedScanner().get_scan_rule_credential(pre["scan_id"])
    assert restored is not None, "停用不得删除旧报告"
    assert "R008" in {f["rule_id"] for f in restored["findings"]}
    historical = {c["rule_id"]: c["credential"] for c in restored["credentials"]}
    assert historical["R008"] == pre_cred["R008"]
    assert any(
        c["rule_id"] == "R008" and c["decision"] == "已启用"
        for c in restored["credentials"]
    )


def test_scan_report_and_risk_carry_rule_credential():
    from app.services.risk_entry import RiskEntryService
    from app.store import store

    result = _scan("凭据合同", SINGLE_PARTY_CLAUSE)
    report = store.find("clause_scanner", result["scan_id"])
    credentials = {c["rule_id"]: c for c in report["_rule_credentials"]}
    assert "R008" in credentials
    assert credentials["R008"]["decision"] == "已启用"
    assert credentials["R008"]["credential"].startswith("CRED-R008-")

    risks = RiskEntryService().query_by_contract("凭据合同")
    single = next(r for r in risks if r["_rule_id"] == "R008")
    assert single["_rule_credential"] == credentials["R008"]["credential"]
    provenance = RiskEntryService().get_scan_provenance(single["id"])
    assert provenance["scan_id"] == result["scan_id"]
    assert provenance["rule_status"] == "已确认"

    # 登记风险生成修正建议时，凭据继续随行交接。
    RiskEntryService().run_action(single["id"], "登记风险")
    repl = [
        r for r in store.rows("replacement")
        if r.get("_risk_id") == single["id"]
    ][0]
    assert repl["_rule_credential"] == credentials["R008"]["credential"]
    assert repl["_scan_id"] == result["scan_id"]


def test_inflight_scan_restored_after_restart_without_switching_rounds():
    """扫描在停用回执前进入应用、完成前重启：恢复原扫描，不按新规则重扫。"""
    from app.services.clause_scanner import ClauseScannerService
    from app.services.risk_entry import RiskEntryService
    from app.services.rule_set import RuleSetService
    from app.store import store

    # 第一笔扫描进入应用时规则仍启用，并已捕获当时消费的规则快照。
    from app.services.rule_engine import get_enabled_rule_states

    captured = get_enabled_rule_states()
    assert any(s["rule_key"] == "R008" for s in captured)

    # 法务停用单方解约规则，回执成功。
    RuleSetService().toggle_rule(5, False)

    # 进程在扫描落盘前重启。
    _restart()
    from app.services.clause_scanner import ClauseScannerService as RestartedScanner
    from app.services.risk_entry import RiskEntryService as RestartedRisk

    restarted = RestartedScanner()
    restored = restarted.restore_scan("中途重启合同", MULTI_RISK_CLAUSE, captured)
    assert restored["restored"] is False
    first_round = {f["rule_id"] for f in restored["findings"]}
    assert "R008" in first_round, "恢复的扫描应保持进入时的规则快照"

    # 恢复后另提交一笔同条款：按停用后的规则，不得再报单方解约。
    second = _scan("中途重启合同-第二笔", MULTI_RISK_CLAUSE)
    second_round = {f["rule_id"] for f in second["findings"]}
    assert "R008" not in second_round

    # 第一笔的风险可以登记，且携带的凭据证明它属于停用前的有效扫描。
    first_risks = [
        r for r in RestartedRisk().query_by_contract("中途重启合同")
        if r["_rule_id"] == "R008"
    ]
    assert len(first_risks) == 1
    assert first_risks[0]["_rule_credential"].startswith("CRED-R008-")
    updated, message = RestartedRisk().run_action(first_risks[0]["id"], "登记风险")
    assert updated is not None, message

    # 第二笔同名合同的风险里不应出现 R008。
    for risk in RestartedRisk().query_by_contract("中途重启合同-第二笔"):
        assert risk["_rule_id"] != "R008"


def test_restoring_completed_scan_is_idempotent():
    from app.services.clause_scanner import ClauseScannerService

    first = _scan("重复恢复合同", MULTI_RISK_CLAUSE)
    reports_before = len(
        [r for r in __import__("app.store", fromlist=["store"]).store.rows("clause_scanner")]
    )
    again = ClauseScannerService().restore_scan("重复恢复合同", MULTI_RISK_CLAUSE)
    assert again["restored"] is True
    assert again["scan_id"] == first["scan_id"]
    from app.store import store

    assert len(store.rows("clause_scanner")) == reports_before


def test_stale_revision_cannot_override_concurrent_disable():
    """两位法务并发：停用已提交后，基于旧版本的启用操作必须被拒绝。"""
    from app.services.rule_set import RuleSetService

    service = RuleSetService()
    service.toggle_rule(5, False)
    current = next(
        r for r in __import__("app.store", fromlist=["store"]).store.rule_states()
        if r["rule_key"] == "R008"
    )
    with pytest.raises(RuntimeError):
        service.toggle_rule(5, True, expected_revision=current["revision"] - 1)
    assert not _single_party_findings(_scan("并发停用合同", SINGLE_PARTY_CLAUSE))


def test_scan_during_concurrent_disable_sees_one_of_two_rounds():
    """一位法务扫描、另一位法务停用：每笔扫描要么看到停用前，要么看到停用后。"""
    import threading
    import time

    from app.services.rule_set import RuleSetService

    errors: list[BaseException] = []
    observed: list[tuple[str, str | None]] = []
    stop = threading.Event()

    def scanner():
        try:
            while not stop.is_set():
                result = _scan("并发扫描合同", SINGLE_PARTY_CLAUSE)
                hit = _single_party_findings(result)
                observed.append((
                    "hit" if hit else "miss",
                    hit[0]["rule_credential"] if hit else None,
                ))
                time.sleep(0.002)
        except BaseException as error:  # pragma: no cover - surfaced below
            errors.append(error)

    worker = threading.Thread(target=scanner)
    worker.start()
    time.sleep(0.02)
    RuleSetService().toggle_rule(5, False)
    time.sleep(0.03)
    stop.set()
    worker.join()

    assert not errors, errors
    # 停用提交之后不能再出现命中；停用之前的命中必须带旧一轮的凭据。
    after = [entry for entry in observed if entry[0] == "hit"]
    assert after, "停用前应至少有一笔命中"
    assert all(entry[1] and entry[1].startswith("CRED-R008-r1-") for entry in after)
    assert observed[-1][0] == "miss"

    _restart()
    from app.store import store as restarted_store

    assert not _single_party_findings(_scan("并发扫描重启后", SINGLE_PARTY_CLAUSE))
    row = restarted_store.find("rule_set", 5)
    assert row["status"] == "草稿"
