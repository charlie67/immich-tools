import unittest
import uuid
from datetime import datetime, timedelta, timezone

from autostack.config import Settings
from autostack.planner import (
    CREATE, IGNORED, NOOP, REPLACE, SET_PRIMARY, SKIP_EXISTING, annotate, detect_groups,
)

T0 = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)


def asset(name, t, exposure="1/100", f=8.0, iso=100, focal=24.0, model="ILCE-7RM5"):
    return {
        "id": str(uuid.uuid4()),
        "originalFileName": name,
        "originalPath": f"/photos/2026/{name}",
        "fileCreatedAt": (T0 + timedelta(seconds=t)).isoformat(),
        "exifInfo": {
            "make": "SONY", "model": model, "exposureTime": exposure, "fNumber": f, "iso": iso,
            "focalLength": focal, "dateTimeOriginal": (T0 + timedelta(seconds=t)).isoformat(),
        },
    }


def bracket(start_num, t, exposures, exts=("ARW", "JPG"), step=0.3, **kw):
    """One bracket shot RAW+JPEG: same name & time for both formats."""
    out = []
    for i, e in enumerate(exposures):
        for ext in exts:
            out.append(asset(f"DSC{start_num + i:05d}.{ext}", t + i * step, exposure=e, **kw))
    return out


def by_kind(groups, kind):
    return [g for g in groups if g.kind == kind]


class BracketTests(unittest.TestCase):
    def test_three_frame_raw_jpeg_bracket_makes_two_stacks(self):
        assets = bracket(100, 0, ["1/100", "1/200", "1/50"])
        groups, unmatched = detect_groups(assets, Settings())
        brackets = by_kind(groups, "bracket")
        self.assertEqual(len(brackets), 2)
        self.assertEqual({g.title for g in brackets}, {"ARW bracket × 3", "JPEG bracket × 3"})
        for g in brackets:
            self.assertEqual(len({a.ext for a in g.assets}), 1)
            # middle exposure (1/100) is the cover
            primary = next(a for a in g.assets if a.id == g.primary_id)
            self.assertEqual(primary.exposure_str, "1/100")
        self.assertEqual(by_kind(groups, "pair"), [])  # bracket frames are not also paired
        self.assertEqual(unmatched, [])

    def test_five_and_nine_frame_brackets(self):
        five = ["1/100", "1/200", "1/50", "1/400", "1/25"]
        nine = ["1/100", "1/200", "1/50", "1/400", "1/25", "1/800", "1/13", "1/1600", "1/6"]
        assets = bracket(1, 0, five, exts=("ARW",)) + bracket(20, 60, nine, exts=("ARW",))
        groups, _ = detect_groups(assets, Settings())
        self.assertEqual(sorted(len(g.assets) for g in groups), [5, 9])

    def test_back_to_back_brackets_are_split(self):
        assets = bracket(1, 0, ["1/100", "1/200", "1/50"], exts=("ARW",)) + \
                 bracket(4, 1.2, ["1/80", "1/160", "1/40"], exts=("ARW",))
        groups, _ = detect_groups(assets, Settings())
        self.assertEqual([len(g.assets) for g in groups], [3, 3])

    def test_burst_with_constant_exposure_is_not_a_bracket(self):
        assets = [asset(f"DSC{i:05d}.ARW", i * 0.1) for i in range(5)]
        groups, unmatched = detect_groups(assets, Settings())
        self.assertEqual(groups, [])
        self.assertEqual(unmatched, [])

    def test_uneven_steps_rejected_in_any_order_mode(self):
        # 1/100, 1/125, 1/800: steps 0.33 and 2.67 EV -> not an auto bracket
        assets = bracket(1, 0, ["1/100", "1/125", "1/800"], exts=("ARW",))
        groups, _ = detect_groups(assets, Settings(bracket_order="any"))
        self.assertEqual(groups, [])

    def test_wrong_order_rejected(self):
        # evenly spaced but darkening steadily: auto exposure drifting, not a bracket
        assets = bracket(1, 0, ["1/50", "1/100", "1/200"], exts=("ARW",))
        self.assertEqual(detect_groups(assets, Settings())[0], [])
        self.assertEqual(len(detect_groups(assets, Settings(bracket_order="any"))[0]), 1)

    def test_auto_iso_coincidence_rejected(self):
        # Real false positive: DSLR-A290 in auto, same shutter, ISO 250 -> 125 -> 100
        assets = [asset(f"DSC0072{i}.JPG", i * 0.5, exposure="1/100", f=5.6, iso=iso, model="DSLR-A290")
                  for i, iso in enumerate([250, 125, 100])]
        groups, unmatched = detect_groups(assets, Settings())
        self.assertEqual((groups, unmatched), ([], []))

    def test_growing_steps_required(self):
        # 0, -2, +2, -1, +1: right signs, but the second pair is smaller than the first
        assets = bracket(1, 0, ["1/100", "1/400", "1/25", "1/200", "1/50"], exts=("ARW",))
        self.assertEqual(detect_groups(assets, Settings())[0], [])

    def test_camera_filter(self):
        assets = bracket(1, 0, ["1/100", "1/200", "1/50"], exts=("ARW",))
        self.assertEqual(detect_groups(assets, Settings(bracket_cameras=["ilce-6600"]))[0], [])
        self.assertEqual(len(detect_groups(assets, Settings(bracket_cameras=["ILCE-7RM5"]))[0]), 1)

    def test_wrong_size_reported_as_unmatched(self):
        assets = bracket(1, 0, ["1/100", "1/200", "1/50", "1/25"], exts=("ARW",))
        groups, unmatched = detect_groups(assets, Settings(bracket_sizes=[5, 9]))
        self.assertEqual(groups, [])
        self.assertEqual(unmatched[0]["count"], 4)

    def test_stray_frame_next_to_bracket_is_not_guessed(self):
        assets = bracket(1, 0, ["1/100", "1/200", "1/50", "1/25"], exts=("ARW",))
        groups, unmatched = detect_groups(assets, Settings())
        self.assertEqual(groups, [])
        self.assertEqual(unmatched[0]["count"], 4)

    def test_long_burst_does_not_recurse(self):
        assets = [asset(f"DSC{i:05d}.ARW", i * 0.1) for i in range(3000)]
        groups, _ = detect_groups(assets, Settings())
        self.assertEqual(groups, [])

    def test_large_gap_breaks_bracket(self):
        assets = bracket(1, 0, ["1/100", "1/200", "1/50"], exts=("ARW",), step=1.5)
        groups, _ = detect_groups(assets, Settings())
        self.assertEqual(groups, [])

    def test_program_mode_bracket_with_rounded_exif(self):
        # Real Sony P-mode brackets: aperture and shutter both shift, EXIF values are rounded
        three = [("1/160", 4.0), ("1/200", 4.5), ("1/100", 3.2)]
        nine = [("1/250", 5.0), ("1/400", 6.3), ("1/200", 4.5), ("1/500", 7.1), ("1/125", 3.5),
                ("1/800", 8.0), ("1/100", 3.2), ("1/1600", 8.0), ("1/60", 2.5)]
        assets = [asset(f"A{i}.ARW", i * 0.2, exposure=e, f=f) for i, (e, f) in enumerate(three)]
        assets += [asset(f"B{i}.ARW", 60 + i * 0.2, exposure=e, f=f) for i, (e, f) in enumerate(nine)]
        groups, unmatched = detect_groups(assets, Settings())
        self.assertEqual(sorted(len(g.assets) for g in groups), [3, 9])
        self.assertEqual(unmatched, [])
        # cover = middle exposure = the camera's base frame (first shot)
        self.assertEqual({g.primary_id for g in groups}, {assets[0]["id"], assets[3]["id"]})

    def test_first_frame_primary(self):
        assets = bracket(1, 0, ["1/200", "1/100", "1/50"], exts=("ARW",))
        groups, _ = detect_groups(assets, Settings(bracket_primary="first", bracket_order="any"))
        self.assertEqual(groups[0].primary_id, assets[0]["id"])


