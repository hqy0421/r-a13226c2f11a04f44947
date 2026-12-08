import json
from dataclasses import replace
from fractions import Fraction as F
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from zipfile import ZipFile

from framecadence.exchange import decode_project, encode_project, load_project, read_reference
from framecadence.mapping import Timeline, field_at
from framecadence.pixels import HEADER, HEIGHT, WIDTH, raster, render
from framecadence.project import Rescan, validate
from framecadence.session import Session

EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class ConformTests(unittest.TestCase):
    def setUp(self):
        self.project = load_project(EXAMPLES / "station.json")
        self.session = Session(self.project)

    def test_fractional_ticks_and_half_open_cuts(self):
        timeline = self.session.timeline
        self.assertEqual(timeline.cuts, (20, 38, 54))
        self.assertEqual((timeline.sample(19).shot_id, timeline.sample(20).shot_id),
                         ("canopy", "crossing"))
        self.assertEqual(timeline.sample(23).cursor, F(57025, 8000))
        self.assertEqual(timeline.sample(23).seconds, F(23023, 30000))
        self.assertEqual(timeline.sample(37).frame, 21)
        with self.assertRaises(ValueError):
            timeline.sample(68)

    def test_repeated_fields_match_expanded_oracle(self):
        for reel in (self.project.reel("A"), self.project.reel("C")):
            fields = []
            for frame in range(reel.frames):
                for occurrence in range(1, reel.cadence[frame % len(reel.cadence)] + 1):
                    top = (len(fields) % 2 == 0) == (reel.first == "top")
                    fields.append((frame, occurrence, "top" if top else "bottom"))
            self.assertEqual(reel.units, len(fields))
            for unit, expected in enumerate(fields):
                actual = field_at(reel, unit)
                self.assertEqual((actual.frame, actual.occurrence, actual.parity), expected)

    def test_actual_mixed_rows_from_two_film_frames(self):
        sample = self.session.timeline.sample(2)
        self.assertEqual([(field.frame, field.parity) for field in sample.fields],
                         [(1, "top"), (2, "bottom")])
        reel = self.project.reel("A")
        sources = [raster(reel, frame) for frame in (1, 2)]
        rgb = render(self.project, sample)
        stride = 3 * WIDTH
        for row in range(HEIGHT):
            self.assertEqual(rgb[row*stride:(row+1)*stride],
                             sources[row % 2][row*stride:(row+1)*stride])
        self.assertNotEqual(rgb, sources[0])
        self.assertNotEqual(rgb, sources[1])

    def test_isolated_last_field_has_marked_tail_fill(self):
        project = load_project(EXAMPLES / "gate-check.json")
        sample = Timeline(project).sample(0)
        self.assertEqual([(f.frame, f.unit, f.parity, f.synthetic) for f in sample.fields],
                         [(2, 8, "bottom", False), (2, 8, "top", True)])
        self.assertEqual(render(project, sample), raster(project.reel("X"), 2))

    def test_roll_preserves_later_addresses_and_rejects_invalid_cut(self):
        before = self.session.timeline
        self.session.roll("canopy", 2)
        after = self.session.timeline
        self.assertEqual(after.cuts, (22, 38, 54))
        self.assertEqual(self.session.cursor, 22)
        for frame in range(22, self.project.length):
            old, new = before.sample(frame), after.sample(frame)
            self.assertEqual((new.reel_id, new.cursor, new.frame, new.fields),
                             (old.reel_id, old.cursor, old.frame, old.fields))
        with self.assertRaises(ValueError):
            self.session.roll("canopy", 16)
        self.assertIs(self.session.timeline, after)
        self.assertEqual(self.session.cursor, 22)
        self.session.roll("canopy", -2)
        self.assertEqual(self.session.project, self.project)

    def test_reel_edit_reinterprets_each_occurrence(self):
        reel = self.project.reel("A")
        old = [self.session.timeline.sample(index) for index in (2, 60)]
        self.session.write_reel(replace(reel, first="bottom"))
        new = [self.session.timeline.sample(index) for index in (2, 60)]
        self.assertEqual([sample.cursor for sample in old], [sample.cursor for sample in new])
        self.assertNotEqual([sample.fields[0].parity for sample in old],
                            [sample.fields[0].parity for sample in new])

    def test_project_and_reference_roundtrip(self):
        self.session.roll("canopy", 2)
        self.session.seek(2)
        with TemporaryDirectory() as tmp:
            saved = Path(tmp) / "project.json"
            package = Path(tmp) / "frame.zip"
            self.session.save(saved)
            self.session.export(package)
            clone = Session(load_project(saved))
            clone.seek(2)
            self.assertEqual(clone.project, self.session.project)
            self.assertEqual(clone.sample, self.session.sample)
            record, image = read_reference(package)
            self.assertEqual(image, HEADER + render(clone.project, clone.sample))
            self.assertEqual(record["source_cursor"], "9/2")
            self.assertEqual([field["frame"] for field in record["fields"]], [1, 2])
            self.assertEqual(record["program_frame"], 2)
            with ZipFile(package, "w") as archive:
                archive.writestr("reference.json", json.dumps(record))
                archive.writestr("reference.ppm", image[:-1] + bytes([image[-1] ^ 1]))
            with self.assertRaisesRegex(ValueError, "digest"):
                read_reference(package)

    def test_invalid_project_open_leaves_session_intact(self):
        self.session.seek(38)
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad.json"
            data = json.loads(encode_project(self.project))
            data["shots"][0]["start"] = "0/0"
            path.write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaises(ValueError):
                self.session.open(path)
        self.assertEqual(self.session.cursor, 38)
        self.assertIs(self.session.project, self.project)
        self.assertEqual(decode_project(encode_project(self.project)), self.project)


