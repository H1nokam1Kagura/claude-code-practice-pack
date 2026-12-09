"""Hold the vendored Skill2Env files to their pinned upstream bytes, and prove the gates work.

    python tools/claude-eval-toolkit/skill2env_vendor/check_vendor.py              # drift + smoke + gate tests
    python tools/claude-eval-toolkit/skill2env_vendor/check_vendor.py --self-test  # prove the drift check can fail

Exit 0 = clean. Exit 1 = a vendored file drifted, an import broke, or a gate misbehaved.
Stdlib only, so it runs anywhere the rest of this toolkit runs.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))


def drift(root: Path) -> list[str]:
    lock = json.loads((HERE / "UPSTREAM.json").read_text(encoding="utf-8"))
    errors = []
    for relative, entry in lock["files"].items():
        path = root / relative
        if not path.is_file():
            errors.append(f"missing vendored file: {relative}")
            continue
        actual = hashlib.sha256(path.read_bytes()).hexdigest()
        if actual != entry["sha256"]:
            errors.append(
                f"{relative} drifted from {lock['commit'][:12]}: sha256 {actual[:12]} != "
                f"{entry['sha256'][:12]} -- re-vendor from upstream, never hand-edit (edits go in adapted/)"
            )
    return errors


def smoke() -> list[str]:
    """The verbatim modules import and render the planner brief with no third-party packages."""
    errors = []
    try:
        from upstream.axes import ARCHETYPE_EXAMPLES, PRIMARY_VERIFIER_PATTERN_EXAMPLES
        from upstream.models import SkillBundle
        from upstream.prompts import workflow_analysis_prompt
    except Exception as exc:  # noqa: BLE001 -- any import failure is the finding
        return [f"vendored modules do not import: {exc!r}"]
    bundle = SkillBundle(
        id="smoke", provider="local", source_path="skills/smoke", root=HERE,
        entry_document="SKILL.md", name="smoke", description="smoke", license="Apache-2.0",
        files=[], digest="0" * 64,
    )
    brief = workflow_analysis_prompt(bundle=bundle, max_workflows=3)
    for marker in ("Layer 1", "Layer 2", "planted_defects", "verifier_strategy", "at most 3"):
        if marker not in brief:
            errors.append(f"planner brief is missing {marker!r}")
    if "adversarial_corpus" not in PRIMARY_VERIFIER_PATTERN_EXAMPLES or not ARCHETYPE_EXAMPLES:
        errors.append("axes catalogs are not what the vendored prompts expect")
    return errors


def gate_tests() -> list[str]:
    from unittest import mock

    from adapted.gates import acceptance_gate, scan_for_leaks

    errors = []
    cases = [
        ("oracle full, nop zero", {"a": 1, "b": 1}, {"a": 0, "b": 0}, True),
        ("do-nothing earns partial credit", {"a": 1, "b": 1}, {"a": 0, "b": 0.5}, False),
        ("oracle short of full credit", {"a": 1, "b": 0.9}, {"a": 0, "b": 0}, False),
        ("scalar rewards", 1, 0, True),
    ]
    for label, oracle, nop, expected in cases:
        if acceptance_gate(oracle, nop).admitted is not expected:
            errors.append(f"acceptance_gate wrong on: {label}")
    # Out-of-range or non-numeric leaves are malformed rewards, never cancelled out or dropped.
    for label, oracle, nop in (
        ("no numbers", {"note": "no numbers"}, 0),
        ("negative NOP leaf cancels a full-credit one", 1, [1, -1]),
        ("oracle leaf above 1", {"a": 1, "b": 2}, 0),
        ("string leaf beside a number", {"passed": 1, "failed": "0"}, 0),
        ("string leaf in the NOP", 1, {"a": 0, "b": "1"}),
        ("boolean leaf", {"a": True}, 0),
    ):
        try:
            acceptance_gate(oracle, nop)
            errors.append(f"acceptance_gate accepted a malformed reward instead of raising: {label}")
        except ValueError:
            pass

    with tempfile.TemporaryDirectory() as tmp:
        public = Path(tmp)
        (public / "workbook.csv").write_text("line,amount\nfee,1200\n", encoding="utf-8")
        if scan_for_leaks(public, private_names={"expected.json"}, private_tokens=["987654"]):
            errors.append("scan_for_leaks flagged a clean tree")
        (public / "expected.json").write_text("{}", encoding="utf-8")
        (public / "notes.md").write_text("the answer is 987654", encoding="utf-8")
        found = scan_for_leaks(public, private_names={"expected.json"}, private_tokens=["987654"])
        want = {"private material is solver-visible: expected.json",
                "solver-visible file contains a private token: notes.md"}
        if sorted(found) != sorted(want):
            errors.append(f"scan_for_leaks findings are not exactly the leaked file and the token: {found}")

    with tempfile.TemporaryDirectory() as tmp:
        public = Path(tmp)
        # a token after an invalid UTF-8 byte in the SAME read used to come back clean
        (public / "bad.bin").write_bytes(b"prefix \xff\xfe then the answer 987654\n")
        if not any("bad.bin" in f for f in scan_for_leaks(public, private_names=(), private_tokens=["987654"])):
            errors.append("scan_for_leaks certified an undecodable file containing a token as clean")
    with tempfile.TemporaryDirectory() as tmp:
        public = Path(tmp)
        token = "T" * 300 + "-private-path"
        (public / "long.txt").write_text("x" * (64 * 1024 - 280) + token + "\n", encoding="utf-8")
        if not scan_for_leaks(public, private_names=(), private_tokens=[token]):
            errors.append("scan_for_leaks missed a long token crossing a read boundary")
    with tempfile.TemporaryDirectory() as tmp:
        public = Path(tmp)
        (public / "notes.txt").write_text("harmless", encoding="utf-8")
        # a link in the public tree may point anywhere; it is reported, never skipped
        real = Path.is_symlink
        with mock.patch.object(Path, "is_symlink", lambda self: self.name == "notes.txt" or real(self)):
            if not any("link" in f for f in scan_for_leaks(public, private_names=(), private_tokens=["x"])):
                errors.append("scan_for_leaks skipped a symlink instead of reporting it")
    return errors


def self_test() -> int:
    """The drift check must fail on a one-byte change, or it proves nothing."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        shutil.copytree(HERE / "upstream", root / "upstream")
        if drift(root):
            print("SELF-TEST FAIL: pristine copy reported as drifted")
            return 1
        target = root / "upstream" / "prompts.py"
        target.write_bytes(target.read_bytes().replace(b"\n", b"\r\n", 1))
        if not drift(root):
            print("SELF-TEST FAIL: a one-byte CRLF change went undetected")
            return 1
    print("self-test ok: drift check passes pristine bytes and fails a one-byte change")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--self-test", action="store_true")
    if parser.parse_args().self_test:
        return self_test()
    errors = drift(HERE) + smoke() + gate_tests()
    for error in errors:
        print(f"FAIL {error}")
    if not errors:
        print("ok: vendored files match the pinned commit; imports, planner brief and gates behave")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
