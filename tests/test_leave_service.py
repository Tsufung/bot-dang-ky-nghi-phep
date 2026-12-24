from __future__ import annotations

import os
import tempfile
import unittest
from datetime import date

from src.holidays_vn import parse_user_date
from src.leave_service import LeaveService


class TestLeaveService(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self._tmp.name, "test_leave.db")
        self.svc = LeaveService(db_path=self.db_path, max_slots_restricted=2)
        self.ref_today = date(2026, 12, 14)  # Monday

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_friday_allows_max_two_slots(self) -> None:
        fri = date(2026, 12, 18)  # Friday
        r1 = self.svc.register_leave(fri, 101, "Kỹ thuật A", reason="Về quê", today_override=self.ref_today)
        r2 = self.svc.register_leave(fri, 102, "Kỹ thuật B", reason="Việc gia đình", today_override=self.ref_today)
        r3 = self.svc.register_leave(fri, 103, "Kỹ thuật C", today_override=self.ref_today)

        self.assertTrue(r1.ok)
        self.assertTrue(r2.ok)
        self.assertFalse(r3.ok)
        self.assertIn("ĐÃ ĐỦ SUẤT NGHỈ (2/2)", r3.message)
        self.assertIn("Kỹ thuật A", r3.message)
        self.assertIn("Kỹ thuật B", r3.message)

    def test_monday_allows_max_two_slots_and_cancel_frees_slot(self) -> None:
        mon = date(2026, 12, 21)  # Monday
        self.assertTrue(self.svc.register_leave(mon, 201, "An", today_override=self.ref_today).ok)
        self.assertTrue(self.svc.register_leave(mon, 202, "Bình", today_override=self.ref_today).ok)
        self.assertFalse(self.svc.register_leave(mon, 203, "Cường", today_override=self.ref_today).ok)

        # An cancels -> slot frees up for Cường!
        cancel = self.svc.cancel_leave_by_user(mon, 201, today_override=self.ref_today)
        self.assertTrue(cancel.ok)
        r3 = self.svc.register_leave(mon, 203, "Cường", today_override=self.ref_today)
        self.assertTrue(r3.ok)
        st = self.svc.get_day_status(mon)
        self.assertEqual(st.used_slots, 2)
        self.assertTrue(st.is_full)

    def test_fixed_and_custom_holidays_enforce_max_two_slots(self) -> None:
        # 02/09/2027 is Thursday (not Mon/Fri) but is National Day holiday!
        nat_day = date(2027, 9, 2)
        self.assertTrue(self.svc.register_leave(nat_day, 1, "Minh", today_override=self.ref_today).ok)
        self.assertTrue(self.svc.register_leave(nat_day, 2, "Nam", today_override=self.ref_today).ok)
        r3 = self.svc.register_leave(nat_day, 3, "Lan", today_override=self.ref_today)
        self.assertFalse(r3.ok)
        self.assertIn("Ngày lễ", r3.message)

        # Custom holiday added by Leader on a Wednesday (2027-01-27)
        wed_tet = date(2027, 1, 27)
        self.assertFalse(self.svc.get_day_status(wed_tet).is_restricted)
        self.svc.add_custom_holiday(wed_tet, "Nghỉ Tết Âm Lịch", added_by=999)
        self.assertTrue(self.svc.get_day_status(wed_tet).is_restricted)
        self.assertTrue(self.svc.register_leave(wed_tet, 1, "Minh", today_override=self.ref_today).ok)
        self.assertTrue(self.svc.register_leave(wed_tet, 2, "Nam", today_override=self.ref_today).ok)
        self.assertFalse(self.svc.register_leave(wed_tet, 3, "Lan", today_override=self.ref_today).ok)

    def test_regular_midweek_day_has_no_two_slot_cap(self) -> None:
        thu = date(2026, 12, 17)  # Thursday (+3 days ahead), non-holiday
        for uid in (1, 2, 3, 4):
            res = self.svc.register_leave(thu, uid, f"KT {uid}", today_override=self.ref_today)
            self.assertTrue(res.ok)
        st = self.svc.get_day_status(thu)
        self.assertFalse(st.is_restricted)
        self.assertEqual(st.used_slots, 4)

    def test_min_three_days_advance_registration_enforced(self) -> None:
        # ref_today = 2026-12-14 (Monday):
        # - Same-day Monday (restricted, +0 days) MUST be rejected!
        res_mon = self.svc.register_leave(self.ref_today, 601, "Huy", today_override=self.ref_today)
        self.assertFalse(res_mon.ok)
        self.assertIn("ít nhất <b>3 ngày</b>", res_mon.message)

        # - Tuesday (+1) and Wednesday (+2) are regular midweek days -> MUST be allowed without 3-day rule!
        tue = date(2026, 12, 15)
        wed = date(2026, 12, 16)
        self.assertTrue(self.svc.register_leave(tue, 601, "Huy", today_override=self.ref_today).ok)
        self.assertTrue(self.svc.register_leave(wed, 601, "Huy", today_override=self.ref_today).ok)

        # - Friday 2026-12-18 when ref_today is Wed 2026-12-16 (+2 days) -> restricted -> MUST be rejected!
        fri = date(2026, 12, 18)
        res_fri_late = self.svc.register_leave(fri, 602, "Lan", today_override=wed)
        self.assertFalse(res_fri_late.ok)
        self.assertIn("ít nhất <b>3 ngày</b>", res_fri_late.message)

        # - Multi-day Thu 17/12 + Fri 18/12 when ref_today is Wed 16/12 -> Fri is +2 days -> MUST be rejected!
        res_range_late = self.svc.register_leave_range(date(2026, 12, 17), 2, 602, "Lan", today_override=wed)
        self.assertFalse(res_range_late.ok)
        ok_sel, err_sel = self.svc.validate_leave_selection(date(2026, 12, 17), 2, 602, today_override=wed)
        self.assertFalse(ok_sel)
        self.assertIn("3 ngày", err_sel)

        # - Friday 2026-12-18 when ref_today is Tue 2026-12-15 (+3 days) -> MUST be accepted!
        res_fri_ok = self.svc.register_leave(fri, 602, "Lan", today_override=tue)
        self.assertTrue(res_fri_ok.ok)

    def test_member_id_identity_and_official_name_binding(self) -> None:
        fri = date(2026, 12, 18)
        self.svc.sync_member(777, "FakeName", "user777")
        self.svc.set_member_official_name(777, "Nguyễn Văn Chính Chủ")
        # Even if Telegram display name changes, registration binds permanent user_id + official name!
        res = self.svc.register_leave(fri, 777, "Đổi Tên Mạo Danh", username="user777", today_override=self.ref_today)
        self.assertTrue(res.ok)
        self.assertIn("Nguyễn Văn Chính Chủ", res.message)
        self.assertNotIn("777", res.message)
        st = self.svc.get_day_status(fri)
        self.assertEqual(st.booked[0].user_id, 777)
        self.assertEqual(st.booked[0].full_name, "Nguyễn Văn Chính Chủ")

    def test_leader_approval_and_rejection_frees_slot(self) -> None:
        fri = date(2026, 12, 18)
        r1 = self.svc.register_leave(fri, 101, "Kỹ thuật A", today_override=self.ref_today)
        r2 = self.svc.register_leave(fri, 102, "Kỹ thuật B", today_override=self.ref_today)
        self.assertTrue(r1.ok and r2.ok)
        self.assertEqual(r1.record.status, "PENDING")
        # Both slots currently occupied -> 3rd blocked
        self.assertFalse(self.svc.register_leave(fri, 103, "Kỹ thuật C", today_override=self.ref_today).ok)

        # Leader approves r1 and rejects r2 -> slot frees up for r3!
        app_res = self.svc.review_leave(r1.record_id, approve=True, reviewer_id=900, reviewer_name="Leader Tú")
        self.assertTrue(app_res.ok)
        self.assertEqual(app_res.record.status, "APPROVED")

        rej_res = self.svc.review_leave(r2.record_id, approve=False, reviewer_id=900, reviewer_name="Leader Tú")
        self.assertTrue(rej_res.ok)
        self.assertEqual(rej_res.record.status, "REJECTED")

        # Now Kỹ thuật C can take the freed slot!
        r3 = self.svc.register_leave(fri, 103, "Kỹ thuật C", today_override=self.ref_today)
        self.assertTrue(r3.ok)

    def test_rbac_roles_and_interaction_logs(self) -> None:
        self.svc.log_interaction(500, "Kỹ thuật X", "ktx", -100123, "supergroup", "/dangky 18/12/2026")
        self.svc.log_interaction(500, "Kỹ thuật X", "ktx", 500, "private", "private_dm_blocked")

        # Default role = MEMBER; promote to LEADER -> verify -> demote
        self.assertEqual(self.svc.get_effective_role(500, {999}, set()), "MEMBER")
        self.assertEqual(self.svc.get_effective_role(999, {999}, set()), "OWNER")
        self.assertTrue(self.svc.set_member_role(500, "LEADER").ok)
        self.assertEqual(self.svc.get_effective_role(500, {999}, set()), "LEADER")
        leaders = self.svc.list_leaders({999}, set())
        self.assertEqual([x[0] for x in leaders], [999, 500])

        detail = self.svc.get_member_detail(500)
        self.assertIsNotNone(detail)
        self.assertEqual(detail.profile.interaction_count, 2)
        logs = self.svc.get_recent_interactions(limit=10)
        self.assertEqual(len(logs), 2)
        self.assertEqual(logs[0].chat_type, "private")

    def test_half_day_and_multi_day_batch_approval(self) -> None:
        # 1. Half-day registration (AM)
        fri = date(2026, 12, 18)
        r_am = self.svc.register_leave(
            fri, 801, "Kỹ thuật Sáng", reason="Khám bệnh", leave_type="HALF_AM", today_override=self.ref_today
        )
        self.assertTrue(r_am.ok)
        self.assertEqual(r_am.record.leave_type, "HALF_AM")
        self.assertIn("Nửa ngày (Buổi sáng)", r_am.message)

        # 2. Multi-day registration (Fri 18/12 -> Mon 21/12 = 4 days)
        r_multi = self.svc.register_leave_range(
            fri, 4, 802, "Kỹ thuật Phép", reason="Về quê", today_override=self.ref_today
        )
        self.assertTrue(r_multi.ok)
        self.assertEqual(len(r_multi.records), 4)
        # Now Fri 18/12 has 2/2 slots -> another multi-day overlapping Fri MUST fail atomically!
        r_blocked = self.svc.register_leave_range(
            date(2026, 12, 17), 3, 803, "Kỹ thuật Khác", today_override=self.ref_today
        )
        self.assertFalse(r_blocked.ok)
        # Ensure Thu 17/12 was NOT partially inserted on rollback
        self.assertEqual(self.svc.get_day_status(date(2026, 12, 17)).used_slots, 0)

        # Leader rejects multi-day batch in 1 click -> ALL 4 days freed!
        rej = self.svc.review_leave(r_multi.record_id, approve=False, reviewer_id=900, reviewer_name="Leader")
        self.assertTrue(rej.ok)
        self.assertEqual(len(rej.records), 4)
        self.assertEqual(self.svc.get_day_status(fri).used_slots, 1)

    def test_claim_admin_and_dm_permissions(self) -> None:
        # First admin claims owner -> gets OWNER + automatic DM access!
        c1 = self.svc.claim_initial_owner(901, "Admin Tú", "admintu", set())
        self.assertTrue(c1.ok)
        self.assertEqual(self.svc.get_effective_role(901, set(), set()), "OWNER")
        self.assertTrue(self.svc.can_use_dm(901, set(), set()))

        # Second person trying /claimadmin MUST be rejected!
        c2 = self.svc.claim_initial_owner(902, "Kẻ Lạ", "stranger", set())
        self.assertFalse(c2.ok)

        # Regular member cannot DM by default, until Admin grants /allowdm -> then /blockdm revokes it!
        self.assertFalse(self.svc.can_use_dm(902, set(), set()))
        self.assertTrue(self.svc.set_member_dm_permission(902, True, "Member A").ok)
        self.assertTrue(self.svc.can_use_dm(902, set(), set()))
        self.assertTrue(self.svc.set_member_dm_permission(902, False, "Member A").ok)
        self.assertFalse(self.svc.can_use_dm(902, set(), set()))

    def test_duplicate_and_past_date_rejected(self) -> None:
        fri = date(2026, 12, 18)
        self.assertTrue(self.svc.register_leave(fri, 501, "Tùng", today_override=self.ref_today).ok)
        dup = self.svc.register_leave(fri, 501, "Tùng", today_override=self.ref_today)
        self.assertFalse(dup.ok)

        past = date(2026, 12, 10)
        past_res = self.svc.register_leave(past, 501, "Tùng", today_override=self.ref_today)
        self.assertFalse(past_res.ok)

    def test_early_leave_same_day_no_slot_cap_and_approval(self) -> None:
        # Same-day early leave (Monday, ref_today = 2026-12-14) MUST be allowed despite 3-day rule
        r_early = self.svc.register_early_leave(
            self.ref_today,
            "16:30",
            701,
            "Kỹ thuật Về Sớm",
            reason="Đón con",
            today_override=self.ref_today,
        )
        self.assertTrue(r_early.ok)
        self.assertEqual(r_early.record.leave_type, "EARLY_LEAVE")
        self.assertEqual(r_early.record.early_time, "16:30")
        self.assertIn("XIN VỀ SỚM", r_early.message)

        # Duplicate on same day rejected
        dup = self.svc.register_early_leave(
            self.ref_today, "17:00", 701, "Kỹ thuật Về Sớm", today_override=self.ref_today
        )
        self.assertFalse(dup.ok)

        # Past date rejected
        past = self.svc.register_early_leave(
            date(2026, 12, 13), "16:00", 702, "Kỹ thuật Khác", today_override=self.ref_today
        )
        self.assertFalse(past.ok)

        # Early leave does NOT consume restricted-day 2-slot cap (Friday 18/12)
        fri = date(2026, 12, 18)
        self.assertTrue(self.svc.register_leave(fri, 101, "KT A", today_override=self.ref_today).ok)
        self.assertTrue(self.svc.register_leave(fri, 102, "KT B", today_override=self.ref_today).ok)
        r_fri_early = self.svc.register_early_leave(
            fri, "16:00", 103, "KT C", reason="Khám bệnh", today_override=self.ref_today
        )
        self.assertTrue(r_fri_early.ok)
        self.assertEqual(self.svc.get_day_status(fri).used_slots, 2)

        # Leader approves early leave
        app = self.svc.review_leave(r_early.record_id, approve=True, reviewer_id=900, reviewer_name="Leader")
        self.assertTrue(app.ok)
        self.assertEqual(app.record.status, "APPROVED")
        self.assertIn("ĐƠN XIN VỀ SỚM", app.message)

    def test_date_parser(self) -> None:
        self.assertEqual(parse_user_date("25/12/2026"), date(2026, 12, 25))
        self.assertEqual(parse_user_date("2026-12-25"), date(2026, 12, 25))
        self.assertIsNone(parse_user_date("32/13/2026"))

    def test_html_special_chars_escaped_and_owner_ids_lookup(self) -> None:
        tue = date(2026, 12, 15)
        res = self.svc.register_leave(
            tue,
            888,
            "Tú <SUP> & Team",
            reason="Đổi ca 16h -> 17h30 <khẩn>",
            today_override=self.ref_today,
        )
        self.assertTrue(res.ok)
        self.assertIn("&lt;SUP&gt; &amp; Team", res.message)
        self.assertIn("16h -&gt; 17h30 &lt;khẩn&gt;", res.message)

        self.svc.claim_initial_owner(1693278412, "Phùng Tú", "phungnhattu", set())
        self.assertEqual(self.svc.get_owner_ids({999}), {999, 1693278412})

    def test_persistent_file_logger_and_heartbeat(self) -> None:
        from src.admin_logger import AdminLogReporter, read_log_tail, setup_persistent_logging, write_heartbeat

        log_path = os.path.join(self._tmp.name, "logs", "leave_bot.log")
        hb_path = os.path.join(self._tmp.name, "heartbeat.ts")
        lg = setup_persistent_logging(log_path, "Asia/Ho_Chi_Minh")
        reporter = AdminLogReporter(log_path, hb_path)
        reporter.record_bot_reply(-1001, "supergroup", 101, "Minh", "/xinoff", "Đã gửi đơn nghỉ #1")
        lg.error("Simulated test error")
        for h in lg.parent.handlers if lg.parent else lg.handlers:
            h.flush()

        self.assertTrue(os.path.exists(log_path))
        tail = read_log_tail(log_path, max_lines=10)
        self.assertIn("[BOT_REPLY]", tail)
        self.assertIn("Simulated test error", tail)

        write_heartbeat(hb_path)
        self.assertTrue(os.path.exists(hb_path))

        # Close file handlers on Windows before TemporaryDirectory cleanup
        import logging
        root = logging.getLogger()
        for h in list(root.handlers):
            if getattr(h, "baseFilename", None) == os.path.abspath(log_path):
                h.close()
                root.removeHandler(h)

    def test_monthly_warning_at_three_off_or_early_leave(self) -> None:
        ref = date(2026, 12, 1)
        # 1st off in Dec -> no warning
        r1 = self.svc.register_leave(date(2026, 12, 8), 901, "An", today_override=ref)
        self.assertTrue(r1.ok)
        self.assertNotIn("CẢNH BÁO TẦN SUẤT", r1.message)

        # 2nd request (early leave) in Dec -> no warning
        r2 = self.svc.register_early_leave(date(2026, 12, 9), "16:30", 901, "An", today_override=ref)
        self.assertTrue(r2.ok)
        self.assertNotIn("CẢNH BÁO TẦN SUẤT", r2.message)

        # 3rd request (off) in Dec -> MUST trigger warning (2 off + 1 early = 3)
        r3 = self.svc.register_leave(date(2026, 12, 15), 901, "An", today_override=ref)
        self.assertTrue(r3.ok)
        self.assertIn("CẢNH BÁO TẦN SUẤT THÁNG 12/2026", r3.message)
        self.assertIn("3 lần", r3.message)

        # Approving 3rd request also shows warning to Leader
        app3 = self.svc.review_leave(r3.record_id, approve=True, reviewer_id=999, reviewer_name="Leader")
        self.assertTrue(app3.ok)
        self.assertIn("CẢNH BÁO TẦN SUẤT THÁNG 12/2026", app3.message)

        # Request in a different month (Jan 2027) -> no warning
        r_jan = self.svc.register_leave(date(2027, 1, 5), 901, "An", today_override=ref)
        self.assertTrue(r_jan.ok)
        self.assertNotIn("CẢNH BÁO TẦN SUẤT", r_jan.message)


if __name__ == "__main__":
    unittest.main()