class RescanTests(unittest.TestCase):
    def setUp(self):
        self.project = load_project(EXAMPLES / "station.json")

    def mapped(self, *rows):
        return replace(self.project, rescans=tuple(Rescan(*row) for row in rows))

    def test_partial_table_keeps_cut_positions_and_unmatched_frames(self):
        project = self.mapped(("B", 5, "B", 6), ("B", 6, "C", 3))
        timeline = Timeline(project)
        self.assertEqual(timeline.cuts, Timeline(self.project).cuts)
        self.assertEqual(project.length, self.project.length)
        unaffected = timeline.sample(20)
        self.assertEqual((unaffected.frame, unaffected.scan_frame, unaffected.rescanned), (4, 4, False))
        matched = timeline.sample(21)
        self.assertEqual((matched.frame, matched.scan_reel, matched.scan_frame, matched.rescanned),
                         (5, "B", 6, True))
        cross_reel = timeline.sample(22)
        self.assertEqual((cross_reel.frame, cross_reel.scan_reel, cross_reel.scan_frame),
                         (6, "C", 3))
        self.assertEqual(render(project, matched), raster(project.reel("B"), 6))
        self.assertNotEqual(render(project, matched), raster(project.reel("B"), 5))
        self.assertEqual(render(project, cross_reel), raster(project.reel("C"), 3))
        self.assertEqual(timeline.shot_status("crossing"), (2, 16))
        self.assertEqual(timeline.shot_status("canopy"), (0, 16))

    def test_repeated_field_rescan_is_resolved_per_field(self):
        project = self.mapped(("A", 1, "A", 2))
        sample = Timeline(project).sample(2)
        self.assertEqual([(field.frame, field.scan_reel, field.scan_frame, field.rescanned)
                          for field in sample.fields],
                         [(1, "A", 2, True), (2, "A", 2, False)])
        self.assertTrue(sample.rescanned)
        self.assertEqual(render(project, sample), raster(project.reel("A"), 2))

    def test_rescan_survives_save_and_reference_keeps_both_addresses(self):
        project = self.mapped(("B", 5, "B", 6))
        session = Session(project)
        session.seek(21)
        with TemporaryDirectory() as tmp:
            saved = Path(tmp) / "project.json"
            package = Path(tmp) / "frame.zip"
            session.save(saved)
            session.export(package)
            clone = Session(load_project(saved))
            clone.seek(21)
            self.assertEqual(clone.project.rescans, project.rescans)
            self.assertEqual(clone.sample, session.sample)
            record, image = read_reference(package)
            self.assertEqual((record["reel"], record["source_frame"]), ("B", 5))
            self.assertEqual((record["scan_reel"], record["scan_frame"], record["rescanned"]),
                             ("B", 6, True))
            self.assertEqual(image, HEADER + render(clone.project, clone.sample))

    def test_ambiguous_or_out_of_range_correspondence_is_rejected(self):
        for rows in ((("B", 5, "B", 6), ("B", 5, "B", 7)),
                     (("B", 5, "B", 99),),
                     (("Z", 1, "B", 1),)):
            with self.assertRaisesRegex(ValueError, "Rescan|rescan|Unknown reel"):
                validate(self.mapped(*rows))
        without = Session(load_project(EXAMPLES / "station.json"))
        without.write_rescans((Rescan("B", 5, "B", 6),))
        self.assertEqual(without.sample.scan_frame, without.sample.frame)
        with self.assertRaises(ValueError):
            without.write_rescans((Rescan("B", 5, "B", 6), Rescan("B", 5, "B", 7)))
        self.assertEqual(without.project.rescans, (Rescan("B", 5, "B", 6),))

