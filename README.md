# pysgml2xml

Convert SGML documents to XML in pure Python, with full DTD validation and omitted-tag inference.

SGML archives are still around: technical manuals, legal texts, publishing archives, early HTML. To read them with modern XML tools, the SGML has to be parsed against its DTD first. Omitted start and end tags have to be filled in, inclusions resolved and entities expanded. The usual tool for that is OpenSP, a C++ program that you have to build or install separately. pysgml2xml does the same job with nothing but Python 3.8 or newer. It has no third-party packages and needs no network access.

## Example

This SGML document is valid against its DTD, although most end tags are left out. It uses the test DTD in `tests/data`.

```sgml
<!DOCTYPE report PUBLIC "-//pysgml2xml//DTD Test Report//EN" [
<!ENTITY % ISOpub PUBLIC "ISO 8879:1986//ENTITIES Publishing//EN">
%ISOpub;
]>
<title>Quarterly report
<section id=intro>
<title>Introduction
<para>Sales rose <emph style=bold>again</emph> &mdash; see the list below.
<list compact mark="*">
<item><para>First point
<item><para>Second point
</list>
```

`pysgml2xml in/ out/ -c tests/data/catalog` turns it into:

```xml
<?xml version="1.0" encoding="utf-8"?>
<!DOCTYPE report>
<report>
  <title>Quarterly report</title>
  <section id="intro">
    <title>Introduction</title>
    <para>Sales rose <emph style="bold">again</emph> — see the list below.</para>
    <list compact="compact" mark="*">
      <item>
        <para>First point</para>
      </item>
      <item>
        <para>Second point</para>
      </item>
    </list>
  </section>
</report>
```

Every omitted end tag is filled in, and `&mdash;` has become a real dash without any entity file. Unquoted attribute values are quoted, and `<list compact>` has become `compact="compact"`. In `report.csv` the file gets the status `OK`.

## Features

- **A validating SGML parser.** It checks each document against its DTD and fills in omitted start and end tags. It supports inclusions and exclusions, AND groups, `CDATA`/`RCDATA`/`EMPTY`/`ANY` declared content, and marked sections (`INCLUDE`, `IGNORE`, `CDATA`, `RCDATA`, also through parameter entities). It also handles `#CURRENT` and `#CONREF` attributes, values given without an attribute name, empty tags `<>` and `</>`, and the record-end rules of ISO 8879.
- **SGML Open catalogs** (TR9401) for finding DTDs and entities, with `PUBLIC`, `SYSTEM`, `DOCTYPE`, `ENTITY`, `SGMLDECL`, `DTDDECL`, `CATALOG` and `BASE` entries.
- **The ISO 8879 character entity sets are built in.** All 19 sets (`ISOlat1`, `ISOnum`, `ISOpub`, `ISOtech` and the others) are recognised by their public identifiers. Their SDATA entities become real Unicode characters without any entity files. You can map your own SDATA entities to characters with a small text file.
- **Clean XML output.** The output is UTF-8 with lower-case names (following `NAMECASE`). Comments and processing instructions are kept, and element content is indented. Mixed content is preserved exactly.
- **A second check of the result.** You can map each SGML DTD to an XML DTD. The XML then refers to that DTD, and pysgml2xml validates it. This catches constructs that were valid in SGML but are not allowed by the XML DTD. Without a map, the XML is checked for well-formedness.
- **Built for batches.** It converts a whole directory tree, using all CPU cores. You get a CSV report with one row per file, a summary, and a log for each file that needs attention. On a recent Mac, using all cores, a 700 MB folder of documents and their images converted in 16 seconds.

## pysgml2xml or OpenSP?

OpenSP is the reference SGML parser, and for many uses it is the better choice.

**Choose pysgml2xml if:**

- **You cannot or do not want to install software.** pysgml2xml only needs Python, which many machines already have. OpenSP is a C++ program. On Linux it is one package, but on a locked-down Windows workstation it can be hard to get.
- **You want a complete conversion, not just a parser.** With OpenSP, you build the rest yourself: Unicode for the ISO entity sets, a second check of the XML, DOCTYPEs and paths to images, batch processing and a report. pysgml2xml does all of that in one run.
- **You want to read or change the code.** The converter is one Python file.

**Choose OpenSP if:**

