import calendar
import json
import re
import sqlite3
import unittest
from datetime import date, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from app.services.orchestrator import admin_tool_orchestrator as admin
from app.services.orchestrator.billing_queries import overdue_rent, unpaid_charges


class AdminBillingDeadlinesTest(unittest.TestCase):
    def setUp(self):
        db = self.db = sqlite3.connect(":memory:")
        self.addCleanup(db.close)
        db.row_factory = sqlite3.Row

        # Execute the actual reporting queries with the calendar functions used by MySQL.
        def last_day(value):
            day = date.fromisoformat(value)
            return day.replace(day=calendar.monthrange(day.year, day.month)[1]).isoformat()

        db.create_function("LAST_DAY", 1, last_day)
        db.create_function("DAY", 1, lambda v: date.fromisoformat(v).day)
        db.create_function("ADDDATE", 2, lambda v, n: (date.fromisoformat(v) + timedelta(days=n)).isoformat())
        db.create_function("DATEDIFF", 2, lambda a, b: (date.fromisoformat(a) - date.fromisoformat(b)).days)
        db.create_function("LEAST", 2, min)
        db.create_function("CONCAT", 2, lambda a, b: a + b)
        db.create_function("REGEXP", 2, lambda pattern, v: bool(re.fullmatch(pattern, v)))
        db.executescript("""
            CREATE TABLE users(user_id, user_nm);
            CREATE TABLE building(building_id, building_nm);
            CREATE TABLE rooms(room_id, building_id, room_no);
            CREATE TABLE contract(contract_id, user_id, room_id, contract_start, contract_end,
                                  payment_day, rent_type, contract_st);
            CREATE TABLE monthly_charge(charge_id INTEGER PRIMARY KEY, contract_id, billing_dt,
                                        price, charge_st, charge_type, payment_id);
            INSERT INTO users VALUES ('owner', '입주자');
            INSERT INTO building VALUES (1, '가온'), (2, '누리');
            INSERT INTO rooms VALUES (1, 1, 101), (2, 2, 202);
        """)
        db.executemany("""
            INSERT INTO contract VALUES (?, 'owner', ?, '2040-01-01', '2041-12-31', ?, ?, ?)
        """, [
            (1, 1, 31, 'monthly_rent', 'active'), (2, 2, 1, 'monthly_rent', 'active'),
            (3, 1, 1, 'monthly_rent', 'active'), (4, 1, 1, 'monthly_rent', 'active'),
            (5, 1, 1, 'monthly_rent', 'cancelled'), (6, 1, 1, 'stay', 'active'),
            (7, 1, 1, 'monthly_rent', 'approved'), (8, 1, 1, 'monthly_rent', 'active'),
        ])
        db.executescript("""
            INSERT INTO monthly_charge(contract_id, billing_dt, price, charge_st, charge_type) VALUES
              (1,'2040-02',70000,'unpaid','rent'), (1,'2040-01',11000,'unpaid','rent'),
              (2,'2040-02',29000,'overdue','rent'), (2,'2040-02',600,'unpaid','manage_fee'),
              (3,'2040-02',1200,'paid','rent'), (5,'2040-02',400,'unpaid','rent'),
              (6,'2040-02',500,'unpaid','rent'), (7,'2040-02',400,'unpaid','rent'),
              (7,'2040-02',400,'unpaid','rent'), (8,'2040-02',0,'unpaid','rent');
        """)

    def rows(self, sql):
        return [dict(row) for row in self.db.execute(sql)]

    def test_only_real_late_rent_contributes_to_the_anomaly_score(self):
        self.assertEqual(self.rows(overdue_rent(date(2040, 2, 1))), [])
        rows = self.rows(overdue_rent(date(2040, 2, 29)))
        self.assertEqual([(r['contract_id'], r['due_date'], r['days_overdue']) for r in rows],
                         [(2, '2040-02-01', 28)])
        self.db.execute("UPDATE monthly_charge SET payment_id=1 WHERE contract_id=2")
        self.assertEqual(self.rows(overdue_rent(date(2040, 2, 29))), [])

    def test_open_fees_and_rent_use_their_own_due_rules(self):
        def amounts(day, monthly):
            rows = self.rows(unpaid_charges(day, month_only=monthly))
            return [(row['room_no'], row['unpaid_count'], row['total_unpaid']) for row in rows]

        self.assertEqual(amounts(date(2040, 2, 28), True), [(202, 1, 29600)])
        self.assertEqual(amounts(date(2040, 2, 28), False), [(202, 1, 29600), (101, 1, 11000)])
        self.assertEqual(amounts(date(2040, 2, 29), False), [(101, 2, 81000), (202, 1, 29600)])
        self.db.execute("UPDATE contract SET contract_end='2040-02-28' WHERE contract_id=1")
        self.assertEqual(amounts(date(2040, 2, 29), True), [(202, 1, 29600)])

    def test_legacy_rent_types_observe_due_dates_and_mixed_duplicates(self):
        today = date(2040, 2, 28)
        for kind in (" ReNt ", "  MONTHLY_rent ", " CHaRGe  "):
            with self.subTest(kind=kind):
                # The 31st is still in the future for 101, while 202 is overdue.
                self.db.execute(
                    "UPDATE monthly_charge SET charge_type=? WHERE contract_id IN (1,2,6) AND charge_type <> 'manage_fee'",
                    (kind,),
                )
                rows = self.rows(unpaid_charges(today, month_only=True))
                self.assertEqual([(r["room_no"], r["total_unpaid"]) for r in rows], [(202, 29600)])
                self.assertEqual([r["contract_id"] for r in self.rows(overdue_rent(today))], [2])

        # Both directions must exclude the open row even when its duplicate was paid.
        self.db.executescript("""
            INSERT INTO monthly_charge(contract_id, billing_dt, price, charge_st, charge_type) VALUES
              (2,'2040-02',29000,'paid','rent'), (3,'2040-02',1200,'unpaid',' monthly_Rent '),
              (4,'2040-02',900,'unpaid','rent'), (4,'2040-02',900,'paid',' CHARGE ');
        """)
        for monthly in (True, False):
            rows = self.rows(unpaid_charges(today, month_only=monthly))
            self.assertEqual([(r["room_no"], r["total_unpaid"]) for r in rows],
                             [(202, 600)] if monthly else [(101, 11000), (202, 600)])
        self.assertEqual(self.rows(overdue_rent(today)), [])

    def test_monthly_filter_uses_seoul_date_and_limits_the_requested_building(self):
        def execute(tool_name, tool_args, user_id):
            self.assertEqual((tool_name, user_id), ("query_database_admin", "admin"))
            return {"success": True, "data": self.rows(tool_args["sql"])}

        args = {"metric": "unpaid_charges", "period": "month", "building_id": 1}
        with patch.object(admin, "execute_tool", side_effect=execute), patch.object(admin, "datetime") as clock:
            clock.now.return_value.date.return_value = date(2040, 2, 29)
            result = json.loads(admin._handle_admin_stats(args, "admin", "test")["content"])
            clock.now.assert_called_once_with(ZoneInfo("Asia/Seoul"))
        self.assertEqual([r['room_no'] for r in result['data']], [101])
        self.assertIn("70,000원", admin._format_admin_stats_answer(args, result))

    def test_anomaly_summary_names_only_the_charge_past_its_deadline(self):
        def execute(tool_name, args, user_id):
            rows = self.rows(args["sql"]) if "days_overdue" in args["sql"] else []
            return {"success": True, "data": rows}

        with patch.object(admin, "execute_tool", side_effect=execute), patch.object(admin, "datetime") as clock:
            clock.now.return_value.date.return_value = date(2040, 2, 29)
            answer = admin._run_contract_anomaly_check("admin")
        self.assertEqual(answer.metadata["counts"]["overdue"], 1)
        self.assertIn("202호", answer.answer)
        self.assertIn("2040-02-01 | 28일", answer.answer)
        self.assertNotIn("101호", answer.answer)

    def test_failed_lookup_is_never_reported_as_zero_overdue_contracts(self):
        with patch.object(admin, "execute_tool", return_value={"success": False}):
            answer = admin._run_contract_anomaly_check("admin")
        self.assertIn("조회하지 못해", answer.answer)
        self.assertEqual(answer.confidence, 0.0)
