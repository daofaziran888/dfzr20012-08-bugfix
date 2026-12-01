"""Durable module records; a write transaction holds its snapshot through validation."""

from contextlib import closing, contextmanager
from contextvars import ContextVar
import json
import os
from pathlib import Path
import sqlite3

from app.rule_defs import apply_state_to_rows, derive_state_records
from app.seed import SEED_ROWS

# 规则启停状态是独立持久化的记录，不能混在 rule_set 展示行里：
# rule_set 允许存在同编号的旧行/导入行，若把启停写在行上，重启后
# 扫描读到的启用集合与规则页面显示的决定会不一致。
RULE_STATE_MODULE = "rule_state"


class Store:
    def __init__(self):
        self.path = Path(os.environ.get("WORKBENCH_DB", "runtime/workbench.sqlite3"))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.active = ContextVar("workbench_transaction", default=None)
        with closing(self.connect()) as db, db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS modules (name TEXT PRIMARY KEY, records TEXT NOT NULL)"
            )
            # 升级旧库时，rule_state 必须从已持久化的 rule_set 行推导，
            # 否则会把用户此前的停用决定按种子数据重置成「全部启用」。
            if not db.execute(
                "SELECT 1 FROM modules WHERE name=?", (RULE_STATE_MODULE,)
            ).fetchone():
                persisted_rules = self.read(db, "rule_set")
                if not persisted_rules:
                    persisted_rules = SEED_ROWS.get("rule_set", [])
                db.execute(
                    "INSERT INTO modules VALUES (?,?)",
                    (
                        RULE_STATE_MODULE,
                        json.dumps(derive_state_records(persisted_rules), ensure_ascii=False),
                    ),
                )
            db.executemany(
                "INSERT OR IGNORE INTO modules VALUES (?,?)",
                [
                    (name, json.dumps(rows, ensure_ascii=False))
                    for name, rows in SEED_ROWS.items()
                ],
            )

    def connect(self):
        return sqlite3.connect(self.path, timeout=10)

    @contextmanager
    def edit(self, *modules):
        """同一事务内编辑一个或多个模块。

        扫描报告与它派生出的风险记录必须一起落盘：服务在扫描中途重启时，
        要么两者都在、要么两者都不在，不会留下有报告无风险或反之的半成品。
        """
        names = modules if len(modules) > 1 else (modules[0],)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = {name: self.read(db, name) for name in names}
            token = self.active.set((db, records))
            try:
                yield records[names[0]] if len(names) == 1 else records
                for name in names:
                    self._replace(db, name, records[name])
            finally:
                self.active.reset(token)

    @staticmethod
    def _replace(db, module, records):
        db.execute(
            "UPDATE modules SET records=? WHERE name=?",
            (json.dumps(records, ensure_ascii=False), module),
        )

    @staticmethod
    def read(db, module):
        row = db.execute(
            "SELECT records FROM modules WHERE name=?", (module,)
        ).fetchone()
        return json.loads(row[0]) if row else []

    def module_names(self):
        return sorted(SEED_ROWS)

    def rows(self, module):
        active = self.active.get()
        if active:
            db, records = active
            if module in records:
                return records[module]
            return self.read(db, module)
        with closing(self.connect()) as db:
            return self.read(db, module)

    def find(self, module, entry_id):
        return next((row for row in self.rows(module) if row["id"] == entry_id), None)

    # ------------------------- 规则启停状态 -------------------------
    def rule_states(self) -> list[dict]:
        """当前已持久化的规则启停状态（含每次决定的凭据）。"""
        return self.rows(RULE_STATE_MODULE)

    def effective_rule_rows(self) -> list[dict]:
        """规则页面展示用的行：历史字段原样保留，启停决定统一成状态记录。"""
        rows = [dict(row) for row in self.rows("rule_set")]
        apply_state_to_rows(rows, self.rule_states())
        return rows

    def enabled_rule_names(self) -> list[str]:
        return [
            record["rule_name"]
            for record in self.rule_states()
            if record.get("enabled") and not record.get("pending")
        ]

    @contextmanager
    def rule_decision(self, rule_key: str, expected_revision: int):
        """以比较并交换的方式提交一次启停决定。

        扫描线程可能在切换期间读到旧凭据；只有状态记录的 revision 仍是
        决定所依据的版本时才落盘（yield 出可修改的状态记录），否则抛错让
        调用方刷新后重试，避免两次并发决定互相覆盖。

        状态记录与 rule_set 展示行在同一事务里写出：回执返回后，刷新
        规则页看到的生效决定必然与新扫描报告一致，中途重启也不会有
        一半旧、一半新的窗口。
        """
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            records = self.read(db, RULE_STATE_MODULE)
            rule_rows = self.read(db, "rule_set")
            token = self.active.set(
                (db, {RULE_STATE_MODULE: records, "rule_set": rule_rows})
            )
            target = next(
                (record for record in records if record.get("rule_key") == rule_key), None
            )
            try:
                if target is None:
                    raise KeyError(f"规则 {rule_key} 的启停状态不存在")
                if int(target.get("revision", 0)) != expected_revision:
                    raise RuntimeError(
                        f"规则 {rule_key} 的启停状态已被其他操作更新，请刷新后重试"
                    )
                yield target
                apply_state_to_rows(rule_rows, records)
                self._replace(db, RULE_STATE_MODULE, records)
                self._replace(db, "rule_set", rule_rows)
            finally:
                self.active.reset(token)

    def overview(self):
        with closing(self.connect()) as db:
            modules = []
            for key, encoded in db.execute(
                "SELECT name, records FROM modules ORDER BY name"
            ):
                if key == RULE_STATE_MODULE:
                    # 内部状态表不进入运营概览的 18 个业务模块看板。
                    continue
                rows = json.loads(encoded)
                modules.append(
                    dict(
                        name=key,
                        created=len(rows),
                        pending=sum(bool(r.get("pending")) for r in rows),
                        abnormal=sum(bool(r.get("abnormal")) for r in rows),
                    )
                )
        cards = [{"label": "业务模块", "value": len(modules)}]
        for field, label in [
            ("created", "记录总数"),
            ("pending", "待处理"),
            ("abnormal", "异常量"),
        ]:
            cards.append({"label": label, "value": sum(row[field] for row in modules)})
        return {"cards": cards, "modules": modules}


store = Store()
