import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from demo import create

spec = importlib.util.spec_from_file_location("brainbrew", Path(__file__).parents[1] / "tools/brainbrew.py")
engine = importlib.util.module_from_spec(spec)
spec.loader.exec_module(engine)


class Publication(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.catalog, self.content = create(self.root / "demo")
        self.output = self.root / "site"
        self.now = datetime(2026, 10, 28, 12, tzinfo=UTC)

    def build(self):
        return engine.stage(self.catalog, self.content, self.output, self.now)

    def edit(self, fn):
        data = yaml.safe_load(self.catalog.read_text())
        fn(data["courses"][0])
        self.catalog.write_text(yaml.safe_dump(data), encoding="utf-8")

    def test_release_boundary_and_timezones(self):
        session = {"starts_at": "2026-10-28T13:00:00+01:00", "ready": True}
        self.assertFalse(engine.released(session, datetime(2026, 10, 28, 11, 59, 59, tzinfo=UTC)))
        self.assertTrue(engine.released(session, self.now))
        session["ready"] = False
        self.assertFalse(engine.released(session, self.now))
        session.update(ready=True, starts_at=None)
        self.assertFalse(engine.released(session, self.now))

    def test_chapter_boundaries_keep_nested_markdown_intact(self):
        body = ("<!-- part: Fondamentaux -->\n## 1. Premier chapitre\n\n"
                "```markdown\n## Exemple de titre\n```\n\n"
                "::: {.callout-note}\n## Note\n\nExemple.\n:::\n\n"
                "<!-- part: Pratique -->\n## Un exercice\n\nFaites le calcul.")
        first, second = engine.article_chapters(body)
        self.assertEqual(first[:2], ("Fondamentaux", "Premier chapitre"))
        self.assertIn("## Exemple de titre", first[2])
        self.assertIn("## Note", first[2])
        self.assertEqual(second, ("Pratique", "Un exercice", "## Un exercice\n\nFaites le calcul."))

    def test_future_content_and_notebook_outputs_are_absent(self):
        jobs = self.build()
        self.assertEqual(len(jobs), 1)
        for path in self.output.rglob("*"):
            if path.is_file() and path.suffix != ".jpg":
                text = path.read_text(encoding="utf-8")
                self.assertNotIn("FUTURE_CONTENT_SENTINEL", text)
                self.assertNotIn("PRIVATE_OUTPUT_SENTINEL", text)
        self.assertFalse((self.output / "cours/introduction-au-mlops/session-02").exists())
        nb = json.loads((self.output / "cours/introduction-au-mlops/session-01/resources/exemple.ipynb").read_text())
        self.assertEqual(nb["cells"][0]["source"], ["print(2 * 3 + 1)"])
        self.assertEqual(nb["cells"][0]["outputs"], [])
        self.assertIsNone(nb["cells"][0]["execution_count"])

    def test_chapters_have_ordered_navigation_and_a_separate_full_pdf(self):
        jobs = self.build()
        base = Path("cours/introduction-au-mlops/session-01")
        directory = self.output / base
        overview = (directory / "index.qmd").read_text()
        first = (directory / "chapitre-01.qmd").read_text()
        second = (directory / "chapitre-02.qmd").read_text()
        config = yaml.safe_load((self.output / "_quarto.yml").read_text())
        self.assertIn("chapitre-01.html", overview)
        self.assertIn("chapitre-02.html", overview)
        self.assertIn('rel="next" href="chapitre-02.html"', first)
        self.assertIn('rel="prev" href="chapitre-01.html"', second)
        self.assertIn('rel="next" href="index.html#ressources"', second)
        self.assertNotIn("def predict", first)
        self.assertIn("def predict", second)
        self.assertEqual(jobs[0]["source"], str(base / "support-pdf.qmd"))
        pdf = (self.output / jobs[0]["source"]).read_text()
        self.assertIn(r"\operatorname{WER}", pdf)
        self.assertIn("def predict", pdf)
        self.assertIn("resources/exemple.svg", first)
        self.assertIn("resources/exemple.svg", pdf)
        self.assertIn('fig-alt="La barre A', first)
        self.assertTrue((directory / "resources/exemple.svg").is_file())
        self.assertIn("| Résultat | Valeur |", first)
        self.assertIn("Prédiction\n:   Valeur calculée", second)
        self.assertIn("Prédiction\n:   Valeur calculée", pdf)
        self.assertEqual(config["format"]["html"]["include-after-body"], "reader-tables.html")
        self.assertTrue((self.output / "reader-tables.html").is_file())
        self.assertNotIn(jobs[0]["source"], config["project"]["render"])
        self.assertEqual([part["section"] for part in config["website"]["sidebar"][0]["contents"][1]["contents"][1:]],
                         ["Comprendre", "Appliquer"])

    def test_locked_sessions_do_not_need_private_files(self):
        self.edit(lambda c: [s.update(ready=False) for s in c["sessions"]])
        jobs = engine.stage(self.catalog, self.root / "absent", self.output, self.now)
        self.assertEqual(jobs, [])

    def test_pages_url_and_open_sessions(self):
        site_url = "https://brain.example.test/"
        engine.stage(self.catalog, self.content, self.output, self.now, site_url=site_url)
        config = yaml.safe_load((self.output / "_quarto.yml").read_text())
        self.assertEqual(config["website"]["site-url"], site_url)
        program = (self.output / "cours/introduction-au-mlops/index.qmd").read_text()
        self.assertIn("Disponible", program)
        self.assertNotIn("1 janvier 2020", program)
        self.assertIn("1 janvier 2099", program)

    def test_due_missing_content_fails(self):
        with self.assertRaises(ValueError):
            engine.stage(self.catalog, self.root / "absent", self.output, self.now)

    def test_naive_dates_fail(self):
        self.edit(lambda c: c["sessions"][0].update(starts_at="2026-10-28T12:00:00"))
        with self.assertRaises(ValueError):
            self.build()

    def test_missing_ready_flag_fails(self):
        self.edit(lambda c: c["sessions"][0].pop("ready"))
        with self.assertRaises(ValueError):
            self.build()

    def test_duplicate_ids_fail(self):
        self.edit(lambda c: c["sessions"].append(dict(c["sessions"][0])))
        with self.assertRaises(ValueError):
            self.build()

    def test_path_traversal_and_symlinks_fail(self):
        for path in ("../teacher.txt", "/etc/passwd", ".git/config"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                engine.private_file(self.content / "student", path)
        target = self.content / "teacher.txt"
        target.write_text("PRIVATE", encoding="utf-8")
        (self.content / "student/link.txt").symlink_to(target)
        with self.assertRaises(ValueError):
            engine.private_file(self.content / "student", "link.txt")

    def test_pdf_resources_fail(self):
        base = self.content / "student/introduction-au-mlops/session-01"
        (base / "resources/precomputed.PDF").write_text("not a real PDF")
        (base / "resources.yml").write_text("resources:\n  - path: precomputed.PDF\n")
        with self.assertRaises(ValueError):
            self.build()

    def test_teacher_content_is_not_copied(self):
        teacher = self.content / "teacher"
        teacher.mkdir()
        (teacher / "oral.md").write_text("TEACHER_ONLY_SENTINEL")
        self.build()
        self.assertFalse(any(b"TEACHER_ONLY_SENTINEL" in p.read_bytes() for p in self.output.rglob("*") if p.is_file()))

    def test_staging_cannot_reuse_stale_output(self):
        self.build()
        with self.assertRaises(ValueError):
            self.build()

    def test_second_course_has_independent_schedule(self):
        data = yaml.safe_load(self.catalog.read_text())
        data["courses"].append({"id": "autre-cours", "title": "Autre cours", "description": "Un autre programme",
                                "timezone": "Africa/Porto-Novo", "sessions": [
            {"id": "session-01", "title": "Introduction", "ready": False, "starts_at": None}]})
        self.catalog.write_text(yaml.safe_dump(data))
        self.build()
        self.assertTrue((self.output / "cours/autre-cours/index.qmd").exists())


if __name__ == "__main__":
    unittest.main()
