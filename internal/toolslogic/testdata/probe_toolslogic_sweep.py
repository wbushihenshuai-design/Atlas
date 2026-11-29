"""Supplementary adversarial sweep: Go vs Python denylist + shlex + NFKC/lower.

Run from the repo root:
    python internal/toolslogic/testdata/probe_toolslogic_sweep.py > internal/toolslogic/testdata/probe_toolslogic_sweep.out.jsonl

sweep_test.go (TestSweepCrossLanguage) compares the capture against the Go
port. Fixed seeds (20260102 / 20260103) make it reproducible. The primary
alignment contract is the hardcoded pins from probe_toolslogic.py; this sweep
is a wide regression net (3990 shell strings + 4000 wide-Unicode strings).
"""
import json
import random
import shlex
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))
from services.tools.sandbox import dangerous_command_reason  # noqa: E402

rng = random.Random(20260102)
ATOMS = [
    "rm", "sudo", "su", "dd", "if=", "of=", "chmod", "777", "a+rwx", "mkfs", "mkfs.ext4",
    "reboot", "shutdown", "poweroff", "halt", "echo", "ls", "cat", "find", "-rf", "-r", "-f",
    "-R", "--recursive", "--force", "/", "~", "/tmp/x", "/dev/sda", ".", "..", "*", "?",
    " ", "  ", "\t", "\n", "\r", "\v", "\f", "\x1c", "\x1d", "\x85", "\xa0", "\u3000",
    "'", '"', "\\", "`", ";", "&", "|", "(", ")", "{", "}", "$", "=", "-", "_", ":", "#",
    "$IFS", "${IFS}", "$ifs", "${ifs}", "$'", "'$'", ":", ":(){", ":|:&",
    "ｒｍ", "－ｒｆ", "／", "𝐫𝐦", "𝐫𝐟", "Σ", "σ", "ς", "Α", "Ω", "ΟΔΟΣ", "İ", "ı", "ʰ",
    "\u0345", "\u200d", "\u0301", "é", "ﬀ", "²", "㍿", "ｶ", "Ⅻ", "ﬁ", "ǅ", "ẞ", "ᾈ", "Ω",
    "ＲＭ", "ｄｄ", "ｉｆ＝", "ａ＋ｒｗｘ", "７７７", "ｓｕｄｏ", "ｓｕ", "\u055f",
    "a", "b", "x", "1", "2", "0", "A", "Z", "RM", "SUDO", "SU", "DD", "IF=", "CHMOD",
    "r'm'", 'r"m"', "rm\\", "\\rm", "''", '""', "a b", "rm -rf /", "sudo su",
]

cases = []
for i in range(4000):
    n = rng.randint(0, 8)
    s = "".join(rng.choice(ATOMS) for _ in range(n))
    cases.append(s)
# targeted mutations of known-dangerous commands
for base in ["rm -rf /", "sudo su", "dd if=/dev/zero", "chmod -R 777 /", ":(){ :|:& };:"]:
    for sep in ["", " ", "\t", "\xa0", "\u3000", "\x1c", ";", "|", "&", "\n", "\\", "'", '"', "$IFS"]:
        for pos in range(len(base) + 1):
            cases.append(base[:pos] + sep + base[pos:])

seen = set()
for s in cases:
    if s in seen:
        continue
    seen.add(s)
    try:
        lexer = shlex.shlex(s, posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        lexer.commenters = ""
        toks = list(lexer)
        tok_out = {"ok": True, "tokens": toks}
    except ValueError as exc:
        tok_out = {"ok": False, "err": str(exc), "split": s.split()}
    print(json.dumps({"s": s, "reason": dangerous_command_reason(s), "shlex": tok_out}, ensure_ascii=False))

# wide-Unicode NFKC + lower sweep (validates the generated tables)
import unicodedata  # noqa: E402

rng2 = random.Random(20260103)
POOL = []
for cp in range(0x110000):
    if 0xD800 <= cp <= 0xDFFF:
        continue
    ch = chr(cp)
    cat = unicodedata.category(ch)
    if (unicodedata.decomposition(ch) or cat in ("Mn", "Me", "Cf", "Lm", "Sk", "Lt", "Lu", "Ll")
            or cp in (0x3A3, 0x130, 0x131, 0x55F, 0x2B0, 0x345)):
        POOL.append(ch)
for i in range(4000):
    n = rng2.randint(1, 10)
    s = "".join(rng2.choice(POOL) for _ in range(n))
    nfkc = unicodedata.normalize("NFKC", s)
    print(json.dumps({"norm": s, "nfkc": nfkc, "lower": nfkc.lower()}, ensure_ascii=False))