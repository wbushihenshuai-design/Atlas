"""Generate norm_tables.go for internal/toolslogic (NFKC + str.lower tables).

Run from the repo root:  python internal/toolslogic/testdata/gen_tables.py

Go's standard library has no Unicode normalization and go.mod is stdlib-only,
so the tables are generated from the SAME CPython unicodedata (15.0.0) the
Python owner (services/tools/sandbox.py dangerous_command_reason) uses:

  - compatDecomp: fully recursively-expanded NFKC decompositions (compatibility
    AND canonical; Hangul syllables are algorithmic and omitted).
  - combiningClass: canonical combining classes (ccc != 0).
  - composePair: canonical composition pairs, derived with Python's own NFC as
    the oracle (NFC(a+b) == cp) — the UAX #15 composition exclusions. NFKC's
    composition step is the same canonical composition as NFC's.
  - lowerMap: the FULL per-character lowercase mapping chr(cp).lower() (may
    expand to several runes, e.g. U+0130 -> i + combining dot above). The only
    context-dependent lowercase in Unicode SpecialCasing is Greek final sigma,
    handled algorithmically in Go using the two sets below.
  - casedSet / caseIgnorableSet: derived EMPIRICALLY from CPython str.lower()'s
    final-sigma behavior, not from a property table:
      cased(X)          <=>  ("aΣ"+X).lower()[1] == "σ"
      ignorable(X)      <=>  non-cased X and ("aΣ"+X+"b").lower()[1] == "σ"
    (a preceding cased char makes Σ final unless a following non-ignorable
    cased char blocks it; case-ignorable chars are skipped on both sides).
    CPython checks case-ignorability BEFORE casedness: U+02B0..02C1 are both
    Lowercase and Case_Ignorable, and behave as ignorable ("aΣʰ" -> "aςʰ").
    The generator cross-checks cased() against islower|isupper|istitle minus
    ignorable() against the Unicode category definition (Mn/Me/Cf/Lm/Sk plus
    the Word_Break MidLetter/MidNumLet/Single_Quote characters).

Regenerating this file is reproducible; alignment is pinned by
probe_toolslogic.py outputs hardcoded in the toolslogic tests.
"""
from __future__ import annotations

import subprocess
import unicodedata
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "norm_tables.go"
HANGUL_BASE = 0xAC00
HANGUL_END = 0xD7A3

MID_LETTER = {0x003A, 0x00B7, 0x0387, 0x055F, 0x05F4, 0x2027, 0xFE13, 0xFE55, 0xFF1A}
MID_NUM_LET = {0x002E, 0x2018, 0x2019, 0x2024, 0xFE52, 0xFF07, 0xFF0E}
SINGLE_QUOTE = {0x0027}


def hangul(cp: int):
    if HANGUL_BASE <= cp <= HANGUL_END:
        s = cp - HANGUL_BASE
        l = 0x1100 + s // 588
        v = 0x1161 + (s % 588) // 28
        t = 0x11A7 + s % 28
        return [l, v] + ([t] if s % 28 else [])
    return None


def direct_parts(cp: int):
    d = unicodedata.decomposition(chr(cp))
    if not d:
        return None
    parts = d.split()
    if parts[0].startswith("<"):
        parts = parts[1:]
    return [int(x, 16) for x in parts]


def expand(cp: int):
    h = hangul(cp)
    if h is not None:
        return h
    parts = direct_parts(cp)
    if parts is None:
        return None
    out = []
    for p in parts:
        sub = expand(p)
        out.extend(sub if sub is not None else [p])
    return out