class PairTests(unittest.TestCase):
    def test_pair(self):
        assets = [asset("DSC00001.ARW", 0), asset("DSC00001.JPG", 0), asset("DSC00002.JPG", 5)]
        groups, _ = detect_groups(assets, Settings())
        self.assertEqual(len(groups), 1)
        g = groups[0]
        self.assertEqual(g.kind, "pair")
        self.assertEqual(g.primary_id, assets[1]["id"])  # JPEG cover by default
        self.assertEqual(g.ordered_ids[0], assets[1]["id"])

    def test_raw_primary(self):
        assets = [asset("DSC00001.ARW", 0), asset("DSC00001.JPG", 0)]
        groups, _ = detect_groups(assets, Settings(pair_primary="raw"))
        self.assertEqual(groups[0].ordered_ids[0], assets[0]["id"])

    def test_same_name_different_time_not_paired(self):
        # counter rolled over: DSC00001 shot months apart
        assets = [asset("DSC00001.ARW", 0), asset("DSC00001.JPG", 86400 * 90)]
        groups, _ = detect_groups(assets, Settings())
        self.assertEqual(groups, [])

    def test_case_insensitive_and_jpeg_extension(self):
        assets = [asset("dsc00001.arw", 0), asset("DSC00001.jpeg", 0.5)]
        groups, _ = detect_groups(assets, Settings())
        self.assertEqual(len(groups), 1)

    def test_pairs_disabled(self):
        assets = [asset("DSC00001.ARW", 0), asset("DSC00001.JPG", 0)]
        groups, _ = detect_groups(assets, Settings(enable_pairs=False))
        self.assertEqual(groups, [])


