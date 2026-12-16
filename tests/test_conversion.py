"""End-to-end tests: convert the documents in tests/data/docs and compare with tests/expected.

Run from the repository root:  python -m unittest discover -s tests -v
Regenerate the expected files after an intended change:  python tests/test_conversion.py --update
"""
import contextlib
import csv
import io
import shutil
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

from pysgml2xml.core import main  # noqa: E402

DATA = HERE / "data"
DOCS = DATA / "docs"
OUTPUT = HERE / "_output"
EXPECTED = HERE / "expected"

# name -> (extra command-line options, expected status per file)
RUNS = {
    "plain": ([], {
        "basic.sgm": "OK",
        "case.sgm": "OK",
        "entities.sgm": "REVIEW",          # &logo; has no Unicode replacement
        "errors.sgm": "ERROR",
        "inclusion-re.sgm": "OK",
        "inclusion.sgm": "OK",             # valid SGML; only checked for well-formedness
        "memo.sgm": "OK",
        "missing-dtd.sgm": "ERROR",
        "missing-image.sgm": "REVIEW",
        "sysid.sgm": "OK",
        "whitespace.sgm": "OK",
        "sub/nested.sgm": "OK",
    }),
    "mapped": (["-m", str(DATA / "dtd-map.txt"), "--sdata-map", str(DATA / "sdata-map.txt")], {
        "basic.sgm": "OK",
        "case.sgm": "OK",
        "entities.sgm": "OK",
        "errors.sgm": "ERROR",
        "inclusion-re.sgm": "OK",
        "inclusion.sgm": "ERROR",          # the XML DTD does not allow the included note there
        "memo.sgm": "REVIEW",              # no XML DTD mapping for its internal-only DTD
        "missing-dtd.sgm": "ERROR",
        "missing-image.sgm": "REVIEW",
        "sysid.sgm": "OK",
        "whitespace.sgm": "OK",
        "sub/nested.sgm": "OK",
    }),
    "no-indent": (["--no-indent"], None),
}


def run(name):
    options, _ = RUNS[name]
    out = OUTPUT / name
    shutil.rmtree(out, ignore_errors=True)
    with contextlib.redirect_stdout(io.StringIO()):
        main([str(DOCS), str(out), "-c", str(DATA / "catalog"), "-j", "1"] + options)
    return out


def read_report(out):
    with open(out / "report.csv", encoding="utf-8-sig", newline="") as f:
        return {row["file"]: row for row in csv.DictReader(f)}


class ConversionTest(unittest.TestCase):
    outputs = {}

    @classmethod
    def setUpClass(cls):
        for name in RUNS:
            cls.outputs[name] = run(name)

    def test_statuses(self):
        for name, (_, statuses) in RUNS.items():
            if statuses is None:
                continue
            report = read_report(self.outputs[name])
            with self.subTest(run=name):
                self.assertEqual({k: v["status"] for k, v in report.items()}, statuses)

    def test_xml_matches_expected(self):
        for name in RUNS:
            out = self.outputs[name]
            produced = sorted(p.relative_to(out).as_posix() for p in out.rglob("*.xml"))
            expected = sorted(p.relative_to(EXPECTED / name).as_posix() for p in (EXPECTED / name).rglob("*.xml"))
            with self.subTest(run=name):
                self.assertEqual(produced, expected)
            for rel in produced:
                with self.subTest(run=name, file=rel):
                    self.assertEqual((out / rel).read_text(encoding="utf-8"),
                                     (EXPECTED / name / rel).read_text(encoding="utf-8"))

    def test_messages(self):
        out = self.outputs["plain"]
        errors = (out / "errors.log").read_text(encoding="utf-8")
        for text in ["element <undeclared> is not declared in the DTD",
                     "entity &undefined; not declared",
                     "required attribute 'target' is missing in <xref>",
                     "ID 'a' occurs more than once",
                     "attribute 'status' of <section> has value 'unknown'; allowed: draft|final",
                     "reference to ID 'nowhere', which does not exist"]:
            self.assertIn(text, errors)
        self.assertIn("DTD not found", (out / "missing-dtd.log").read_text(encoding="utf-8"))
        self.assertIn("lost", read_report(out)["missing-image.sgm"]["unresolved_entities"])
        mapped = self.outputs["mapped"]
        self.assertIn("<note> is not allowed here in <item>", (mapped / "inclusion.log").read_text(encoding="utf-8"))
        self.assertIn("No XML DTD mapping", (mapped / "memo.log").read_text(encoding="utf-8"))

    def test_summary(self):
        summary = (self.outputs["plain"] / "summary.txt").read_text(encoding="utf-8")
        self.assertIn("SGML documents: 12", summary)
        self.assertIn("[logo] (1)", summary)


class CommandLineTest(unittest.TestCase):
    def test_doctypes(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(main([str(DOCS), "--doctypes"]), 0)
        text = buf.getvalue()
        self.assertIn("-//pysgml2xml//DTD Test Report//EN", text)
        self.assertIn("SYSTEM:report.dtd", text)
        self.assertIn("(internal subset only, memo)", text)

    def test_output_inside_input_is_refused(self):
        with self.assertRaises(SystemExit):
            main([str(DOCS), str(DOCS / "out")])

    def test_single_file(self):
        out = OUTPUT / "single"
        shutil.rmtree(out, ignore_errors=True)
        with contextlib.redirect_stdout(io.StringIO()):
            code = main([str(DOCS / "memo.sgm"), str(out)])
        self.assertEqual(code, 0)
        self.assertEqual(sorted(p.name for p in out.iterdir()), ["memo.xml", "report.csv", "summary.txt"])


def update():
    for name in RUNS:
        out = run(name)
        target = EXPECTED / name
        shutil.rmtree(target, ignore_errors=True)
        for p in out.rglob("*.xml"):
            dest = target / p.relative_to(out)
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(p, dest)
    print(f"Expected files written to {EXPECTED}")


if __name__ == "__main__":
    if "--update" in sys.argv:
        update()
    else:
        unittest.main()