def main():
    decomp = {}
    ccc = {}
    compose = {}
    lower = {}
    cased = {}
    ignorable = {}
    cased_mismatch = 0
    ignorable_mismatch = 0
    for cp in range(0x110000):
        ch = chr(cp)
        if hangul(cp) is None:
            e = expand(cp)
            if e is not None and e != [cp]:
                decomp[cp] = e
        c = unicodedata.combining(ch)
        if c:
            ccc[cp] = c
        parts = direct_parts(cp)
        if parts is not None and len(parts) == 2 and not unicodedata.decomposition(ch).startswith("<"):
            a, b = parts
            if unicodedata.normalize("NFC", chr(a) + chr(b)) == ch:
                compose[(a, b)] = cp
        low = ch.lower()
        if low != ch:
            lower[cp] = [ord(x) for x in low]
        # Empirical Cased / Case_Ignorable via final-sigma context.
        is_cased = ("aΣ" + ch).lower()[1] == "σ"
        if is_cased:
            cased[cp] = True
        else:
            if ("aΣ" + ch + "b").lower()[1] == "σ":
                ignorable[cp] = True
        # Cross-checks against the Unicode property definitions. CPython checks
        # case-ignorability BEFORE casedness (verified: "aΣʰ" -> "aςʰ" although
        # U+02B0 is both Lowercase and Case_Ignorable), so the effective cased
        # set is Cased minus Case_Ignorable.
        cat = unicodedata.category(ch)
        defined_ignorable = (cat in ("Mn", "Me", "Cf", "Lm", "Sk")
                             or cp in MID_LETTER or cp in MID_NUM_LET or cp in SINGLE_QUOTE)
        if is_cased != ((ch.islower() or ch.isupper() or ch.istitle()) and not defined_ignorable):
            cased_mismatch += 1
        if bool(ignorable.get(cp)) != defined_ignorable:
            ignorable_mismatch += 1

    assert cased_mismatch == 0, f"{cased_mismatch} cased mismatches vs islower|isupper|istitle"
    assert ignorable_mismatch == 0, f"{ignorable_mismatch} ignorable mismatches vs category definition"

    lines = [
        "// Code generated by testdata/gen_tables.py from CPython unicodedata "
        + unicodedata.unidata_version + "; DO NOT EDIT.",
        "",
        "package toolslogic",
        "",
        "// compatDecomp maps a rune to its fully expanded NFKC decomposition",
        "// (compatibility AND canonical). Hangul syllables (AC00..D7A3) decompose",
        "// algorithmically and are absent.",
        "var compatDecomp = map[rune][]rune{",
    ]
    for cp in sorted(decomp):
        seq = ", ".join(f"0x{p:04X}" for p in decomp[cp])
        lines.append(f"\t0x{cp:04X}: {{{seq}}},")
    lines += ["}", "", "// combiningClass holds the canonical combining classes (ccc != 0).",
              "var combiningClass = map[rune]uint8{"]
    for cp in sorted(ccc):
        lines.append(f"\t0x{cp:04X}: {ccc[cp]},")
    lines += ["}", "", "// composePair holds canonical composition pairs (UAX #15 exclusions removed",
              "// via the CPython NFC oracle). Hangul composition is algorithmic and absent.",
              "var composePair = map[[2]rune]rune{"]
    for (a, b) in sorted(compose):
        lines.append(f"\t{{0x{a:04X}, 0x{b:04X}}}: 0x{compose[(a, b)]:04X},")
    lines += ["}", "", "// lowerMap holds the full per-character str.lower() mapping (non-identity",
              "// only; may expand to several runes). Greek final sigma is contextual and",
              "// handled in pyLower via casedSet/caseIgnorableSet.",
              "var lowerMap = map[rune][]rune{"]
    for cp in sorted(lower):
        seq = ", ".join(f"0x{p:04X}" for p in lower[cp])
        lines.append(f"\t0x{cp:04X}: {{{seq}}},")
    lines += ["}", "", "// casedSet is the Unicode Cased property, derived empirically from CPython",
              "// str.lower() final-sigma behavior (see gen_tables.py).",
              "var casedSet = map[rune]bool{"]
    for cp in sorted(cased):
        lines.append(f"\t0x{cp:04X}: true,")
    lines += ["}", "", "// caseIgnorableSet is the Unicode Case_Ignorable property, derived empirically",
              "// from CPython str.lower() final-sigma behavior (see gen_tables.py).",
              "var caseIgnorableSet = map[rune]bool{"]
    for cp in sorted(ignorable):
        lines.append(f"\t0x{cp:04X}: true,")
    lines += ["}", ""]
    OUT.write_text("\n".join(lines), encoding="utf-8")
    subprocess.run(["gofmt", "-w", str(OUT)], check=True)
    print(f"wrote {OUT}: {len(decomp)} NFKC decompositions, {len(ccc)} combining classes, "
          f"{len(compose)} composition pairs, {len(lower)} lowercase mappings, "
          f"{len(cased)} cased, {len(ignorable)} case-ignorable "
          f"(unicodedata {unicodedata.unidata_version})")


if __name__ == "__main__":
    main()