class AnnotateTests(unittest.TestCase):
    def setUp(self):
        self.a = [asset("DSC00001.ARW", 0), asset("DSC00001.JPG", 0)]
        self.groups, _ = detect_groups(self.a, Settings())
        self.raw, self.jpg = self.a[0]["id"], self.a[1]["id"]

    def stack(self, primary, *members):
        return {"id": str(uuid.uuid4()), "primaryAssetId": primary,
                "assets": [{"id": m, "originalFileName": "X.JPG"} for m in members]}

    def test_create(self):
        annotate(self.groups, [], Settings(), set())
        self.assertEqual(self.groups[0].action, CREATE)

    def test_noop_and_set_primary(self):
        annotate(self.groups, [self.stack(self.jpg, self.jpg, self.raw)], Settings(), set())
        self.assertEqual(self.groups[0].action, NOOP)
        annotate(self.groups, [self.stack(self.raw, self.raw, self.jpg)], Settings(), set())
        self.assertEqual(self.groups[0].action, SET_PRIMARY)

    def test_replace_with_orphans(self):
        other = str(uuid.uuid4())
        annotate(self.groups, [self.stack(self.jpg, self.jpg, self.raw, other)], Settings(), set())
        g = self.groups[0]
        self.assertEqual(g.action, REPLACE)
        self.assertEqual([o["id"] for o in g.orphans], [other])
        self.assertFalse(g.orphans[0]["restacked"])

    def test_partial_overlap_is_replace(self):
        other = str(uuid.uuid4())
        annotate(self.groups, [self.stack(other, other, self.raw)], Settings(), set())
        self.assertEqual(self.groups[0].action, REPLACE)

    def test_override_off(self):
        other = str(uuid.uuid4())
        annotate(self.groups, [self.stack(other, other, self.raw)], Settings(override_existing=False), set())
        self.assertEqual(self.groups[0].action, SKIP_EXISTING)

    def test_ignored(self):
        annotate(self.groups, [], Settings(), {self.groups[0].key})
        self.assertEqual(self.groups[0].action, IGNORED)

    def test_old_pair_stacks_replaced_by_bracket_stacks(self):
        assets = bracket(1, 0, ["1/100", "1/200", "1/50"])
        groups, _ = detect_groups(assets, Settings())
        ids = [a["id"] for a in assets]
        # previously stacked as RAW+JPEG pairs
        stacks = [self.stack(ids[i + 1], ids[i + 1], ids[i]) for i in range(0, 6, 2)]
        annotate(groups, stacks, Settings(), set())
        for g in groups:
            self.assertEqual(g.action, REPLACE)
            self.assertEqual(len(g.conflicts), 3)
            self.assertTrue(all(o["restacked"] for o in g.orphans))


class SettingsTests(unittest.TestCase):
    def test_coercion(self):
        s = Settings.from_dict({"bracket_sizes": "9, 3,5", "raw_extensions": ".ARW, dng", "schedule_enabled": "true"})
        self.assertEqual(s.bracket_sizes, [3, 5, 9])
        self.assertEqual(s.raw_extensions, ["arw", "dng"])
        self.assertTrue(s.schedule_enabled)

    def test_invalid(self):
        with self.assertRaises(ValueError):
            Settings.from_dict({"schedule_mode": "sometimes"})
        with self.assertRaises(ValueError):
            Settings.from_dict({"raw_extensions": "jpg"})


if __name__ == "__main__":
    unittest.main()


class ForcedTests(unittest.TestCase):
    def test_forced_sequence_becomes_group_and_wins_over_detection(self):
        # 4-frame run that matches no bracket, shot RAW+JPEG
        assets = bracket(1, 0, ["1/100", "1/200", "1/50", "1/25"])
        raws = [a["id"] for a in assets if a["originalFileName"].endswith("ARW")]
        groups, unmatched = detect_groups(assets, Settings())
        self.assertEqual({u["format"] for u in unmatched}, {"ARW", "JPEG"})
        self.assertEqual({g.kind for g in groups}, {"pair"})  # without forcing, frames are just RAW+JPEG pairs
        forced = {"k1": {"asset_ids": raws}}
        groups, unmatched = detect_groups(assets, Settings(), forced)
        f = [g for g in groups if g.kind == "forced"]
        self.assertEqual(len(f), 1)
        self.assertEqual(f[0].forced_key, "k1")
        self.assertEqual({a.id for a in f[0].assets}, set(raws))
        self.assertEqual(f[0].title, "ARW sequence × 4")
        self.assertEqual([u["format"] for u in unmatched], ["JPEG"])  # forced frames no longer reported
        # the ARWs are taken, so the JPEGs can't pair with them
        self.assertFalse(any(g.kind == "pair" for g in groups))

    def test_forced_with_missing_photos(self):
        a = [asset("X1.JPG", 0), asset("X2.JPG", 1)]
        groups, _ = detect_groups(a, Settings(), {"k": {"asset_ids": [a[0]["id"], "gone"]}})
        self.assertEqual(groups, [])

    def test_forced_cover_is_middle_exposure(self):
        a = [asset(f"F{i}.ARW", i * 0.2, exposure=e) for i, e in enumerate(["1/25", "1/100", "1/400"])]
        groups, _ = detect_groups(a, Settings(), {"k": {"asset_ids": [x["id"] for x in a]}})
        self.assertEqual(groups[0].primary_id, a[1]["id"])
