#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
pysgml2xml - convert SGML documents to XML, and check the result.

Pure Python (3.8 or newer), standard library only. No OpenSP or xmllint needed.

For each file:
  1. the SGML is parsed and validated against its SGML DTD, including omitted tags,
     inclusions and exclusions, entities and marked sections;
  2. the result is written as XML in UTF-8, keeping references to external data
     entities (such as images), comments and processing instructions;
  3. characters from the ISO 8879 entity sets become real Unicode characters;
  4. optionally, the DOCTYPE is pointed at an XML DTD (through a DTD map file);
  5. the XML is read back and checked: against that XML DTD, or for well-formedness.
The results go to report.csv (one row per file) and summary.txt. See README.md.
"""

import argparse
import bisect
import concurrent.futures
import csv
import itertools
import multiprocessing
import os
import re
import sys
import time
import xml.parsers.expat
from collections import Counter
from pathlib import Path

VERSION = "1.0.0"

# --------------------------------------------------------------------------- character sets

ISO_SETS = {
    "ISOamsa": "Added Math Symbols: Arrow Relations",
    "ISOamsb": "Added Math Symbols: Binary Operators",
    "ISOamsc": "Added Math Symbols: Delimiters",
    "ISOamsn": "Added Math Symbols: Negated Relations",
    "ISOamso": "Added Math Symbols: Ordinary",
    "ISOamsr": "Added Math Symbols: Relations",
    "ISObox": "Box and Line Drawing",
    "ISOcyr1": "Russian Cyrillic",
    "ISOcyr2": "Non-Russian Cyrillic",
    "ISOdia": "Diacritical Marks",
    "ISOgrk1": "Greek Letters",
    "ISOgrk2": "Monotoniko Greek",
    "ISOgrk3": "Greek Symbols",
    "ISOgrk4": "Alternative Greek Symbols",
    "ISOlat1": "Added Latin 1",
    "ISOlat2": "Added Latin 2",
    "ISOnum": "Numeric and Special Graphic",
    "ISOpub": "Publishing",
    "ISOtech": "General Technical",
}
ISO_SET_BY_DESCRIPTION = {v.lower(): k for k, v in ISO_SETS.items()}
ISO_PUB_RE = re.compile(r"ISO 8879[:-]1986//ENTITIES (.+?)//EN(?://.*)?$", re.IGNORECASE)


def read_entity_table(path):
    """iso8879_unicode.tsv -> {set: {name: text}}"""
    table = {}
    with open(path, encoding="utf-8") as f:
        for nr, line in enumerate(f, 1):
            line = line.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) != 3:
                raise SystemExit(f"Error in {path}, line {nr}: expected set<TAB>name<TAB>code points")
            table.setdefault(parts[0], {})[parts[1]] = "".join(chr(int(c, 16)) for c in parts[2].split())
    return table


def read_sdata_map(path):
    """Lines: SDATA text<TAB>replacement. The replacement is U+2192 (several separated by spaces) or text."""
    entries = {}
    with open(path, encoding="utf-8") as f:
        for nr, line in enumerate(f, 1):
            line = line.rstrip("\n")
            if not line or line.startswith("#"):
                continue
            if "\t" not in line:
                raise SystemExit(f"Error in {path}, line {nr}: expected SDATA text<TAB>replacement")
            source, target = line.split("\t", 1)
            if re.fullmatch(r"(?:U\+[0-9A-Fa-f]{4,6}\s*)+", target.strip()):
                target = "".join(chr(int(c[2:], 16)) for c in target.split())
            entries[source] = target
    return entries


# --------------------------------------------------------------------------- helpers

def norm_ws(text):
    return " ".join(text.split())


def read_file(path, encoding, xml_mode=False):
    data = Path(path).read_bytes()
    if data.startswith(b"\xef\xbb\xbf"):
        data = data[3:]
        encoding = "utf-8"
    if xml_mode:
        m = re.match(rb'<\?xml[^>]*?encoding\s*=\s*["\']([A-Za-z0-9._-]+)["\']', data)
        encoding = m.group(1).decode("ascii") if m else "utf-8"
    text = data.decode(encoding, "replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    if xml_mode:
        text = re.sub(r"^<\?xml[^>]*\?>", "", text)
    return text


def xml_text(text):
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def xml_attr(text):
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("\n", "&#10;").replace("\t", "&#9;"))


INVALID_XML_CHAR_RE = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f￾￿]")


def relative(path, dir_):
    try:
        return os.path.relpath(path, dir_).replace(os.sep, "/")
    except ValueError:
        return Path(path).resolve().as_uri()


# --------------------------------------------------------------------------- catalog

class Catalog:
    """SGML Open catalog (TR9401): PUBLIC, SYSTEM, DOCTYPE, ENTITY, SGMLDECL, CATALOG, BASE."""

    TOKEN_RE = re.compile(r'"([^"]*)"|\'([^\']*)\'|--.*?--|(\S+)', re.DOTALL)
    ARGS = {"PUBLIC": 2, "SYSTEM": 2, "DOCTYPE": 2, "ENTITY": 2, "SGMLDECL": 1, "CATALOG": 1,
            "BASE": 1, "OVERRIDE": 1, "DOCUMENT": 1, "LINKTYPE": 2, "NOTATION": 2,
            "DELEGATE": 2, "DTDDECL": 2}

    def __init__(self):
        self.public, self.system, self.doctype, self.entity, self.dtddecl = {}, {}, {}, {}, {}
        self.sgmldecl = None
        self.messages = []

    def load(self, path, seen=None):
        path = Path(path).resolve()
        seen = set() if seen is None else seen
        if path in seen:
            return
        seen.add(path)
        try:
            text = read_file(path, "latin-1")
        except OSError as e:
            self.messages.append(f"Catalog not readable: {path} ({e})")
            return
        base = path.parent
        tokens = []
        for m in self.TOKEN_RE.finditer(text):
            if m.group(0).startswith("--") and m.group(3) is None:
                continue
            tokens.append(m.group(1) if m.group(1) is not None else
                          m.group(2) if m.group(2) is not None else m.group(3))
        i = 0
        while i < len(tokens):
            kw = tokens[i].upper()
            i += 1
            n = self.ARGS.get(kw)
            if n is None:
                continue
            args = tokens[i:i + n]
            i += n
            if len(args) < n:
                break

            def resolve_path(s):
                return (base / s.replace("\\", "/")).resolve()
            if kw == "PUBLIC":
                self.public.setdefault(norm_ws(args[0]), resolve_path(args[1]))
            elif kw == "SYSTEM":
                self.system.setdefault(args[0], resolve_path(args[1]))
            elif kw == "DOCTYPE":
                self.doctype.setdefault(args[0].lower(), resolve_path(args[1]))
            elif kw == "ENTITY":
                self.entity.setdefault(args[0], resolve_path(args[1]))
            elif kw == "DTDDECL":
                self.dtddecl.setdefault(norm_ws(args[0]), resolve_path(args[1]))
            elif kw == "SGMLDECL":
                self.sgmldecl = self.sgmldecl or resolve_path(args[0])
            elif kw == "CATALOG":
                self.load(resolve_path(args[0]), seen)
            elif kw == "BASE":
                base = resolve_path(args[0])

    def resolve(self, pub, sysid, base, search_dirs=(), name=None, param=False):
        """Returns the path of an external entity, or None."""
        if pub:
            p = self.public.get(norm_ws(pub))
            if p and p.is_file():
                return p
        if sysid:
            if sysid in self.system and self.system[sysid].is_file():
                return self.system[sysid]
            s = sysid.replace("\\", "/")
            if s.lower().startswith("file:"):
                s = re.sub(r"^file:/*", "/", s, flags=re.IGNORECASE)
            candidates = [Path(s)] if Path(s).is_absolute() else [Path(base) / s] + [Path(m) / s for m in search_dirs]
            for k in candidates:
                if k.is_file():
                    return k.resolve()
        if name:
            p = self.entity.get(("%" + name) if param else name)
            if p and p.is_file():
                return p
        return None


# --------------------------------------------------------------------------- syntax

class Syntax:
    def __init__(self, xml_mode=False, fold_general=True, fold_entity=False,
                 extra_name_start="", extra_name_chars="-."):
        self.xml = xml_mode
        self.fold = (lambda s: s.lower()) if (fold_general and not xml_mode) else (lambda s: s)
        self.fold_ent = (lambda s: s.lower()) if (fold_entity and not xml_mode) else (lambda s: s)
        if xml_mode:
            extra_name_start, extra_name_chars = "_:", "-._:"
        start = "A-Za-z" + re.escape(extra_name_start)
        name = "A-Za-z0-9" + re.escape(extra_name_chars)
        self.name_re = re.compile(f"[{start}][{name}]*")
        self.token_re = re.compile(f"[{name}]+")
        self.decl_token_re = re.compile(
            r'"[^"]*"|\'[^\']*\'|#?[^\s()|,&?*+"\'>\[\]]+|[()|,&?*+\[\]]')

    @classmethod
    def from_declaration(cls, text):
        """Reads the few settings that matter from an SGML declaration."""
        general, entity = True, False
        m = re.search(r"NAMECASE\s+GENERAL\s+(YES|NO)\s+ENTITY\s+(YES|NO)", text, re.IGNORECASE)
        if m:
            general, entity = m.group(1).upper() == "YES", m.group(2).upper() == "YES"
        extra_name_start, extra_name_chars = "", "-."

        def lit(key):
            mm = re.search(key + r'\s+"([^"]*)"', text, re.IGNORECASE)
            return mm.group(1) if mm else ""
        if re.search(r"LCNMCHAR|UCNMCHAR", text, re.IGNORECASE):
            extra_name_chars = "".join(sorted(set(lit("LCNMCHAR") + lit("UCNMCHAR")))) or "-."
            extra_name_start = "".join(sorted(set(lit("LCNMSTRT") + lit("UCNMSTRT"))))
        return cls(False, general, entity, extra_name_start, extra_name_chars)


# --------------------------------------------------------------------------- content models

class Model:
    """Content model as a Glushkov automaton. State = frozenset of positions (-1 = start)."""

    def __init__(self, tree):
        self.labels = []
        self.follow = []
        self.approximated = False
        nullable, first, last = self._build(self._rewrite_and(tree))
        self.follow = [frozenset(v) for v in self.follow]
        self.first, self.last, self.nullable = frozenset(first), frozenset(last), nullable
        self.mixed = "#PCDATA" in self.labels
        self.begin = frozenset([-1])
        self._cache = {}

    def _rewrite_and(self, n):
        """Rewrites AND groups (a & b) as a choice between sequences."""
        if n[0] in ("seq", "or", "and"):
            kids = [self._rewrite_and(k) for k in n[1]]
            if n[0] == "and":
                if len(kids) <= 5:
                    return ("or", [("seq", list(p), "") for p in itertools.permutations(kids)], n[2])
                self.approximated = True
                return ("or", kids, "*")
            return (n[0], kids, n[2])
        return n

    def _new_position(self, label):
        self.labels.append(label)
        self.follow.append(set())
        return len(self.labels) - 1

    def _build(self, n):
        kind = n[0]
        if kind == "pcdata":
            p = self._new_position("#PCDATA")
            self.follow[p].add(p)
            return True, {p}, {p}
        if kind == "name":
            p = self._new_position(n[1])
            return self._occ((False, {p}, {p}), n[2])
        kids = [self._build(k) for k in n[1]]
        if kind == "seq":
            nullable = all(k[0] for k in kids)
            first, last = set(), set()
            for k in kids:
                first |= k[1]
                if not k[0]:
                    break
            for k in reversed(kids):
                last |= k[2]
                if not k[0]:
                    break
            for i, k in enumerate(kids):
                for j in range(i + 1, len(kids)):
                    for p in k[2]:
                        self.follow[p] |= kids[j][1]
                    if not kids[j][0]:
                        break
            res = (nullable, first, last)
        else:
            res = (any(k[0] for k in kids), set().union(*[k[1] for k in kids]),
                   set().union(*[k[2] for k in kids]))
        return self._occ(res, n[2])

    def _occ(self, res, occ):
        nullable, first, last = res
        if occ in ("*", "+"):
            for p in last:
                self.follow[p] |= first
        if occ in ("*", "?"):
            nullable = True
        return nullable, first, last

    def _follow(self, state):
        out = set()
        for p in state:
            out |= self.first if p == -1 else self.follow[p]
        return out

    def accept(self, state, label):
        key = (state, label)
        if key not in self._cache:
            new_state = frozenset(q for q in self._follow(state) if self.labels[q] == label)
            self._cache[key] = new_state or None
        return self._cache[key]

    def is_final(self, state):
        return any((p == -1 and self.nullable) or (p >= 0 and p in self.last) for p in state)

    def possible(self, state):
        return {self.labels[q] for q in self._follow(state)}

    def is_required(self, state, label):
        """Must label still occur before the model can be complete?"""
        key = ("v", state, label)
        if key not in self._cache:
            seen, stack, required = set(state), list(state), True
            while stack:
                p = stack.pop()
                if (p == -1 and self.nullable) or (p >= 0 and p in self.last):
                    required = False
                    break
                for q in (self.first if p == -1 else self.follow[p]):
                    if self.labels[q] != label and q not in seen:
                        seen.add(q)
                        stack.append(q)
            self._cache[key] = required
        return self._cache[key]


# --------------------------------------------------------------------------- declarations

class ElementDecl:
    __slots__ = ("name", "start_omissible", "end_omissible", "kind", "tree", "_model", "incl", "excl")

    def __init__(self, name, start_omissible, end_omissible, kind, tree, incl, excl):
        self.name, self.start_omissible, self.end_omissible = name, start_omissible, end_omissible
        self.kind, self.tree, self._model = kind, tree, None
        self.incl, self.excl = incl, excl

    @property
    def model(self):
        if self._model is None and self.kind == "model":
            self._model = Model(self.tree)
        return self._model


class AttrDef:
    __slots__ = ("name", "type", "allowed", "default", "value")

    def __init__(self, name, type_, allowed, default, value):
        self.name, self.type, self.allowed, self.default, self.value = name, type_, allowed, default, value


class Entity:
    __slots__ = ("name", "param", "kind", "text", "pub", "sys", "notation", "base", "iso")

    def __init__(self, name, param, base):
        self.name, self.param, self.base = name, param, base
        self.kind, self.text, self.pub, self.sys, self.notation, self.iso = "text", None, None, None, None, None

    def key(self):
        return (self.name, self.kind, self.text, self.pub, self.sys)


class Notation:
    __slots__ = ("name", "pub", "sys")

    def __init__(self, name, pub, sys_):
        self.name, self.pub, self.sys = name, pub, sys_


class Dtd:
    def __init__(self, parent=None):
        self.parent = parent
        self.elements, self.attlists, self.gen, self.par, self.notations = {}, {}, {}, {}, {}
        self.messages = []

    def _lookup(self, attr, name):
        d = self
        while d is not None:
            v = getattr(d, attr).get(name)
            if v is not None:
                return v
            d = d.parent
        return None

    def element(self, name):
        return self._lookup("elements", name)

    def attlist(self, name):
        return self._lookup("attlists", name)

    def gen_ent(self, name):
        return self._lookup("gen", name)

    def par_ent(self, name):
        return self._lookup("par", name)

    def notation(self, name):
        return self._lookup("notations", name)


# --------------------------------------------------------------------------- DTD parsing

KEYWORD_RE = re.compile(r"[A-Za-z]+")


def is_name_char(c):
    return bool(c) and (c.isalnum() or c in "-._:#")


class DtdParser:
    def __init__(self, dtd, syn, environment):
        self.dtd, self.syn, self.env = dtd, syn, environment
        self.depth = 0

    def note(self, kind, text):
        self.dtd.messages.append((kind, text))

    # -- external entities
    def entity_text(self, ent):
        if ent.text is not None:
            return ent.text, ent.base
        if ent.pub:
            m = ISO_PUB_RE.match(norm_ws(ent.pub))
            set_name = ISO_SET_BY_DESCRIPTION.get(m.group(1).lower()) if m else None
            if set_name and set_name in self.env.table:
                self.define_iso_set(set_name)
                return None, None
        path = self.env.catalog.resolve(ent.pub, ent.sys, ent.base, self.env.search_dirs, ent.name, ent.param)
        if path is None:
            kind = "W" if self.syn.xml else "E"
            self.note(kind, f"external entity %{ent.name}; not found "
                             f"({'PUBLIC ' + repr(ent.pub) if ent.pub else ''} {repr(ent.sys) if ent.sys else ''})")
            return None, None
        return self.env.load(path, self.syn.xml), path.parent

    def define_iso_set(self, set_name):
        for name, char in self.env.table[set_name].items():
            if self.dtd.gen_ent(name) is None:
                e = Entity(name, False, None)
                e.kind, e.text, e.iso = ("text" if self.syn.xml else "sdata"), char, char
                self.dtd.gen[name] = e

    # -- collect declaration text, with parameter entities expanded
    def collect(self, t, p, stop):
        out = []
        n = len(t)
        special = re.compile("[" + re.escape((stop or "") + "\"'%-") + "]")
        while p < n:
            m = special.search(t, p)
            if not m:
                out.append(t[p:])
                p = n
                break
            q = m.start()
            out.append(t[p:q])
            c = t[q]
            if stop and c == stop:
                return "".join(out), q + 1
            if c in "\"'":
                r = t.find(c, q + 1)
                r = n - 1 if r < 0 else r
                out.append(t[q:r + 1])
                p = r + 1
            elif c == "-":
                if t.startswith("--", q) and not self.syn.xml:
                    r = t.find("--", q + 2)
                    r = n - 2 if r < 0 else r
                    out.append(" ")
                    p = r + 2
                else:
                    out.append("-")
                    p = q + 1
            else:  # %
                mm = self.syn.name_re.match(t, q + 1)
                if not mm:
                    out.append("%")
                    p = q + 1
                    continue
                name = mm.group()
                p = mm.end() + (1 if mm.end() < n and t[mm.end()] == ";" else 0)
                ent = self.dtd.par_ent(name)
                if ent is None:
                    self.note("E", f"parameter entity %{name}; not declared")
                    continue
                text, _ = self.entity_text(ent)
                if text and self.depth < 40:
                    self.depth += 1
                    sub, _ = self.collect(text, 0, None)
                    self.depth -= 1
                    previous = next((x[-1] for x in reversed(out) if x), "")
                    before = " " if is_name_char(previous) and is_name_char(sub[:1]) else ""
                    after = " " if is_name_char(sub[-1:]) and p < n and is_name_char(t[p]) else ""
                    out.append(before + sub + after)
        return "".join(out), p

    def param_literal(self, text):
        def pe(m):
            ent = self.dtd.par_ent(m.group(1))
            if ent is None:
                self.note("E", f"parameter entity %{m.group(1)}; not declared")
                return ""
            t, _ = self.entity_text(ent)
            return self.param_literal(t) if t else ""
        if "%" in text:
            text = re.sub(r"%(" + self.syn.name_re.pattern + r");?", pe, text)
        if "&#" in text:
            def char(m):
                if m.group(3):
                    return {"RE": "\n", "RS": "", "SPACE": " ", "TAB": "\t"}.get(m.group(3).upper(), m.group(0))
                try:
                    return chr(int(m.group(1)) if m.group(1) else int(m.group(2), 16))
                except (ValueError, OverflowError):
                    return ""
            text = re.sub(r"&#(?:([0-9]+)|[xX]([0-9A-Fa-f]+)|([A-Za-z]+));?", char, text)
        return text

    # -- main loop
    def parse(self, text, base, name, internal=False, begin=0):
        """Parses declarations. With internal=True it stops at the ']' that ends the internal subset
        and returns that position."""
        stack = [[text, begin, base, name]]
        ws = re.compile(r"[ \t\n\x0c]*")
        while stack:
            source = stack[-1]
            t = source[0]
            p = ws.match(t, source[1]).end()
            source[1] = p
            if p >= len(t):
                stack.pop()
                if not stack and internal:
                    self.note("E", "internal subset not closed with ']'")
                    return p
                continue
            c = t[p]
            if c == "%":
                m = self.syn.name_re.match(t, p + 1)
                if m:
                    q = m.end() + (1 if m.end() < len(t) and t[m.end()] == ";" else 0)
                    source[1] = q
                    ent = self.dtd.par_ent(m.group())
                    if ent is None:
                        self.note("E", f"parameter entity %{m.group()}; not declared")
                        continue
                    sub, sub_base = self.entity_text(ent)
                    if sub is not None and len(stack) < 40:
                        stack.append([sub, 0, sub_base, m.group()])
                    continue
            if t.startswith("<!--", p) or t.startswith("<!>", p):
                source[1] = self.skip_comment(t, p)
                continue
            if t.startswith("<![", p):
                keywords, q = self.collect(t, p + 3, "[")
                words = {w.upper() for w in keywords.split()}
                if "IGNORE" in words or "CDATA" in words or "RCDATA" in words:
                    source[1] = self.skip_marked_section(t, q)
                else:
                    source[1] = q
                continue
            if t.startswith("]]>", p):
                source[1] = p + 3
                continue
            if c == "]" and internal and len(stack) == 1:
                return p
            if t.startswith("<?", p):
                q = t.find(">", p)
                source[1] = len(t) if q < 0 else q + 1
                continue
            if t.startswith("<!", p):
                m = KEYWORD_RE.match(t, p + 2)
                if m:
                    content, q = self.collect(t, m.end(), ">")
                    source[1] = q
                    try:
                        self.declaration(m.group().upper(), content, source[2])
                    except (IndexError, ValueError) as e:
                        self.note("E", f"unreadable declaration <!{m.group()} {norm_ws(content)[:80]}> ({e})")
                    continue
            self.note("E", f"unexpected character {c!r} in DTD {source[3]}")
            source[1] = p + 1
        return len(text)

    @staticmethod
    def skip_comment(t, p):
        q = p + 2
        while q < len(t):
            while q < len(t) and t[q] in " \t\n":
                q += 1
            if t.startswith("--", q):
                r = t.find("--", q + 2)
                q = len(t) if r < 0 else r + 2
            elif q < len(t) and t[q] == ">":
                return q + 1
            else:
                r = t.find(">", q)
                return len(t) if r < 0 else r + 1
        return q

    @staticmethod
    def skip_marked_section(t, p):
        depth = 1
        open_re = re.compile(r"<!\[|\]\]>")
        while depth:
            m = open_re.search(t, p)
            if not m:
                return len(t)
            depth += 1 if m.group() == "<![" else -1
            p = m.end()
        return p

    # -- declarations
    def tokens(self, content):
        return [(m.group(), m.start(), m.end()) for m in self.syn.decl_token_re.finditer(content)]

    def declaration(self, kw, content, base):
        toks = self.tokens(content)
        if kw == "ENTITY":
            self.entity_decl(toks, base)
        elif kw == "ELEMENT":
            self.element_decl(toks)
        elif kw == "ATTLIST":
            self.attlist_decl(toks)
        elif kw == "NOTATION":
            self.notation_decl(toks)
        elif kw in ("SHORTREF", "USEMAP"):
            self.note("W", f"<!{kw}> (short references) is not supported and was skipped")
        else:
            self.note("W", f"declaration <!{kw}> skipped")

    @staticmethod
    def is_lit(t):
        return len(t) >= 2 and t[0] in "\"'" and t[-1] == t[0]

    def entity_decl(self, toks, base):
        i, param = 0, False
        if toks[0][0] == "%":
            param, i = True, 1
        name = toks[i][0]
        i += 1
        name = "#DEFAULT" if name.upper() == "#DEFAULT" else (name if param else self.syn.fold_ent(name))
        ent = Entity(name, param, base)
        t = toks[i][0] if i < len(toks) else ""
        if self.is_lit(t):
            ent.text = self.param_literal(t[1:-1])
        elif t.upper() in ("CDATA", "SDATA", "PI", "STARTTAG", "ENDTAG", "MS", "MD") and i + 1 < len(toks) \
                and self.is_lit(toks[i + 1][0]):
            ent.kind, ent.text = t.lower(), self.param_literal(toks[i + 1][0][1:-1])
        elif t.upper() in ("PUBLIC", "SYSTEM"):
            i += 1
            if t.upper() == "PUBLIC":
                ent.pub = norm_ws(toks[i][0][1:-1])
                i += 1
            if i < len(toks) and self.is_lit(toks[i][0]):
                ent.sys = toks[i][0][1:-1]
                i += 1
            if i < len(toks) and toks[i][0].upper() in ("CDATA", "SDATA", "NDATA", "SUBDOC"):
                ent.kind = toks[i][0].lower()
                i += 1
                if ent.kind != "subdoc" and i < len(toks):
                    ent.notation = self.syn.fold(toks[i][0])
        else:
            raise ValueError("unknown form of entity declaration")
        table = self.dtd.par if param else self.dtd.gen
        existing = self.dtd.par_ent(name) if param else self.dtd.gen_ent(name)
        if existing is None:
            table[name] = ent

    def name_group(self, toks, i):
        names = []
        if toks[i][0] == "(":
            i += 1
            while toks[i][0] != ")":
                if toks[i][0] not in ("|", ",", "&"):
                    names.append(toks[i][0])
                i += 1
            return names, i + 1
        return [toks[i][0]], i + 1

    def element_decl(self, toks):
        names, i = self.name_group(toks, 0)
        names = [self.syn.fold(n) for n in names]
        if i < len(toks) and toks[i][0].isdigit():
            i += 1
        start_omissible = end_omissible = False
        if not self.syn.xml and i + 1 < len(toks) and toks[i][0] in ("-", "O", "o") \
                and toks[i + 1][0] in ("-", "O", "o"):
            start_omissible, end_omissible = toks[i][0] in "Oo", toks[i + 1][0] in "Oo"
            i += 2
        t = toks[i][0]
        tree = None
        if t.upper() in ("EMPTY", "CDATA", "RCDATA", "ANY"):
            kind = t.upper()
            i += 1
        elif t == "(":
            tree, i = self.parse_group(toks, i)
            kind = "model"
        else:
            raise ValueError(f"unknown declared content {t}")
        incl, excl = set(), set()
        while i + 1 < len(toks) and toks[i][0] in ("-", "+") and toks[i + 1][0] == "(":
            group_names, j = self.name_group(toks, i + 1)
            (excl if toks[i][0] == "-" else incl).update(self.syn.fold(n) for n in group_names)
            i = j
        for n in names:
            if self.dtd.element(n) is None:
                self.dtd.elements[n] = ElementDecl(n, start_omissible, end_omissible, kind, tree, frozenset(incl), frozenset(excl))
            else:
                self.note("W", f"element {n} is declared more than once")

    def parse_group(self, toks, i):
        i += 1
        kids, conn = [], None
        while True:
            t = toks[i]
            if t[0] == "(":
                kid, i = self.parse_group(toks, i)
            elif t[0].upper() == "#PCDATA":
                kid = ("pcdata",)
                i += 1
            else:
                name = self.syn.fold(t[0])
                i += 1
                occ = ""
                if i < len(toks) and toks[i][0] in ("?", "*", "+") and toks[i][1] == t[2]:
                    occ = toks[i][0]
                    i += 1
                kid = ("name", name, occ)
            kids.append(kid)
            t = toks[i]
            if t[0] == ")":
                i += 1
                occ = ""
                if i < len(toks) and toks[i][0] in ("?", "*", "+") and toks[i][1] == t[2]:
                    occ = toks[i][0]
                    i += 1
                return ({",": "seq", "|": "or", "&": "and", None: "seq"}[conn], kids, occ), i
            if t[0] in (",", "|", "&"):
                conn = t[0]
                i += 1
            else:
                raise ValueError(f"unexpected {t[0]} in content model")

    def attlist_decl(self, toks):
        if toks[0][0].upper() == "#NOTATION":
            return
        names, i = self.name_group(toks, 0)
        names = [self.syn.fold(n) for n in names]
        defs = {}
        while i < len(toks):
            an = self.syn.fold(toks[i][0])
            i += 1
            t = toks[i][0]
            allowed = None
            if t == "(":
                group_names, i = self.name_group(toks, i)
                type_, allowed = "ENUM", [self.syn.fold(w) for w in group_names]
            elif t.upper() == "NOTATION":
                group_names, i = self.name_group(toks, i + 1)
                type_, allowed = "NOTATION", [self.syn.fold(w) for w in group_names]
            else:
                type_ = t.upper()
                i += 1
            d = toks[i][0]
            value = None
            if d.upper() == "#FIXED":
                default, value = "#FIXED", toks[i + 1][0]
                i += 2
            elif d.upper() in ("#REQUIRED", "#IMPLIED", "#CURRENT", "#CONREF"):
                default = d.upper()
                i += 1
            else:
                default, value = "VALUE", d
                i += 1
            if value is not None:
                if self.is_lit(value):
                    value = value[1:-1]
                if type_ != "CDATA":
                    value = norm_ws(value)
                    if type_ not in ("ENTITY", "ENTITIES"):
                        value = self.syn.fold(value)
            if an not in defs:
                defs[an] = AttrDef(an, type_, allowed, default, value)
        for n in names:
            existing = self.dtd.attlists.get(n)
            if existing is None:
                self.dtd.attlists[n] = dict(defs)
            else:
                for k, v in defs.items():
                    existing.setdefault(k, v)

    def notation_decl(self, toks):
        name = self.syn.fold(toks[0][0])
        pub = sys_ = None
        i = 1
        if toks[i][0].upper() == "PUBLIC":
            pub = norm_ws(toks[i + 1][0][1:-1])
            i += 2
        elif toks[i][0].upper() == "SYSTEM":
            i += 1
        if i < len(toks) and self.is_lit(toks[i][0]):
            sys_ = toks[i][0][1:-1]
        if self.dtd.notation(name) is None:
            self.dtd.notations[name] = Notation(name, pub, sys_)


class Environment:
    """What all files share: catalog, search directories, tables and caches."""

    def __init__(self, catalog, search_dirs, table, encoding, sdata_map):
        self.catalog, self.search_dirs, self.table = catalog, search_dirs, table
        self.encoding, self.sdata_map = encoding, sdata_map
        self._files, self._dtds, self._xml_dtds = {}, {}, {}

    def load(self, path, xml_mode=False):
        key = (str(path), xml_mode)
        if key not in self._files:
            try:
                self._files[key] = read_file(path, self.encoding, xml_mode)
            except OSError:
                self._files[key] = ""
        return self._files[key]

    def external_dtd(self, path, syn, predefined_params):
        key = (str(path), tuple(sorted(e.key() for e in predefined_params.values())))
        if key not in self._dtds:
            dtd = Dtd()
            dtd.par.update(predefined_params)
            DtdParser(dtd, syn, self).parse(self.load(path), path.parent, path.name)
            for k in predefined_params:
                dtd.par.pop(k, None)
            self._dtds[key] = dtd
        return self._dtds[key]

    def xml_dtd(self, path):
        if str(path) not in self._xml_dtds:
            dtd = Dtd()
            DtdParser(dtd, Syntax(xml_mode=True), self).parse(self.load(path, True), path.parent, path.name)
            self._xml_dtds[str(path)] = dtd
        return self._xml_dtds[str(path)]


# --------------------------------------------------------------------------- document parsing

class Frame:
    """An open element."""
    __slots__ = ("name", "decl", "model", "state", "kind", "seen", "re", "incl", "excl",
                 "start_idx", "children", "re_count", "rs", "inclusion")

    def __init__(self, name, decl, parent):
        self.name, self.decl = name, decl
        self.kind = decl.kind if decl else "ANY"
        self.model = decl.model if decl else None
        self.state = self.model.begin if self.model else None
        self.seen, self.re, self.children, self.start_idx = False, 0, 0, -1
        self.re_count, self.rs, self.inclusion = 0, False, False
        incl = parent.incl if parent else frozenset()
        excl = parent.excl if parent else frozenset()
        if decl:
            incl, excl = incl | decl.incl, excl | decl.excl
        self.incl, self.excl = incl, excl

    @property
    def mixed(self):
        if self.kind == "model":
            return self.model.mixed
        return self.kind in ("ANY", "CDATA", "RCDATA")


class FatalError(Exception):
    pass


class SgmlDocument:
    def __init__(self, path, env, syn, esis=False):
        self.path, self.env, self.syn = Path(path), env, syn
        self.messages = []          # (kind, line, text)
        self.out, self.before_doctype = [], []
        self.stack = []
        self.sources = []            # [text, pos, entity name, base]
        self.ids, self.idrefs = set(), []
        self.used_entities = []      # names of data entities used in ENTITY attributes
        self.unknown_sdata = Counter()
        self.ms_depth = 0
        self.root = None
        self.root_done = False
        self.last_element = None
        self.current_values = {}
        self.dtd = None
        self.dtd_pub = self.dtd_sys = None
        self.esis = [] if esis else None
        self.text = ""
        self.line_empty, self.line_has_data = True, False
        self.indent_enabled = True

    # -- messages
    def line(self):
        if not self.sources:
            return 0
        return bisect.bisect_left(self._newlines, self.sources[0][1]) + 1

    def error(self, text):
        if len(self.messages) < 500:
            ent = self.sources[-1][2] if self.sources and self.sources[-1][2] else None
            self.messages.append(("E", self.line(), text + (f" (in entity &{ent};)" if ent else "")))

    def warning(self, text):
        if len(self.messages) < 500:
            self.messages.append(("W", self.line(), text))

    # -- start
    def parse(self):
        self.text = read_file(self.path, self.env.encoding)
        self._newlines = [m.start() for m in re.finditer("\n", self.text)]
        self.sources = [[self.text, 0, None, self.path.parent]]
        self.prolog()
        self.instance()
        self.finish()

    def prolog(self):
        t = self.text
        p = 0
        ws = re.compile(r"[ \t\n\x0c]*")
        while True:
            p = ws.match(t, p).end()
            if t.startswith("<!--", p) or t.startswith("<!>", p):
                q = DtdParser.skip_comment(t, p)
                self.before_doctype.append(self.comment_text(t[p:q]))
                p = q
            elif t.startswith("<?", p):
                q = t.find(">", p)
                p = q + 1
            elif t[p:p + 6].upper() == "<!SGML":
                q = self.decl_end(t, p)
                self.syn = Syntax.from_declaration(t[p:q])
                p = q
            else:
                break
        m = re.compile(r"<!DOCTYPE\s+", re.IGNORECASE).match(t, p)
        if not m:
            self.sources[0][1] = p
            raise FatalError("no <!DOCTYPE> declaration found")
        mn = self.syn.name_re.match(t, m.end())
        self.root = self.syn.fold(mn.group())
        q = mn.end()
        mm = re.compile(r'\s*(?:(PUBLIC)\s*("[^"]*"|\'[^\']*\')(?:\s*("[^"]*"|\'[^\']*\'))?|(SYSTEM)(?:\s*("[^"]*"|\'[^\']*\'))?)?\s*',
                        re.IGNORECASE).match(t, q)
        if mm.group(1):
            self.dtd_pub = norm_ws(mm.group(2)[1:-1])
            self.dtd_sys = mm.group(3)[1:-1] if mm.group(3) else None
        elif mm.group(4):
            self.dtd_sys = mm.group(5)[1:-1] if mm.group(5) else None
        q = mm.end()
        decl = self.env.catalog.dtddecl.get(self.dtd_pub) if self.dtd_pub else None
        if decl and decl.is_file():
            self.syn = Syntax.from_declaration(read_file(decl, "latin-1"))
            self.root = self.syn.fold(mn.group())
        internal = Dtd()
        dtd_parser = DtdParser(internal, self.syn, self.env)
        if q < len(t) and t[q] == "[":
            q = dtd_parser.parse(t, self.path.parent, "internal subset", internal=True, begin=q + 1) + 1
        q = t.find(">", q) + 1
        self.sources[0][1] = q
        external = None
        if self.dtd_pub or self.dtd_sys or self.root:
            path = self.env.catalog.resolve(self.dtd_pub, self.dtd_sys, self.path.parent, self.env.search_dirs)
            if path is None:
                path = self.env.catalog.doctype.get(self.root)
            if path is None or not Path(path).is_file():
                if self.dtd_pub or self.dtd_sys:
                    raise FatalError(f"DTD not found: {self.dtd_pub or ''} {self.dtd_sys or ''}".strip()
                                     + " (add it to a catalog with -c, or give its directory with -D)")
            else:
                external = self.env.external_dtd(Path(path), self.syn, internal.par)
        internal.parent = external
        self.dtd = internal
        for kind, text in internal.messages:
            self.messages.append((kind, 0, "DTD (internal subset): " + text))
        self.dtd_messages = list(external.messages) if external else []
        if self.dtd.element(self.root) is None:
            raise FatalError(f"document element {self.root} is not declared in the DTD")

    @staticmethod
    def decl_end(t, p):
        q = p + 2
        while q < len(t):
            c = t[q]
            if c in "\"'":
                r = t.find(c, q + 1)
                q = len(t) if r < 0 else r + 1
            elif t.startswith("--", q):
                r = t.find("--", q + 2)
                q = len(t) if r < 0 else r + 2
            elif c == ">":
                return q + 1
            else:
                q += 1
        return q

    # -- sources (document and entities)
    def source(self):
        while self.sources:
            b = self.sources[-1]
            if b[1] < len(b[0]) or len(self.sources) == 1:
                return b
            self.sources.pop()
        return None

    def instance(self):
        data_re = re.compile(r"[<&\]]")
        while True:
            b = self.source()
            t, p = b[0], b[1]
            if p >= len(t):
                break
            c = t[p]
            if c == "<":
                self.markup(b)
            elif c == "&":
                self.entity_ref(b)
            elif c == "]" and self.ms_depth and t.startswith("]]>", p):
                self.ms_depth -= 1
                b[1] = p + 3
            else:
                m = data_re.search(t, p + 1)
                q = m.start() if m else len(t)
                b[1] = q
                self.data(t[p:q])

    # -- markup
    def markup(self, b):
        t, p = b[0], b[1]
        self.line_empty = False
        if t.startswith("<!--", p) or t.startswith("<!>", p):
            q = DtdParser.skip_comment(t, p)
            b[1] = q
            self.comment(t[p:q])
        elif t.startswith("<![", p):
            self.marked_section(b)
        elif t.startswith("<!", p):
            q = self.decl_end(t, p)
            self.warning(f"declaration in the document instance skipped: {norm_ws(t[p:q])[:60]}")
            b[1] = q
        elif t.startswith("<?", p):
            q = t.find(">", p)
            q = len(t) if q < 0 else q
            b[1] = q + 1
            self.pi(t[p + 2:q])
        elif t.startswith("</", p):
            self.end_tag(b)
        elif t.startswith("<>", p):
            b[1] = p + 2
            if self.last_element:
                self.handle_start_tag(self.last_element, [])
            else:
                self.error("empty start tag <> without a previous element")
        elif self.syn.name_re.match(t, p + 1):
            self.start_tag(b)
        else:
            b[1] = p + 1
            self.data("<")

    def comment_text(self, raw):
        parts = re.findall(r"--(.*?)--", raw, re.DOTALL)
        text = " ".join(parts).replace("--", "- -")
        if text.endswith("-"):
            text += " "
        return f"<!--{text}-->"

    def comment(self, raw):
        if not self.root_done and not self.stack:
            self.write_before_root(self.comment_text(raw))
            return
        self.write_misc(self.comment_text(raw))

    def pi(self, text):
        if self.esis is not None:
            self.esis.append(("?", text))
        content = text[:-1] if text.endswith("?") else text
        if not re.match(r"[A-Za-z_][\w.\-:]*", content) or content[:3].lower() == "xml":
            out = self.comment_text("--PI: " + content.replace("--", "- -") + "--")
        else:
            out = f"<?{content}?>"
        if not self.stack:
            self.write_before_root(out)
        else:
            self.write_misc(out)

    def write_before_root(self, text):
        self.out.append(text + "\n")

    def marked_section(self, b):
        t = b[0]
        p = b[1] + 3
        q = p
        keywords = []
        while q < len(t) and t[q] != "[":
            if t[q] == "%":
                m = self.syn.name_re.match(t, q + 1)
                if m:
                    ent = self.dtd.par_ent(m.group())
                    if ent and ent.text:
                        keywords.append(ent.text)
                    else:
                        self.error(f"parameter entity %{m.group()}; not declared")
                    q = m.end() + (1 if m.end() < len(t) and t[m.end()] == ";" else 0)
                    continue
            keywords.append(t[q])
            q += 1
        words = {w.upper() for w in "".join(keywords).split()}
        q += 1
        if "IGNORE" in words:
            b[1] = DtdParser.skip_marked_section(t, q)
        elif "CDATA" in words or "RCDATA" in words:
            r = t.find("]]>", q)
            r = len(t) if r < 0 else r
            b[1] = r + 3
            content = t[q:r]
            if "RCDATA" in words:
                content = self.replace_refs(content)
            self.data(content)
        else:
            self.ms_depth += 1
            b[1] = q

    # -- tags
    def start_tag(self, b):
        t, p = b[0], b[1]
        m = self.syn.name_re.match(t, p + 1)
        name = self.syn.fold(m.group())
        q = m.end()
        attrs = []
        ws = re.compile(r"[ \t\n\x0c]*")
        unquoted = re.compile(r"[^\s>\"'<]+")
        while True:
            q = ws.match(t, q).end()
            if q >= len(t):
                self.error(f"start tag <{name}> not closed")
                break
            c = t[q]
            if c == ">":
                q += 1
                break
            if c == "<":
                break
            if c == "/":
                self.error(f"NET-enabling start tag <{name}> is not supported")
                q += 1
                break
            mt = self.syn.token_re.match(t, q) or unquoted.match(t, q)
            if not mt:
                self.error(f"unexpected character {c!r} in start tag <{name}>")
                q += 1
                continue
            a = mt.group()
            q = ws.match(t, mt.end()).end()
            if q < len(t) and t[q] == "=":
                q = ws.match(t, q + 1).end()
                if q < len(t) and t[q] in "\"'":
                    r = t.find(t[q], q + 1)
                    r = len(t) if r < 0 else r
                    attrs.append((self.syn.fold(a), t[q + 1:r], True))
                    q = r + 1
                else:
                    mv = unquoted.match(t, q)
                    attrs.append((self.syn.fold(a), mv.group() if mv else "", False))
                    q = mv.end() if mv else q
            else:
                attrs.append((None, a, False))
        b[1] = q
        self.handle_start_tag(name, attrs)

    def end_tag(self, b):
        t, p = b[0], b[1]
        m = self.syn.name_re.match(t, p + 2)
        if m:
            name = self.syn.fold(m.group())
            q = re.compile(r"[ \t\n]*").match(t, m.end()).end()
            if q < len(t) and t[q] == ">":
                q += 1
            elif not (q < len(t) and t[q] == "<"):
                self.error(f"end tag </{name}> not closed")
        elif t.startswith("</>", p):
            name, q = None, p + 3
        else:
            b[1] = p + 2
            self.data("</")
            return
        b[1] = q
        self.handle_end_tag(name)

    # -- element structure
    def can_start_with(self, name, label, depth=0, strict=True):
        d = self.dtd.element(name)
        if d is None or d.kind == "EMPTY":
            return False
        if d.kind == "ANY":
            return True
        if d.kind in ("CDATA", "RCDATA"):
            return label == "#PCDATA"
        m = d.model
        if m.accept(m.begin, label) is not None:
            return True
        if label != "#PCDATA" and label in d.incl:
            return True
        if depth < 6 and not m.is_final(m.begin):
            for v in sorted(m.possible(m.begin) - {"#PCDATA"} - d.excl):
                dv = self.dtd.element(v)
                if dv and (dv.start_omissible or not strict) and m.is_required(m.begin, v) \
                        and self.can_start_with(v, label, depth + 1, strict):
                    return True
        return False

    def try_accept(self, k, label):
        if k.kind == "ANY":
            return "model"
        if k.kind in ("CDATA", "RCDATA"):
            return "model" if label == "#PCDATA" else None
        if k.kind == "EMPTY":
            return None
        if label not in k.excl:
            s2 = k.model.accept(k.state, label)
            if s2 is not None:
                k.state = s2
                return "model"
        if label != "#PCDATA" and label in k.incl and label not in k.excl:
            return "inclusion"
        return None

    def can_contain(self, k, label):
        """Can label occur in k (without changing k)?"""
        if k.kind == "ANY":
            return True
        if k.kind in ("CDATA", "RCDATA"):
            return label == "#PCDATA"
        if k.kind == "EMPTY":
            return False
        if label not in k.excl and k.model.accept(k.state, label) is not None:
            return True
        if label != "#PCDATA" and label in k.incl and label not in k.excl:
            return True
        return self.required_element(k, label) is not None

    def required_element(self, k, label, strict=True):
        """The contextually required element (with an omissible start tag) that label can start."""
        if k.kind != "model" or k.model.is_final(k.state):
            return None
        for v in sorted(k.model.possible(k.state) - k.excl - {"#PCDATA"}):
            d = self.dtd.element(v)
            if d and (d.start_omissible or not strict) and k.model.is_required(k.state, v) \
                    and self.can_start_with(v, label, strict=strict):
                return v
        return None

    def place(self, label):
        """Finds a place for an element or text, inferring omitted start and end tags."""
        for _ in range(100):
            if not self.stack:
                if self.root_done:
                    self.error(f"{'text' if label == '#PCDATA' else '<' + label + '>'} after the end of the document")
                    return "error"
                if label == self.root:
                    return "model"
                d = self.dtd.element(self.root)
                if d and d.start_omissible and self.can_start_with(self.root, label):
                    self.imply_start(self.root)
                    continue
                self.error(f"document does not start with <{self.root}>")
                return "error"
            k = self.stack[-1]
            r = self.try_accept(k, label)
            if r:
                return r
            v = self.required_element(k, label)
            if v:
                self.imply_start(v)
                continue
            target = None
            for i in range(len(self.stack) - 2, -1, -1):
                if self.can_contain(self.stack[i], label):
                    target = i
                    break
            if target is not None:
                while len(self.stack) - 1 > target:
                    top = self.stack[-1]
                    if not (top.decl and top.decl.end_omissible):
                        self.error(f"end tag of <{top.name}> is missing (before "
                                  f"{'text' if label == '#PCDATA' else '<' + label + '>'})")
                    self.close_element(implied=True)
                continue
            v = self.required_element(k, label, strict=False)
            if v:
                self.error(f"start tag <{v}> is missing (before {'text' if label == '#PCDATA' else '<' + label + '>'})")
                self.imply_start(v)
                continue
            if label == "#PCDATA":
                self.error(f"text not allowed in <{k.name}>")
            else:
                expected = ""
                if k.model:
                    possible_names = sorted(k.model.possible(k.state) - {"#PCDATA"})
                    expected = f"; expected: {', '.join(possible_names[:8]) or 'end tag'}"
                self.error(f"<{label}> not allowed in <{k.name}>{expected}")
            return "error"
        self.error("tag inference got stuck")
        return "error"

    def imply_start(self, name):
        if self.stack:
            k = self.stack[-1]
            if k.model:
                s2 = k.model.accept(k.state, name)
                if s2:
                    k.state = s2
        self.open(name, [], implied=True)

    def handle_start_tag(self, name, raw_attrs):
        decl = self.dtd.element(name)
        if decl is None:
            self.error(f"element <{name}> is not declared in the DTD")
            r = "inclusion" if self.stack else self.place(name)
        else:
            r = self.place(name)
        self.open(name, raw_attrs, implied=False, inclusion=(r == "inclusion"))

    def open(self, name, raw_attrs, implied, inclusion=False):
        decl = self.dtd.element(name)
        parent = self.stack[-1] if self.stack else None
        if parent is not None and not inclusion:
            self.flush_re(parent)
            parent.seen = True
            self.line_has_data = True
        self.line_empty = False
        attrs, full_attrs, conref = self.attributes(name, raw_attrs)
        k = Frame(name, decl, parent)
        k.inclusion = inclusion
        if self.esis is not None:
            self.esis.append(("(", name, full_attrs))
        self.write_start(k, attrs)
        self.stack.append(k)
        self.last_element = name
        if (decl and decl.kind == "EMPTY") or conref:
            self.close_element(implied=True, empty=True)
        elif decl and decl.kind in ("CDATA", "RCDATA"):
            self.read_cdata_content(k)

    def read_cdata_content(self, k):
        b = self.source()
        t, p = b[0], b[1]
        m = re.compile(r"</[A-Za-z]").search(t, p)
        q = m.start() if m else len(t)
        content = t[p:q]
        b[1] = q
        if k.kind == "RCDATA":
            content = self.replace_refs(content)
        self.data(content)

    def handle_end_tag(self, name):
        if name is None:
            if not self.stack:
                self.error("empty end tag </> without an open element")
                return
            name = self.stack[-1].name
        idx = None
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i].name == name:
                idx = i
                break
        if idx is None:
            self.error(f"end tag </{name}> without an open <{name}>")
            return
        while len(self.stack) - 1 > idx:
            k = self.stack[-1]
            if not (k.decl and k.decl.end_omissible):
                self.error(f"end tag of <{k.name}> is missing (before </{name}>)")
            self.close_element(implied=True)
        self.close_element(implied=False)

    def close_element(self, implied, empty=False):
        k = self.stack[-1]
        if k.model is not None and not k.model.is_final(k.state):
            possible_names = sorted(k.model.possible(k.state) - {"#PCDATA"})
            self.error(f"<{k.name}> is incomplete; still expected: {', '.join(possible_names[:8])}")
        self.stack.pop()
        k.re = 0
        if not k.inclusion:
            self.line_has_data = True
        if self.esis is not None:
            self.esis.append((")", k.name))
        self.write_end(k)
        if not self.stack:
            self.root_done = True

    def finish(self):
        while self.stack:
            k = self.stack[-1]
            if not (k.decl and k.decl.end_omissible):
                self.error(f"end tag of <{k.name}> is missing at the end of the document")
            self.close_element(implied=True)
        if not self.root_done:
            self.error("the document has no document element")
        for value, line in self.idrefs:
            if value not in self.ids:
                self.messages.append(("E", line, f"reference to ID '{value}', which does not exist"))

    # -- attributes
    def attributes(self, el, raw):
        defs = self.dtd.attlist(el) or {}
        out, seen, conref = [], set(), False
        for name, value, quoted in raw:
            if name is None:
                v = self.syn.fold(value)
                matches = [a for a in defs.values() if a.type in ("ENUM", "NOTATION") and v in a.allowed]
                if not matches:
                    self.error(f"value '{value}' without an attribute name matches no attribute of <{el}>")
                    continue
                name, value = matches[0].name, v
            ad = defs.get(name)
            if quoted:
                value = self.attr_literal(value)
            if ad is None:
                self.error(f"attribute '{name}' is not declared in the DTD for <{el}>")
            else:
                value = self.check_attr(el, ad, value)
                if ad.default == "#CONREF":
                    conref = True
                if ad.default == "#CURRENT":
                    self.current_values[(el, name)] = value
            if name in seen:
                self.error(f"attribute '{name}' occurs twice in <{el}>")
                continue
            seen.add(name)
            out.append((name, value))
        full_attrs = None
        for ad in defs.values():
            if ad.name in seen:
                continue
            if ad.default == "#REQUIRED":
                self.error(f"required attribute '{ad.name}' is missing in <{el}>")
            elif ad.default == "#CURRENT" and (el, ad.name) not in self.current_values:
                self.error(f"attribute '{ad.name}' (#CURRENT) is missing on the first <{el}>")
        if self.esis is not None:
            full_attrs = {}
            for ad in defs.values():
                if ad.name in seen:
                    continue
                if ad.default in ("VALUE", "#FIXED"):
                    full_attrs[ad.name] = ad.value
                elif ad.default == "#CURRENT" and (el, ad.name) in self.current_values:
                    full_attrs[ad.name] = self.current_values[(el, ad.name)]
            full_attrs.update(dict(out))
            full_attrs = tuple(sorted(full_attrs.items()))
        return out, full_attrs, conref

    def check_attr(self, el, ad, value):
        if ad.type == "CDATA":
            return value
        value = norm_ws(value)
        if ad.type not in ("ENTITY", "ENTITIES"):
            value = self.syn.fold(value)
        if ad.type in ("ENUM", "NOTATION") and value not in ad.allowed:
            self.error(f"attribute '{ad.name}' of <{el}> has value '{value}'; allowed: {'|'.join(ad.allowed)}")
        elif ad.type in ("NUMBER", "NUMBERS") and not all(w.isdigit() for w in value.split()):
            self.error(f"attribute '{ad.name}' of <{el}> must be a number, not '{value}'")
        elif ad.type == "ID":
            if value in self.ids:
                self.error(f"ID '{value}' occurs more than once")
            self.ids.add(value)
        elif ad.type in ("IDREF", "IDREFS"):
            for w in value.split():
                self.idrefs.append((w, self.line()))
        elif ad.type in ("ENTITY", "ENTITIES"):
            for w in value.split():
                ent = self.dtd.gen_ent(w)
                if ent is None or ent.kind not in ("ndata", "subdoc", "cdata", "sdata") or (ent.text is not None):
                    self.error(f"attribute '{ad.name}' refers to '{w}', but that is not a declared "
                              "external data entity")
                elif w not in self.used_entities:
                    self.used_entities.append(w)
        if ad.default == "#FIXED" and value != ad.value:
            self.error(f"attribute '{ad.name}' of <{el}> must be '{ad.value}' (#FIXED)")
        return value

    def attr_literal(self, text):
        text = self.replace_refs(text, in_attr=True)
        return text.replace("\n", " ").replace("\t", " ")

    def replace_refs(self, text, in_attr=False, depth=0):
        if "&" not in text:
            return text

        def substitute(m):
            if m.group(1) is not None or m.group(2) is not None or m.group(3) is not None:
                return self.char_ref(m.group(1), m.group(2), m.group(3))
            name = self.syn.fold_ent(m.group(4))
            ent = self.dtd.gen_ent(name) or self.dtd.gen_ent("#DEFAULT")
            if ent is None:
                self.error(f"entity &{name}; not declared")
                return ""
            if ent.kind == "sdata":
                return self.sdata_text(ent)
            if ent.kind == "cdata":
                return ent.text or ""
            if ent.kind == "text" and ent.text is not None:
                return self.replace_refs(ent.text, in_attr, depth + 1) if depth < 20 else ""
            self.error(f"entity &{name}; cannot be used here")
            return ""
        return re.sub(r"&#(?:([0-9]+)|[xX]([0-9A-Fa-f]+)|([A-Za-z]+));?|&(" + self.syn.name_re.pattern + r");?",
                      substitute, text)

    def char_ref(self, dec, hexa, name):
        if name is not None:
            return {"RE": "\n", "RS": "", "SPACE": " ", "TAB": "\t"}.get(name.upper(), "")
        try:
            return chr(int(dec) if dec is not None else int(hexa, 16))
        except (ValueError, OverflowError):
            self.error("invalid character reference")
            return ""

    def sdata_text(self, ent):
        if ent.iso is not None:
            return ent.iso
        text = ent.text or ""
        if text in self.env.sdata_map:
            return self.env.sdata_map[text]
        self.unknown_sdata[text] += 1
        return text

    # -- references in the text
    def entity_ref(self, b):
        t, p = b[0], b[1]
        self.line_empty = False
        m = re.compile(r"&#(?:([0-9]+)|[xX]([0-9A-Fa-f]+)|([A-Za-z]+))(;|\n)?").match(t, p)
        if m:
            b[1] = m.end()
            ch = self.char_ref(m.group(1), m.group(2), m.group(3))
            if ch:
                self.data(ch, literal=True)
            return
        m = self.syn.name_re.match(t, p + 1)
        if not m:
            b[1] = p + 1
            self.data("&")
            return
        q = m.end()
        if q < len(t) and t[q] in ";\n":
            q += 1
        b[1] = q
        name = self.syn.fold_ent(m.group())
        ent = self.dtd.gen_ent(name) or self.dtd.gen_ent("#DEFAULT")
        if ent is None:
            self.error(f"entity &{name}; not declared")
            return
        if any(br[2] == name for br in self.sources):
            self.error(f"entity &{name}; refers to itself")
            return
        if ent.kind == "sdata":
            self.data(self.sdata_text(ent), literal=True)
        elif ent.kind == "cdata" and ent.text is not None:
            self.data(ent.text, literal=True)
        elif ent.kind == "pi":
            self.pi(ent.text or "")
        elif ent.kind in ("text", "starttag", "endtag", "ms", "md"):
            if ent.text is not None:
                self.sources.append([ent.text, 0, name, ent.base])
            else:
                path = self.env.catalog.resolve(ent.pub, ent.sys, ent.base or self.path.parent,
                                              self.env.search_dirs, ent.name)
                if path is None:
                    self.error(f"external entity &{name}; not found")
                else:
                    self.sources.append([self.env.load(path), 0, name, path.parent])
        else:
            self.warning(f"reference to data entity &{name} in the text was left out "
                              "(XML has no equivalent)")

    # -- text and record ends
    def data(self, text, literal=False, esis=True):
        i, n = 0, len(text)
        while i < n:
            if not self.stack:
                rest = text[i:]
                if not rest.strip(" \t\n"):
                    return
                i += len(rest) - len(rest.lstrip(" \t\n"))
                if self.place("#PCDATA") == "error":
                    return
                continue
            k = self.stack[-1]
            if not k.mixed:
                j = i
                while j < n and text[j] in " \t\n" and not (literal and text[j] == "\n"):
                    if text[j] == "\n":
                        self.new_line()
                    else:
                        self.line_empty = False
                    j += 1
                if j >= n:
                    return
                i = j
                if self.place("#PCDATA") == "error":
                    self.flush_re(k)
                    self.write_chars(text[i:], esis)
                    return
                continue
            if literal:
                seg, j = text[i:], n
            else:
                j = text.find("\n", i)
                j = n if j < 0 else j
                seg = text[i:j]
            if seg:
                if self.try_data(k) is False:
                    continue
                k = self.stack[-1]
                self.flush_re(k)
                self.write_chars(seg, esis)
                k.seen = True
                self.line_empty, self.line_has_data = False, True
            if j < n:
                self.handle_re(k)
                self.new_line()
                i = j + 1
            else:
                i = n

    def handle_re(self, k):
        """The rules of ISO 8879 (7.6.1) for record ends in mixed content."""
        is_first = k.re_count == 0
        k.re_count += 1
        if is_first and not (k.rs or k.seen):
            return
        if not self.line_empty and not self.line_has_data:
            return
        if k.re:
            self.write_chars("\n")
        k.re = 1

    def new_line(self):
        self.line_empty, self.line_has_data = True, False
        if self.stack:
            self.stack[-1].rs = True

    def try_data(self, k):
        """True if text is allowed in k; False if an element was opened or closed (look again)."""
        if k.kind != "model":
            return True
        s2 = k.model.accept(k.state, "#PCDATA") if "#PCDATA" not in k.excl else None
        if s2 is not None:
            k.state = s2
            return True
        before = len(self.stack)
        top = self.stack[-1]
        r = self.place("#PCDATA")
        if r == "error":
            return True
        return not (len(self.stack) != before or self.stack[-1] is not top)

    def flush_re(self, k):
        if k.re:
            self.write_chars("\n" * k.re)
            k.re = 0

    # -- output
    def indent(self, depth):
        return "\n" + "  " * depth if self.indent_enabled else ""

    def write_start(self, k, attrs):
        parent = self.stack[-1] if self.stack else None
        if parent is not None:
            parent.children += 1
            if not parent.mixed:
                self.out.append(self.indent(len(self.stack)))
        text = "<" + k.name + "".join(f' {a}="{xml_attr(v)}"' for a, v in attrs) + ">"
        k.start_idx = len(self.out)
        self.out.append(text)

    def write_end(self, k):
        if k.start_idx == len(self.out) - 1:
            self.out[k.start_idx] = self.out[k.start_idx][:-1] + "/>"
        else:
            if not k.mixed and k.children:
                self.out.append(self.indent(len(self.stack)))
            self.out.append(f"</{k.name}>")
        if not self.stack:
            self.out.append("\n")

    def write_misc(self, text):
        if self.stack and not self.stack[-1].mixed:
            self.out.append(self.indent(len(self.stack)))
            self.stack[-1].children += 1
        elif not self.stack:
            self.out.append(text + "\n")
            return
        self.out.append(text)

    def write_chars(self, text, esis=True):
        if INVALID_XML_CHAR_RE.search(text):
            self.error("character that is not allowed in XML was left out")
            text = INVALID_XML_CHAR_RE.sub("", text)
        if esis and self.esis is not None:
            self.esis_data(text)
        self.out.append(xml_text(text))

    def esis_data(self, text):
        if self.esis and self.esis[-1][0] == "-":
            self.esis[-1] = ("-", self.esis[-1][1] + text)
        else:
            self.esis.append(("-", text))

    def xml(self, external, xml_dtd, out_dir):
        """Builds the XML document. Returns (text, unresolved external data entities)."""
        subset, unresolved, notations = [], [], []
        for name in self.used_entities:
            ent = self.dtd.gen_ent(name)
            path = self.env.catalog.resolve(ent.pub, ent.sys, ent.base or self.path.parent,
                                          self.env.search_dirs, ent.name)
            if path is None:
                unresolved.append(name)
                sysid = ent.sys or ""
            else:
                sysid = relative(path, out_dir)
            ndata_part = f" NDATA {ent.notation}" if ent.kind == "ndata" and ent.notation else ""
            if ent.notation and ent.notation not in notations:
                notations.append(ent.notation)
            pub = f'PUBLIC "{ent.pub}" ' if ent.pub else "SYSTEM "
            subset.append(f'<!ENTITY {name} {pub}"{xml_attr(sysid)}"{ndata_part}>')
        for n in notations:
            if xml_dtd is not None and xml_dtd.notation(n) is not None:
                continue
            nd = self.dtd.notation(n)
            if nd is None:
                self.error(f"notation '{n}' not declared")
                continue
            if nd.pub:
                subset.append(f'<!NOTATION {n} PUBLIC "{nd.pub}"' + (f' "{nd.sys}"' if nd.sys else "") + ">")
            else:
                subset.append(f'<!NOTATION {n} SYSTEM "{nd.sys or ""}">')
        doctype = f"<!DOCTYPE {self.root}" + (f" {external}" if external else "")
        if subset:
            doctype += " [\n" + "\n".join(subset) + "\n]"
        doctype += ">\n"
        head = '<?xml version="1.0" encoding="utf-8"?>\n' + "".join(c + "\n" for c in self.before_doctype)
        return head + doctype + "".join(self.out), unresolved


# --------------------------------------------------------------------------- XML validation

class XmlValidator:
    """Reads the XML back (with expat) and validates it against an XML DTD."""

    def __init__(self, dtd):
        self.dtd = dtd

    def check(self, path, max_messages=200):
        msgs = []
        parser = xml.parsers.expat.ParserCreate()
        parser.SetParamEntityParsing(xml.parsers.expat.XML_PARAM_ENTITY_PARSING_NEVER)
        stack, ids, idrefs, unparsed = [], set(), [], set()
        root = [None]

        def error(text):
            if len(msgs) < max_messages:
                msgs.append(f"line {parser.CurrentLineNumber}: {text}")

        def doctype(name, sysid, pubid, internal):
            root[0] = name

        def unparsed_decl(name, base, sysid, pubid, notation):
            unparsed.add(name)

        def start(name, attrs):
            if stack:
                o = stack[-1]
                if o[1] is not None:
                    if o[1].kind == "EMPTY":
                        error(f"<{o[0]}> must be empty, but contains <{name}>")
                    elif o[2] is not None:
                        s2 = o[2].accept(o[3], name)
                        if s2 is None:
                            possible_names = sorted(o[2].possible(o[3]) - {"#PCDATA"})
                            error(f"<{name}> is not allowed here in <{o[0]}>; expected: "
                                 f"{', '.join(possible_names[:8]) if possible_names else 'end tag'}")
                        else:
                            o[3] = s2
            elif root[0] and name != root[0]:
                error(f"document element <{name}> does not match DOCTYPE {root[0]}")
            decl = self.dtd.element(name)
            if decl is None:
                error(f"element <{name}> is not declared in the XML DTD")
            defs = self.dtd.attlist(name) or {}
            for a, v in attrs.items():
                ad = defs.get(a)
                if ad is None:
                    error(f"attribute '{a}' is not declared in the XML DTD for <{name}>")
                    continue
                w = v if ad.type == "CDATA" else norm_ws(v)
                if ad.type in ("ENUM", "NOTATION") and w not in ad.allowed:
                    error(f"attribute '{a}' of <{name}> has value '{w}'; allowed: {'|'.join(ad.allowed)}")
                elif ad.type == "ID":
                    if w in ids:
                        error(f"ID '{w}' occurs more than once")
                    ids.add(w)
                elif ad.type in ("IDREF", "IDREFS"):
                    idrefs.extend((x, parser.CurrentLineNumber) for x in w.split())
                elif ad.type in ("ENTITY", "ENTITIES"):
                    for x in w.split():
                        if x not in unparsed:
                            error(f"attribute '{a}' refers to '{x}', but that unparsed entity "
                                 "is not declared")
                if ad.default == "#FIXED" and w != ad.value:
                    error(f"attribute '{a}' of <{name}> must be '{ad.value}'")
            for ad in defs.values():
                if ad.default == "#REQUIRED" and ad.name not in attrs:
                    error(f"required attribute '{ad.name}' is missing in <{name}>")
            model = decl.model if decl else None
            stack.append([name, decl, model, model.begin if model else None, False])

        def end_element(name):
            o = stack.pop()
            if o[2] is not None and not o[2].is_final(o[3]):
                possible_names = sorted(o[2].possible(o[3]) - {"#PCDATA"})
                error(f"<{name}> is incomplete; still expected: {', '.join(possible_names[:8])}")

        def text(data):
            if not stack:
                return
            o = stack[-1]
            if o[1] is None or o[4]:
                return
            if o[1].kind == "EMPTY":
                o[4] = True
                error(f"<{o[0]}> must be empty, but contains text")
            elif o[2] is not None:
                if not o[2].mixed:
                    if data.strip(" \t\n\r"):
                        o[4] = True
                        error(f"text not allowed in <{o[0]}>")
                else:
                    s2 = o[2].accept(o[3], "#PCDATA")
                    if s2 is None:
                        o[4] = True
                        error(f"text is not allowed here in <{o[0]}>")
                    else:
                        o[3] = s2

        parser.StartDoctypeDeclHandler = doctype
        parser.UnparsedEntityDeclHandler = unparsed_decl
        parser.StartElementHandler = start
        parser.EndElementHandler = end_element
        parser.CharacterDataHandler = text
        try:
            with open(path, "rb") as f:
                parser.ParseFile(f)
        except xml.parsers.expat.ExpatError as e:
            msgs.append(f"line {e.lineno}: XML not well-formed: {xml.parsers.expat.ErrorString(e.code)}")
            return msgs
        for w, line in idrefs:
            if w not in ids:
                msgs.append(f"line {line}: reference to ID '{w}', which does not exist")
        return msgs


def well_formed(path):
    parser = xml.parsers.expat.ParserCreate()
    parser.SetParamEntityParsing(xml.parsers.expat.XML_PARAM_ENTITY_PARSING_NEVER)
    try:
        with open(path, "rb") as f:
            parser.ParseFile(f)
    except xml.parsers.expat.ExpatError as e:
        return [f"line {e.lineno}: XML not well-formed: {xml.parsers.expat.ErrorString(e.code)}"]
    return []


# --------------------------------------------------------------------------- per file

COLUMNS = ["file", "status", "sgml_errors", "sgml_warnings", "unknown_sdata",
            "unresolved_entities", "dtd_mapping", "xml_check", "xml_errors",
            "output", "log"]

_ENV = None
_CFG = None


def init_worker(cfg):
    global _ENV, _CFG
    _CFG = cfg
    cat = Catalog()
    for c in cfg["catalogs"]:
        cat.load(c)
    _ENV = Environment(cat, cfg["search_dirs"], read_entity_table(cfg["table"]), cfg["input_encoding"],
                    read_sdata_map(cfg["sdata_map"]) if cfg["sdata_map"] else {})
    text = None
    if cfg["sgmldecl"]:
        text = read_file(cfg["sgmldecl"], "latin-1")
    elif cat.sgmldecl and Path(cat.sgmldecl).is_file():
        text = read_file(cat.sgmldecl, "latin-1")
    _CFG["syntax"] = Syntax.from_declaration(text) if text else Syntax()


def read_dtd_map(path):
    """Lines: SGML public identifier | XML DTD file | XML public identifier (optional).
    Instead of a public identifier, SYSTEM:<file name> or * (for all others) may be used."""
    mappings = {}
    base = Path(path).resolve().parent
    with open(path, encoding="utf-8") as f:
        for nr, line in enumerate(f, 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = [d.strip() for d in line.split("|")]
            if len(parts) < 2 or not parts[0] or not parts[1]:
                raise SystemExit(f"Error in {path}, line {nr}: expected 'SGML identifier | XML DTD | XML identifier'")
            dtd = Path(parts[1])
            if not dtd.is_absolute():
                dtd = (base / dtd).resolve()
            if not dtd.is_file():
                raise SystemExit(f"Error in {path}, line {nr}: XML DTD not found: {dtd}")
            mappings[norm_ws(parts[0])] = (str(dtd), parts[2] if len(parts) > 2 and parts[2] else None)
    return mappings


def find_mapping(mappings, pub, sysid):
    if pub and pub in mappings:
        return mappings[pub]
    if sysid:
        key = "SYSTEM:" + Path(sysid.replace("\\", "/")).name
        if key in mappings:
            return mappings[key]
    return mappings.get("*")


def convert_file(task):
    source, rel, out_rel = task
    cfg, env = _CFG, _ENV
    out_dir = Path(cfg["output"])
    out = out_dir / out_rel
    row = dict.fromkeys(COLUMNS, "")
    row["file"] = rel
    log = []
    doc = SgmlDocument(source, env, cfg["syntax"])
    doc.indent_enabled = cfg["indent_enabled"]
    fatal = None
    try:
        doc.parse()
    except FatalError as e:
        fatal = str(e)
    except RecursionError:
        fatal = "structure nested too deeply"
    sgml_msgs = list(doc.messages)
    if fatal:
        sgml_msgs.append(("E", doc.line(), fatal))
    n_errors = sum(1 for s, _, _ in sgml_msgs if s == "E")
    n_warnings = sum(1 for s, _, _ in sgml_msgs if s == "W")
    dtd_msgs = getattr(doc, "dtd_messages", [])
    row["sgml_errors"], row["sgml_warnings"] = n_errors, n_warnings
    if sgml_msgs:
        log.append("== SGML validation ==")
        log += [f"line {r}: {'error' if s == 'E' else 'warning'}: {t}" for s, r, t in sgml_msgs]
    row["unknown_sdata"] = " ".join(f"{k}({v}x)" for k, v in sorted(doc.unknown_sdata.items()))
    if doc.unknown_sdata:
        log.append("== SDATA entities without a Unicode replacement ==")
        log += [f"{k}  ({v} times)" for k, v in sorted(doc.unknown_sdata.items())]
    if fatal and not doc.out:
        row.update(status="ERROR", xml_check="no output")
        return row, log, dtd_msgs

    mapping = find_mapping(cfg["mappings"], doc.dtd_pub, doc.dtd_sys)
    xml_dtd = external = None
    if mapping:
        dtd_path, xml_pub = mapping
        xml_dtd = env.xml_dtd(Path(dtd_path))
        system_id = relative(dtd_path, out.parent)
        external = f'PUBLIC "{xml_pub}" "{system_id}"' if xml_pub else f'SYSTEM "{system_id}"'
        row["dtd_mapping"] = Path(dtd_path).name
        dtd_msgs = list(dtd_msgs) + [(s, f"XML-DTD {Path(dtd_path).name}: {t}") for s, t in xml_dtd.messages]
    else:
        row["dtd_mapping"] = "none"
        if cfg["mappings"]:
            log.append(f"== No XML DTD mapping for: {doc.dtd_pub or doc.dtd_sys or '(none)'} ==")
    text, unresolved = doc.xml(external, xml_dtd, out.parent)
    row["unresolved_entities"] = " ".join(unresolved)
    if unresolved:
        log.append("== External data entities not found ==")
        log += unresolved
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    row["output"] = out_rel

    xml_msgs = XmlValidator(xml_dtd).check(out) if xml_dtd else well_formed(out)
    row["xml_errors"] = len(xml_msgs)
    if mapping:
        row["xml_check"] = "valid" if not xml_msgs else "invalid"
    else:
        row["xml_check"] = "well-formed" if not xml_msgs else "not well-formed"
    if xml_msgs:
        log.append("== XML validation ==")
        log += xml_msgs

    dtd_errors = any(s == "E" for s, _ in dtd_msgs)
    if n_errors or xml_msgs:
        row["status"] = "ERROR"
    elif unresolved or n_warnings or doc.unknown_sdata or (cfg["mappings"] and not mapping) or dtd_errors:
        row["status"] = "REVIEW"
    else:
        row["status"] = "OK"
    return row, log, dtd_msgs


def convert_file_safe(task):
    try:
        row, log, dtd_msgs = convert_file(task)
    except Exception as e:  # one file must not stop the others
        row = dict.fromkeys(COLUMNS, "")
        row.update(file=task[1], status="ERROR")
        log, dtd_msgs = [f"Unexpected error in pysgml2xml: {type(e).__name__}: {e}"], []
    if log:
        log_path = (Path(_CFG["output"]) / task[2]).with_suffix(".log")
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("\n".join(log) + "\n", encoding="utf-8")
        row["log"] = Path(task[2]).with_suffix(".log").as_posix()
    return row, dtd_msgs


# --------------------------------------------------------------------------- command line

def file_kind(path):
    try:
        with open(path, "rb") as f:
            head = f.read(262144)
    except OSError:
        return None
    if head.lstrip(b"\xef\xbb\xbf \t\r\n")[:5].lower() == b"<?xml":
        return "xml"
    if re.search(rb"<!doctype", head, re.IGNORECASE):
        return "sgml"
    return None


DOCTYPE_RE = re.compile(
    r"<!DOCTYPE\s+([^\s\[>]+)\s*(?:PUBLIC\s*(?:\"([^\"]*)\"|'([^']*)')|SYSTEM\s*(?:\"([^\"]*)\"|'([^']*)'))?",
    re.IGNORECASE)


def doctype_info(path):
    with open(path, "rb") as f:
        head = f.read(262144).decode("latin-1")
    m = DOCTYPE_RE.search(head)
    if not m:
        return "(no DOCTYPE)"
    pub = m.group(2) if m.group(2) is not None else m.group(3)
    if pub is not None:
        return norm_ws(pub)
    sysid = m.group(4) if m.group(4) is not None else m.group(5)
    return f"SYSTEM:{Path(sysid.replace(chr(92), '/')).name}" if sysid else f"(internal subset only, {m.group(1)})"


def find_input_files(input_path):
    if input_path.is_file():
        return [(input_path, Path(input_path.name))], []
    sgml, skipped = [], []
    for dir_, subdirs, files in os.walk(input_path):
        subdirs[:] = sorted(d for d in subdirs if not d.startswith("."))
        for name in sorted(files):
            if name.startswith("."):
                continue
            path = Path(dir_) / name
            kind = file_kind(path)
            if kind == "sgml":
                sgml.append((path, path.relative_to(input_path)))
            elif kind == "xml":
                skipped.append(path)
    return sgml, skipped


def overlaps(a, b):
    a, b = a.resolve(), b.resolve()
    return a == b or a in b.parents or b in a.parents


def main(argv=None):
    p = argparse.ArgumentParser(
        prog="pysgml2xml",
        description="Convert SGML documents to XML and check the result. Needs only Python.")
    p.add_argument("input_path", metavar="INPUT", type=Path,
                   help="directory (or a single file) with the SGML documents")
    p.add_argument("output", metavar="OUTPUT", type=Path, nargs="?",
                   help="directory for the XML files, the report and the logs")
    p.add_argument("-c", "--catalog", type=Path, action="append", default=[],
                   help="SGML Open catalog that resolves DTDs and entities (repeatable)")
    p.add_argument("-s", "--sgmldecl", type=Path,
                   help="SGML declaration, if no catalog points to one")
    p.add_argument("-m", "--dtd-map", dest="mappings", type=Path,
                   help="file that maps each SGML DTD to an XML DTD to validate the output against")
    p.add_argument("-D", "--search-dir", dest="search_dir", type=Path, action="append", default=[],
                   help="extra directory to look in for DTDs and entity files (repeatable)")
    p.add_argument("--sdata-map", type=Path,
                   help="replacements for SDATA entities without a Unicode equivalent "
                        "(SDATA text<TAB>replacement)")
    p.add_argument("--input-encoding", default="iso-8859-1",
                   help="character encoding of the SGML files (default: iso-8859-1)")
    p.add_argument("--no-indent", action="store_true",
                   help="do not add line breaks and indentation between elements")
    p.add_argument("-j", "--jobs", type=int, default=os.cpu_count() or 2,
                   help="number of files to convert at the same time (default: number of CPU cores)")
    p.add_argument("--entity-table", dest="table", type=Path,
                   default=Path(__file__).with_name("iso8879_unicode.tsv"),
                   help="table that maps the ISO 8879 entity sets to Unicode")
    p.add_argument("--doctypes", action="store_true",
                   help="only list the DTDs (public identifiers) that the documents use, then stop")
    p.add_argument("--version", action="version", version=f"pysgml2xml {VERSION}")
    args = p.parse_args(argv)
    try:
        sys.stdout.reconfigure(errors="replace")
    except AttributeError:
        pass

    if sys.version_info < (3, 8):
        raise SystemExit("Python 3.8 or newer is required.")
    if not args.input_path.exists():
        raise SystemExit(f"Input does not exist: {args.input_path}")
    if args.output is None and not args.doctypes:
        p.error("an output directory is required")
    input_dir = args.input_path if args.input_path.is_dir() else args.input_path.parent
    if args.output is not None and overlaps(input_dir, args.output):
        raise SystemExit("The output directory must not be the input directory, or lie inside or above it.")
    for path in args.catalog + [x for x in (args.sgmldecl, args.mappings, args.sdata_map) if x]:
        if not path.is_file():
            raise SystemExit(f"File not found: {path}")
    if not args.table.is_file():
        raise SystemExit(f"Entity table not found: {args.table}")

    found, skipped = find_input_files(args.input_path)
    if not found:
        raise SystemExit("No SGML documents found (files with a <!DOCTYPE declaration).")
    if args.doctypes:
        counts = Counter(doctype_info(b) for b, _ in found)
        print(f"{len(found)} SGML documents. DTDs in use (number of files, identifier):")
        for ident, n in counts.most_common():
            print(f"{n:6}  {ident}")
        print("If you use a DTD map (-m), give each of these identifiers a line in it.")
        return 0
    args.output.mkdir(parents=True, exist_ok=True)

    tasks, seen = [], set()
    for source, rel in found:
        out_rel = rel.with_suffix(".xml")
        if out_rel.as_posix().lower() in seen:
            out_rel = rel.with_name(rel.name + ".xml")
        seen.add(out_rel.as_posix().lower())
        tasks.append((str(source.resolve()), rel.as_posix(), out_rel.as_posix()))

    cfg = {
        "output": str(args.output.resolve()),
        "catalogs": [str(c.resolve()) for c in args.catalog],
        "sgmldecl": str(args.sgmldecl.resolve()) if args.sgmldecl else None,
        "mappings": read_dtd_map(args.mappings) if args.mappings else {},
        "search_dirs": [str(d.resolve()) for d in args.search_dir],
        "sdata_map": str(args.sdata_map.resolve()) if args.sdata_map else None,
        "input_encoding": args.input_encoding,
        "table": str(args.table.resolve()),
        "indent_enabled": not args.no_indent,
    }
    if not cfg["mappings"]:
        print("No DTD map (-m): the structure is validated against the SGML DTD, "
              "the XML is checked for well-formedness.")

    start = time.time()
    rows, dtd_messages = [], Counter()
    jobs = max(1, min(args.jobs, len(tasks)))
    if jobs == 1:
        init_worker(cfg)
        results = map(convert_file_safe, tasks)
        pool = None
    else:
        # "spawn" behaves the same on Windows, macOS and Linux
        pool = concurrent.futures.ProcessPoolExecutor(max_workers=jobs, initializer=init_worker,
                                                      initargs=(cfg,),
                                                      mp_context=multiprocessing.get_context("spawn"))
        results = pool.map(convert_file_safe, tasks, chunksize=4)
    try:
        for nr, (row, dtd_msgs) in enumerate(results, 1):
            rows.append(row)
            for s, t in dtd_msgs:
                dtd_messages[(s, t)] += 1
            print(f"[{nr}/{len(tasks)}] {row['status']:<6} {row['file']}", flush=True)
    finally:
        if pool:
            pool.shutdown()

    report_path = args.output / "report.csv"
    with open(report_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)

    counts = Counter(r["status"] for r in rows)
    unknown = Counter()
    for r in rows:
        for item in str(r["unknown_sdata"]).split():
            unknown[item.rsplit("(", 1)[0]] += 1
    lines = [
        f"pysgml2xml {VERSION} - {time.strftime('%Y-%m-%d %H:%M')}",
        f"Input: {args.input_path.resolve()}",
        f"Output: {args.output.resolve()}",
        f"SGML documents: {len(tasks)} (converted in {time.time() - start:.1f} s)",
        f"  OK:     {counts.get('OK', 0)}",
        f"  REVIEW: {counts.get('REVIEW', 0)}",
        f"  ERROR:  {counts.get('ERROR', 0)}",
        f"Skipped (already XML): {len(skipped)}",
        f"Files with unresolved external data entities: {sum(1 for r in rows if r['unresolved_entities'])}",
    ]
    if cfg["mappings"]:
        lines.append(f"Files without an XML DTD mapping: "
                     f"{sum(1 for r in rows if r['dtd_mapping'] == 'none')}")
    if unknown:
        lines.append("SDATA entities without a Unicode replacement (number of files): " +
                     ", ".join(f"{k} ({v})" for k, v in unknown.most_common(20)))
    if dtd_messages:
        lines.append("Messages about the SGML DTDs (reported once):")
        lines += [f"  {'error' if s == 'E' else 'warning'}: {t}" for (s, t) in dtd_messages]
    lines.append(f"Details per file: {report_path.name}")
    (args.output / "summary.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print()
    print("\n".join(lines))
    return 1 if counts.get("ERROR") else 0


if __name__ == "__main__":
    sys.exit(main())
