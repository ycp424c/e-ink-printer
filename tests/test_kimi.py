import unittest
import urllib.error
from unittest.mock import patch

from balances import kimi


class KimiUsageTests(unittest.TestCase):
    def fetch(self, payload, account=None):
        with (
            patch.object(kimi.config, "kimi_api_key", return_value="test-key"),
            patch.object(kimi, "_get_usages", return_value=payload),
            patch.object(kimi, "_get_account", return_value=account or {}, create=True),
        ):
            return kimi.fetch()

    def test_empty_usage_and_free_account_are_explained(self):
        result = self.fetch({}, {"user_level_name": "Free"})

        self.assertEqual(result.status, "error")
        self.assertEqual(result.headline, "无套餐额度")
        self.assertIn("Free", result.sub)
        self.assertNotIn("到期", result.sub)
        self.assertTrue(result.alert)
        self.assertIsNone(result.usage_pct)
        self.assertEqual(result.windows, [])

    def test_empty_or_unrecognized_usage_is_not_reported_as_success(self):
        for payload in ({}, {"usages": {}}, {"unexpected": "private-value"}, [], None):
            with self.subTest(payload=payload):
                result = self.fetch(payload)
                self.assertEqual(result.status, "error")
                self.assertIsNone(result.usage_pct)
                self.assertNotIn("private-value", result.raw)

    def test_paid_account_with_no_usage_is_not_labelled_unsubscribed(self):
        result = self.fetch({}, {"user_level_name": "Plus"})

        self.assertEqual(result.status, "error")
        self.assertIn("Plus", result.sub)
        self.assertIn("未返回额度", result.sub)
        self.assertNotEqual(result.headline, "无套餐额度")

    def test_account_lookup_failure_preserves_empty_usage_error(self):
        with (
            patch.object(kimi.config, "kimi_api_key", return_value="test-key"),
            patch.object(kimi, "_get_usages", return_value={}),
            patch.object(kimi, "_get_account", side_effect=urllib.error.URLError("offline"), create=True),
        ):
            result = kimi.fetch()

        self.assertEqual(result.status, "error")
        self.assertIn("未返回额度", result.sub)

    def test_legacy_counts_and_reset_times_still_work(self):
        result = self.fetch({
            "usage": {"limit": "100", "used": "25", "remaining": "75", "resetTime": "2026-11-20T00:00:00Z"},
            "limits": [{"window": {"duration": 300, "timeUnit": "TIME_UNIT_MINUTE"},
                        "detail": {"limit": "100", "remaining": "60", "resetTime": "2026-11-15T00:00:00Z"}}],
            "user": {"membership": {"level": "LEVEL_INTERMEDIATE"}},
        })

        self.assertEqual(result.status, "ok")
        self.assertEqual(result.usage_pct, 25)
        self.assertEqual([w.pct for w in result.windows], [25, 40])
        self.assertTrue(all(w.sub.startswith("重置 ") for w in result.windows))
        self.assertIn("中阶", result.plan)

    def test_legacy_missing_used_is_derived_from_remaining(self):
        result = self.fetch({"usage": {"limit": "100", "remaining": "15"}})

        self.assertEqual(result.usage_pct, 85)
        self.assertTrue(result.alert)

    def test_legacy_five_hour_used_is_respected_when_remaining_is_omitted(self):
        result = self.fetch({"limits": [{"window": {"duration": 300},
                                        "detail": {"limit": "100", "used": "12"}}]})

        self.assertEqual(result.usage_pct, 12)
        self.assertEqual(result.windows[0].label, "5h窗")
        self.assertFalse(result.alert)

    def test_current_ratio_format_supports_weekly_and_five_hour_windows(self):
        result = self.fetch({"usages": {
            "limit_7d": {"used_ratio": 0.25, "reset_time": "2026-11-20T00:00:00Z"},
            "limit_5h": {"used_ratio": "0.9", "reset_time": "2026-11-15T00:00:00Z"},
        }})

        self.assertEqual(result.status, "ok")
        self.assertEqual(result.usage_pct, 25)
        self.assertEqual([w.pct for w in result.windows], [25, 90])
        self.assertTrue(result.alert)
        self.assertTrue(all(w.sub.startswith("重置 ") for w in result.windows))

    def test_monthly_plan_does_not_invent_weekly_quota_or_a_code_subquota(self):
        result = self.fetch({"usages": {
            "limit_month_total": {"used_ratio": 0.45},
            "limit_month_code": {"used_ratio": 0.2},
            "limit_5h": {"used_ratio": 0.1},
        }})

        self.assertEqual(result.usage_pct, 45)
        self.assertEqual([w.label for w in result.windows], ["月总", "5h窗"])
        self.assertEqual([w.pct for w in result.windows], [45, 10])

    def test_partial_monthly_breakdown_alone_is_not_treated_as_quota(self):
        result = self.fetch({"usages": {"limit_month_code": {"used_ratio": 0.2}}})
        self.assertEqual(result.status, "error")

    def test_conflicting_legacy_and_ratio_values_do_not_hide_exhaustion(self):
        for legacy, ratio in ((100, 0), (0, 1)):
            with self.subTest(legacy=legacy, ratio=ratio):
                result = self.fetch({
                    "usage": {"limit": "100", "used": str(legacy)},
                    "usages": {"limit_7d": {"used_ratio": ratio}},
                })
                self.assertEqual(result.usage_pct, 100)
                self.assertTrue(result.alert)
                self.assertEqual(len(result.windows), 1)

    def test_invalid_numbers_do_not_turn_into_zero_usage(self):
        for value in (None, "", "NaN", "Infinity", "invalid", True, -1, [], {}):
            with self.subTest(value=value):
                result = self.fetch({"usages": {"limit_5h": {"used_ratio": value}}})
                self.assertEqual(result.status, "error")

    def test_zero_ratio_is_a_valid_usage_reading(self):
        result = self.fetch({"usages": {"limit_5h": {"used_ratio": 0, "reset_time": None}}})
        self.assertEqual(result.status, "ok")
        self.assertEqual(result.headline, "0%")
        self.assertFalse(result.alert)

    def test_whole_percentages_are_not_truncated_by_float_roundoff(self):
        for percent in (29, 57, 58):
            for payload in (
                {"usages": {"limit_5h": {"used_ratio": percent / 100}}},
                {"usage": {"limit": 100, "used": percent}},
            ):
                with self.subTest(percent=percent, payload=payload):
                    result = self.fetch(payload)
                    self.assertEqual(result.headline, f"{percent}%")
                    self.assertEqual(result.windows[0].pct, percent)

    def test_missing_count_values_do_not_fabricate_zero_usage(self):
        result = self.fetch({"usage": {"limit": "100"}})
        self.assertEqual(result.status, "error")

    def test_valid_usage_does_not_require_an_extra_account_request(self):
        with (
            patch.object(kimi.config, "kimi_api_key", return_value="test-key"),
            patch.object(kimi, "_get_usages", return_value={"usages": {"limit_5h": {"used_ratio": 0.5}}}),
            patch.object(kimi, "_get_account", side_effect=AssertionError("unexpected account request"), create=True) as account,
        ):
            result = kimi.fetch()
        self.assertEqual(result.status, "ok")
        account.assert_not_called()


if __name__ == "__main__":
    unittest.main()
