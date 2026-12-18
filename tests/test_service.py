import asyncio
import unittest

from autostack import config
from autostack.service import Plan, Service  # noqa: E402
from autostack.planner import Asset, group_key  # noqa: E402
from tests.test_planner import bracket  # noqa: E402


class ForceTests(unittest.TestCase):
    def setUp(self):
        assert "autostack-test-" in str(config.DATA_DIR), "tests must not use the real data folder"

        async def make():
            return Service()
        self.svc = asyncio.run(make())
        self.svc.forced, self.svc.ignored = {}, {}
        api = bracket(1, 0, ["1/100", "1/200", "1/50", "1/25"], exts=("ARW",))
        self.ids = [a["id"] for a in api]
        self.svc.plan = Plan(id="p", created_at="", trigger="manual", lookback_days=0, scanned=4,
                             settings={}, groups=[], unmatched=[], stacks=[],
                             assets=[Asset.from_api(a) for a in api])
        self.svc.rebuild_plan()

    def test_force_rebuilds_plan(self):
        self.assertEqual(len(self.svc.plan.unmatched), 1)
        keys = self.svc.force([self.ids[:3]])
        self.assertEqual(keys, [group_key(self.ids[:3])])
        self.assertEqual([g.kind for g in self.svc.plan.groups], ["forced"])
        self.assertEqual(self.svc.plan.groups[0].action, "create")
        self.svc.unforce(keys)
        self.assertEqual(self.svc.plan.groups, [])
        self.assertEqual(len(self.svc.plan.unmatched), 1)

    def test_forced_groups_cannot_be_ignored(self):
        key = self.svc.force([self.ids[:3]])[0]
        with self.assertRaisesRegex(ValueError, "Remove forced stack"):
            self.svc.set_ignored([key], True)
        self.svc.set_ignored([key], False)  # un-ignoring is always allowed

    def test_unforce_clears_matching_ignore(self):
        key = self.svc.force([self.ids[:3]])[0]
        self.svc.ignored[key] = {"title": "left over from before the guard"}
        self.svc.unforce([key])
        self.assertNotIn(key, self.svc.ignored)

    def test_force_validation(self):
        with self.assertRaises(ValueError):
            self.svc.force([self.ids[:1]])
        with self.assertRaises(ValueError):
            self.svc.force([[self.ids[0], "not-in-scan"]])
        self.svc.force([self.ids[:2]])
        with self.assertRaises(ValueError):  # a photo can only be in one forced stack
            self.svc.force([self.ids[1:3]])


if __name__ == "__main__":
    unittest.main()
