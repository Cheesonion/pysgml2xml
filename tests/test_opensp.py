"""Compare the parser with OpenSP, the reference SGML parser.

For every valid test document, the element structure, attributes, data and processing
instructions that pysgml2xml produces must equal the ESIS output of onsgmls. The test is
skipped when onsgmls is not installed (Debian and Ubuntu: apt install opensp).
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from pysgml2xml import core  # noqa: E402

DATA = HERE / "data"
DOCS = DATA / "docs"
TABLE = Path(core.__file__).with_name("iso8879_unicode.tsv")

VALID = ["basic.sgm", "case.sgm", "entities.sgm", "inclusion.sgm", "inclusion-re.sgm",
         "memo.sgm", "sysid.sgm", "whitespace.sgm", "sub/nested.sgm"]

# Documents where the output is known to differ from OpenSP, with the reason.
KNOWN_DIFFERENCES = {
    "inclusion-re.sgm": "record ends next to included elements in mixed content",
}

ONSGMLS = shutil.which("onsgmls")


def ours(path, table):
    catalog = core.Catalog()
    catalog.load(DATA / "catalog")
    env = core.Environment(catalog, [], table, "iso-8859-1", {})
    doc = core.SgmlDocument(path, env, core.Syntax(), esis=True)
    doc.parse()
    events = []
    for event in doc.esis:
        if event[0] == "(":
            events.append(("(", event[1], tuple(event[2])))
        elif event[0] == "-":
            if events and events[-1][0] == "-":
                events[-1] = ("-", events[-1][1] + event[1])
            else:
                events.append(event)
        else:
            events.append(event)
    return events, doc.messages


def unescape(text, by_name):
    """Decodes onsgmls ESIS escapes. SDATA from the ISO sets becomes the Unicode character."""
    out, i = [], 0
    while i < len(text):
        c = text[i]
        if c == "\\" and i + 1 < len(text):
            n = text[i + 1]
            if n in "n\\|":
                out.append({"n": "\n", "\\": "\\", "|": "\x00"}[n])
                i += 2
                continue
            if n == "#":
                j = text.index(";", i)
                out.append(chr(int(text[i + 2:j])))
                i = j + 1
                continue
            m = re.match(r"[0-7]{3}", text[i + 1:])
            if m:
                out.append(chr(int(m.group(), 8)))
                i += 4
                continue
        out.append(c)
        i += 1

    def sdata(m):
        name = m.group(1).strip("[] ")
        return by_name.get(name, m.group(1)) if m.group(1).startswith("[") else m.group(1)
    return re.sub("\x00(.*?)\x00", sdata, "".join(out), flags=re.S)


def theirs(path, iso_catalog, by_name):
    env = dict(os.environ, SP_CHARSET_FIXED="yes", SP_ENCODING="iso-8859-1")
    result = subprocess.run([ONSGMLS, "-b", "utf-8", "-c", str(DATA / "catalog"), "-c", str(iso_catalog),
                             str(path)], capture_output=True, env=env)
    events, attrs = [], []
    for line in result.stdout.decode("utf-8").split("\n"):
        if not line:
            continue
        kind, rest = line[0], line[1:]
        if kind == "A":
            name, typ, *value = rest.split(" ", 2)
            if typ == "IMPLIED":
                continue
            value = unescape(value[0] if value else "", by_name)
            attrs.append((name.lower(), value.lower() if typ == "TOKEN" else value))
        elif kind == "(":
            events.append(("(", rest.lower(), tuple(sorted(attrs))))
            attrs = []
        elif kind == ")":
            events.append((")", rest.lower()))
        elif kind == "-":
            data = unescape(rest, by_name)
            if events and events[-1][0] == "-":
                events[-1] = ("-", events[-1][1] + data)
            else:
                events.append(("-", data))
        elif kind == "?":
            events.append(("?", unescape(rest, by_name)))
    return events, result.stderr.decode("utf-8", "replace"), result.returncode


@unittest.skipUnless(ONSGMLS, "onsgmls (OpenSP) is not installed")
class OpenSPComparison(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.table = core.read_entity_table(TABLE)
        cls.by_name = {}
        for chars in cls.table.values():
            for name, char in chars.items():
                cls.by_name.setdefault(name, char)
        # OpenSP needs entity files for the ISO sets; write them with SDATA text "[name]".
        cls.tmp = tempfile.TemporaryDirectory()
        lines = []
        for set_name, chars in cls.table.items():
            path = Path(cls.tmp.name) / f"{set_name}.ent"
            path.write_text("".join(f'<!ENTITY {n} SDATA "[{n}]">\n' for n in chars), encoding="ascii")
            lines.append(f'PUBLIC "ISO 8879:1986//ENTITIES {core.ISO_SETS[set_name]}//EN" "{path.name}"')
        cls.iso_catalog = Path(cls.tmp.name) / "catalog"
        cls.iso_catalog.write_text("\n".join(lines) + "\n", encoding="ascii")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def compare(self, name):
        a, messages = ours(DOCS / name, self.table)
        b, stderr, code = theirs(DOCS / name, self.iso_catalog, self.by_name)
        self.assertEqual(code, 0, f"onsgmls reports errors: {stderr}")
        self.assertEqual(messages, [], "pysgml2xml reports errors")
        self.assertEqual(a, b)


def _make_test(name):
    def test(self):
        self.compare(name)
    if name in KNOWN_DIFFERENCES:
        test = unittest.expectedFailure(test)
    test.__doc__ = f"{name} gives the same result as OpenSP" + (
        f" (known difference: {KNOWN_DIFFERENCES[name]})" if name in KNOWN_DIFFERENCES else "")
    return test


for _name in VALID:
    setattr(OpenSPComparison, "test_" + re.sub(r"\W", "_", _name), _make_test(_name))


if __name__ == "__main__":
    unittest.main()
