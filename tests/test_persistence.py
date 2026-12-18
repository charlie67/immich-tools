import asyncio
import os
import unittest
from unittest import mock

from autostack import config
from autostack.planner import Asset
from autostack.service import Plan, Service, slim_stacks
from tests.test_planner import bracket


def make_service() -> Service:
    async def make():
        return Service()
    return asyncio.run(make())


class EnvSettingsTests(unittest.TestCase):
    def setUp(self):
        assert "autostack-test-" in str(config.DATA_DIR)
        (config.DATA_DIR / "settings.json").unlink(missing_ok=True)

    def test_env_overrides_file_and_defaults(self):
        config.save_settings(config.Settings(lookback_days=7, schedule_interval_minutes=15))
        env = {"LOOKBACK_DAYS": "90", "BRACKET_CAMERAS": "ILCE-6600, ILCE-7M4", "SCHEDULE_ENABLED": "true"}
        with mock.patch.dict(os.environ, env):
            s = config.load_settings()
            self.assertEqual(s.lookback_days, 90)                     # env beats file
            self.assertEqual(s.schedule_interval_minutes, 15)         # file beats default
            self.assertEqual(s.bracket_cameras, ["ilce-6600", "ilce-7m4"])
            self.assertTrue(s.schedule_enabled)
            self.assertEqual(set(config.env_settings()), {"lookback_days", "bracket_cameras", "schedule_enabled"})

    def test_ui_cannot_change_env_values_and_file_keeps_ui_value(self):
        with mock.patch.dict(os.environ, {"LOOKBACK_DAYS": "90"}):
            svc = make_service()
            svc.update_settings({"lookback_days": 3, "schedule_interval_minutes": 5})
            self.assertEqual(svc.settings.lookback_days, 90)
            self.assertEqual(svc.settings.schedule_interval_minutes, 5)
        # variable removed: the env value was never written to the file
        self.assertEqual(config.load_settings().lookback_days, config.Settings().lookback_days)

    def test_empty_env_is_unset(self):
        with mock.patch.dict(os.environ, {"LOOKBACK_DAYS": ""}):
            self.assertEqual(config.env_settings(), {})

    def test_invalid_env_value_is_reported(self):
        with mock.patch.dict(os.environ, {"SCHEDULE_INTERVAL_MINUTES": "often"}):
            with self.assertRaisesRegex(ValueError, "SCHEDULE_INTERVAL_MINUTES"):
                config.load_settings()


class PlanPersistenceTests(unittest.TestCase):
    def test_plan_survives_restart(self):
        api = bracket(1, 0, ["1/100", "1/200", "1/50"])  # RAW+JPEG bracket
        stack = {"id": "s1", "primaryAssetId": api[1]["id"], "assets": [api[1], api[0]]}
        svc = make_service()
        svc.plan = Plan(id="abc", created_at="2026-12-18T00:00:00+00:00", trigger="manual", lookback_days=30,
                        scanned=len(api), settings={}, groups=[], unmatched=[],
                        stacks=slim_stacks([stack]), assets=[Asset.from_api(a) for a in api])
        svc.rebuild_plan()
        before = svc.plan.to_dict()
        svc._save_plan()

        restarted = make_service()
        self.assertIsNotNone(restarted.plan)
        after = restarted.plan.to_dict()
        self.assertEqual(after["id"], "abc")
        self.assertEqual(after["summary"], before["summary"])
        self.assertEqual([g["action"] for g in after["groups"]], ["replace", "replace"])

    def test_corrupt_plan_file_is_ignored(self):
        (config.DATA_DIR / "plan.json.gz").write_bytes(b"not gzip")
        self.assertIsNone(make_service().plan)
        (config.DATA_DIR / "plan.json.gz").unlink()


if __name__ == "__main__":
    unittest.main()