- **Speed matters.** Per document, OpenSP is much faster: on a 2.3 MB test document, on one CPU core, OpenSP took 0.07 seconds and pysgml2xml 1.2 seconds, about 15 times as long. pysgml2xml makes up much of that by converting several files at once on all CPU cores, so for converting an archive it hardly matters. For very large volumes, or conversions that run every day, it can.
- **Your documents use SGML features that pysgml2xml does not support** (see [Limitations](#limitations)), or you need the exact behaviour of the reference implementation.
- **You use tools built on OpenSP**, such as OpenJade.
- **You want to use it commercially.** OpenSP's license allows that. pysgml2xml's license does not, unless you have permission.

OpenSP's last release dates from 2005, but Linux distributions still maintain it. If it is installed, the tests in this repository compare pysgml2xml with it.

## Installation

```
pip install .
```

This installs the `pysgml2xml` command. You can also run it from a checkout without installing it:

```
python -m pysgml2xml ...
```

The converter is a single file. If you copy `pysgml2xml/core.py` and `pysgml2xml/iso8879_unicode.tsv` to the same folder, `python core.py ...` works too.

## Quick start

```
pysgml2xml sgml-in/ xml-out/ -c path/to/catalog
```

- `sgml-in/` is a directory with SGML documents, searched recursively, or a single file. Every file with a `<!DOCTYPE` declaration counts as a document, whatever its extension. Files that are already XML are skipped.
- `xml-out/` gets the XML files in the same folder structure, plus `report.csv`, `summary.txt` and a `.log` file for each document with messages. It must not be inside the input directory.
- `-c` names an SGML catalog that resolves the DTD's public identifier. You can repeat it.

To see which DTDs your documents use:

```
pysgml2xml sgml-in/ --doctypes
```

## Results

Each document gets one of three statuses in `report.csv`:

| Status | Meaning |
|---|---|
| `OK` | Valid SGML, and the XML passed its check. |
| `REVIEW` | Converted, but look at the log. For example, an SDATA entity had no Unicode replacement, a data entity file (such as an image) was not found, there was no XML DTD mapping, or the parser gave warnings. |
| `ERROR` | The SGML is invalid, the DTD was not found, or the XML failed validation. The XML is still written when possible, so you can inspect it. |

`report.csv` has these columns: `file`, `status`, `sgml_errors`, `sgml_warnings`, `unknown_sdata`, `unresolved_entities`, `dtd_mapping`, `xml_check`, `xml_errors`, `output` and `log`. The command exits with code 1 if any document has the status `ERROR`.

## Options

| Option | Purpose |
|---|---|
| `-c`, `--catalog FILE` | SGML Open catalog. Repeatable. |
| `-s`, `--sgmldecl FILE` | SGML declaration, if no catalog points to one. Only `NAMECASE` and the name-character settings are used. |
| `-m`, `--dtd-map FILE` | Maps SGML DTDs to XML DTDs (see below). |
| `-D`, `--search-dir DIR` | Extra directory to look in for DTDs and entity files. Repeatable. |
| `--sdata-map FILE` | Replacements for SDATA entities that are not in the ISO sets. |
| `--input-encoding ENC` | Encoding of the SGML files. The default is `iso-8859-1`; a UTF-8 byte order mark is detected automatically. |
| `--no-indent` | Do not add line breaks and indentation between elements. |
| `-j`, `--jobs N` | Number of files to convert at the same time. The default is the number of CPU cores. |
| `--entity-table FILE` | Use a different table for the ISO entity sets. |
| `--doctypes` | Only list the DTDs in use, then stop. |

### DTD map

One line per SGML DTD: the SGML identifier, the XML DTD file and, optionally, the public identifier to put in the XML. Separate the three with `|`. Relative paths are relative to the map file. As the SGML identifier you can use a public identifier, `SYSTEM:<file name>` for documents that only give a system identifier, or `*` for all other documents.

```
# SGML DTD identifier                  | XML DTD file       | XML public identifier
-//Example//DTD Manual//EN             | xml/manual-xml.dtd | -//Example//DTD Manual XML//EN
SYSTEM:letter.dtd                      | xml/letter-xml.dtd
```

### SDATA map

One line per entity: the SDATA text exactly as declared in the DTD, a tab, and the replacement. Write the replacement as text or as code points (`U+2192`, several separated by spaces).

```
[logo]	U+25C6
[check]	✓
```

## Limitations

- `SHORTREF`/`USEMAP` declarations are skipped with a warning. NET-enabling start tags (`<tag/text/`) are reported as errors. `RANK`, `SUBDOC`, `LINK`, `CONCUR` and `DATATAG` are not supported.
- Only a few settings of the SGML declaration are read: `NAMECASE` and the extra name characters. Everything else uses the reference concrete syntax.
- AND groups with more than five members are checked approximately.
- Next to included elements in mixed content, the handling of record ends can differ from OpenSP. This only affects line breaks in the text. The test document `inclusion-re.sgm` shows a case.
- If the file of an external data entity (an image, say) cannot be found, its system identifier is copied unchanged and the document gets the status `REVIEW`.

## Tests

```
python -m unittest discover -s tests -v
```

The tests convert the documents in `tests/data/docs` and compare the result with `tests/expected`. All test DTDs and documents were written for this project. If OpenSP's `onsgmls` is installed (on Debian and Ubuntu: `apt install opensp`), each valid document is also parsed by OpenSP. The element structure, attributes, data and processing instructions must then be identical to OpenSP's output. Known differences are marked as expected failures.

After an intended change in the output, regenerate the expected files with `python tests/test_conversion.py --update`, and review the differences before committing them.

## License

pysgml2xml is licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE). You may use, change and share it for any noncommercial purpose. That includes personal use, research, education, charitable organisations and government institutions. Commercial use needs separate permission from the author. To ask for it, open an issue in this repository.

This is a source-available license, not an OSI-approved open-source license.

Copyright (c) 2026 Florian Feenstra.

The entity table `iso8879_unicode.tsv` lists the names in the ISO 8879 entity sets with their Unicode code points. They were taken from the XML versions of those sets in Debian's `sgml-data` package.
