"""Tests for scripts/tracks_registry.py (optional read-only tracks.tsv)."""
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))

import tracks_registry as tr

SAMPLE = ("slug\tdomain\trepos\tstatus\tnote\n"
          "# comment line\n"
          "\n"
          "alpha\talpha\talpha-repo\tactive\tdomain row\n"
          "alpha-track1\talpha\talpha-track1\tactive\tsub-track\n"
          "beta-lab\tbeta\tbeta-lab\tActive\n"
          "gamma-old\tgamma\t\tARCHIVED\tretired\n")


def write_sample(td, text=SAMPLE, rel="tracks.tsv"):
    path = Path(td) / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class TracksRegistryTest(unittest.TestCase):
    def test_parse_active_and_domain(self):
        with tempfile.TemporaryDirectory() as td:
            reg = tr.load_tracks(str(write_sample(td)), env={})
            self.assertEqual(set(reg.tracks), {"alpha", "alpha-track1", "beta-lab", "gamma-old"})
            self.assertEqual(reg.tracks["beta-lab"],
                             {"domain": "beta", "repos": "beta-lab", "status": "Active", "note": ""})
            self.assertEqual(reg.active_slugs(), {"alpha", "alpha-track1", "beta-lab"})
            self.assertEqual(reg.domain_for("alpha-track1"), "alpha")
            self.assertEqual(reg.domain_for("alpha"), "alpha")
            self.assertIsNone(reg.domain_for("gamma-old"))
            self.assertIsNone(reg.domain_for("missing"))

    def test_path_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            a = write_sample(td, "a\td\t\tactive\t\n", "a.tsv")
            b = write_sample(td, "b\td\t\tactive\t\n", "b.tsv")
            c = write_sample(td, "c\td\t\tactive\t\n", "cfg/muserules/tracks.tsv")
            h = write_sample(td, "h\td\t\tactive\t\n", "home/.config/muserules/tracks.tsv")
            env = {"MUSEHIVE_TRACKS_FILE": str(a), "MUSERULES_TRACKS": str(b),
                   "XDG_CONFIG_HOME": str(Path(td) / "cfg"), "HOME": str(Path(td) / "home")}
            slugs = lambda explicit, e: set(tr.load_tracks(explicit, env=e).tracks)
            self.assertEqual(slugs(str(c), env), {"c"})
            self.assertEqual(slugs(None, env), {"a"})
            env.pop("MUSEHIVE_TRACKS_FILE")
            self.assertEqual(slugs(None, env), {"b"})
            env.pop("MUSERULES_TRACKS")
            self.assertEqual(slugs(None, env), {"c"})
            env.pop("XDG_CONFIG_HOME")
            self.assertEqual(slugs(None, env), {"h"})
            self.assertEqual(tr.tracks_path(None, {"HOME": str(Path(td) / "home")}), h)

    def test_disabled_and_missing_degrade_to_none(self):
        with tempfile.TemporaryDirectory() as td:
            real = str(write_sample(td))
            full = {"MUSERULES_TRACKS": real, "XDG_CONFIG_HOME": td}
            self.assertIsNone(tr.load_tracks("", env=full))
            for off in ("", " ", "none", "OFF"):
                self.assertIsNone(tr.load_tracks(None, env={**full, "MUSEHIVE_TRACKS_FILE": off}))
            self.assertIsNone(tr.load_tracks(str(Path(td) / "missing.tsv"), env={}))
            self.assertIsNone(tr.load_tracks(td, env={}))                 # a directory
            self.assertIsNone(tr.load_tracks(None, env={}))               # no HOME, no XDG
            self.assertIsNone(tr.load_tracks(None, env={"XDG_CONFIG_HOME": "/nonexistent"}))


if __name__ == "__main__":
    unittest.main()
