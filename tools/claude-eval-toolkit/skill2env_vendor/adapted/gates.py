# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# MODIFIED FILE (Apache-2.0 s.4(b)). Derived from skill2env/validation.py in NVlabs/Skill2Env at
# commit 9beb0b64a70290f862c8374bbef21f2ac88992ab. Changes from upstream:
#   - kept verbatim: reward_passes, reward_mean;
#   - changed: _numeric_leaves now raises on a leaf that is not a finite number in [0, 1]
#     (upstream silently drops non-numeric leaves and accepts negatives, so a malformed or
#     cancelling reward could pass); _text_file_matches now scans bytes, keeps an overlap of the
#     longest token, and reports an unreadable file as a finding instead of "no match";
#   - changed: scan_for_leaks reports symlinks in the public tree instead of skipping them;
#   - removed: TaskPostChecker's Harbor structure / task.toml / bash -n / Dockerfile checks,
#     which assume a Harbor task directory we do not produce;
#   - generalised: the privileged-material scan now takes the private names and private tokens
#     as arguments instead of a Harbor layout and a SkillBundle (scan_for_leaks);
#   - added: acceptance_gate(), the oracle/do-nothing rule. Upstream does not implement it in
#     this repository -- validation.py defers to "the Harbor Oracle/NOP acceptance run", and the
#     rule itself is stated only in prompts.py's creator brief. This is our implementation of
#     that stated rule, with no Harbor dependency.

"""Case-acceptance gates for generated eval cases, independent of any task runner.

A generated case is admitted only if the reference answer earns full credit AND a do-nothing
answer earns none. The second half is the point on this stack: a grader that gives credit to an
empty or no-op answer is reporting absence as success, and every case graded by it is suspect.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence


def reward_passes(value: Any) -> bool:
    """True when every numeric reward leaf equals 1 (a full pass)."""
    leaves = list(_numeric_leaves(value))
    if not leaves:
        raise ValueError("reward contains no numeric values")
    return all(math.isclose(item, 1.0, abs_tol=1e-9) for item in leaves)


def reward_mean(value: Any) -> float:
    """Mean over numeric reward leaves; used to gate NOP free partial credit."""
    leaves = list(_numeric_leaves(value))
    if not leaves:
        raise ValueError("reward contains no numeric values")
    return sum(leaves) / len(leaves)


@dataclass
class GateResult:
    admitted: bool
    oracle_full_credit: bool
    nop_credit: float
    reasons: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def acceptance_gate(oracle_reward: Any, nop_reward: Any) -> GateResult:
    """Admit a case only if the oracle earns 1 everywhere and the do-nothing answer earns 0.

    Rewards are a number, or a dict/list of numbers in [0, 1] (graded metrics). Any NOP credit
    on ANY metric rejects the case -- upstream's contract is "the pristine environment must earn 0
    on every metric", so it is checked leaf by leaf, never as a mean that a negative leaf could
    cancel. A reward with no numeric leaves, or with a leaf that is not a finite number in [0, 1],
    raises: a malformed result is an instrument failure, never a pass or a fail.
    """
    reasons: List[str] = []
    oracle_ok = reward_passes(oracle_reward)
    nop_leaves = list(_numeric_leaves(nop_reward))
    if not nop_leaves:
        raise ValueError("reward contains no numeric values")
    nop = sum(nop_leaves) / len(nop_leaves)
    nop_zero = all(leaf == 0 for leaf in nop_leaves)
    if not oracle_ok:
        reasons.append("reference answer does not earn full credit: case unsolvable or grader wrong")
    if not nop_zero:
        reasons.append(f"do-nothing answer earns credit ({nop:.3f}): grader rewards absence")
    return GateResult(
        admitted=oracle_ok and nop_zero,
        oracle_full_credit=oracle_ok,
        nop_credit=nop,
        reasons=reasons,
    )


def scan_for_leaks(
    public_root: Path,
    *,
    private_names: Iterable[str],
    private_tokens: Sequence[str] = (),
) -> List[str]:
    """Report anything in the solver-visible tree that would leak the answer or the grader.

    `private_names` are file or directory names that must never appear under `public_root`
    (for us: the expected answer, the grader, the reference solution). `private_tokens` are
    strings that must not occur inside any public text file (for us: an expected figure, a
    source path, a content digest). Returns one message per finding; empty means clean.
    """
    public_root = public_root.resolve()
    names = {name.casefold() for name in private_names}
    tokens = [token for token in private_tokens if token]
    findings: List[str] = []
    for path in sorted(public_root.rglob("*")):
        relative = path.relative_to(public_root)
        if any(part.casefold() in names for part in relative.parts):
            findings.append(f"private material is solver-visible: {relative.as_posix()}")
            continue
        if path.is_symlink():
            # A link can expose anything, inside the tree or out of it. It is not followed and
            # not skipped: it is reported, and the tree is not certified clean.
            findings.append(f"solver-visible link cannot be certified (not scanned): {relative.as_posix()}")
            continue
        if not path.is_file() or not tokens:
            continue
        result = _text_file_matches(path, tokens)
        if result is None:
            findings.append(f"solver-visible file could not be read, so it is not certified clean: "
                            f"{relative.as_posix()}")
        elif result:
            findings.append(f"solver-visible file contains a private token: {relative.as_posix()}")
    return findings


def _numeric_leaves(value: Any) -> Iterable[float]:
    """Every leaf of a reward. A leaf must be a finite number in [0, 1]; anything else -- a
    string, a boolean, None, a negative or an over-1 value -- raises rather than being dropped,
    because a dropped or cancelling leaf is how a malformed reward passes."""
    if isinstance(value, bool) or value is None or isinstance(value, str):
        raise ValueError(f"reward leaf {value!r} is not a number")
    if isinstance(value, (int, float)):
        number = float(value)
        if not math.isfinite(number) or not 0.0 <= number <= 1.0:
            raise ValueError(f"reward leaf {value!r} is not a finite number in [0, 1]")
        yield number
    elif isinstance(value, dict):
        for item in value.values():
            yield from _numeric_leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from _numeric_leaves(item)
    else:
        raise ValueError(f"reward leaf of type {type(value).__name__} is not a number")


def _text_file_matches(path: Path, tokens: Sequence[str]) -> Any:
    """True if any token occurs (ASCII case-insensitively), False if none does, None if the file could
    not be read -- which is never reported as clean. Scans BYTES, so an invalid UTF-8 sequence
    cannot hide a token beside it, and keeps an overlap one byte shorter than the longest token,
    so no token is split unseen across a read boundary."""
    needles = [token.encode("utf-8").lower() for token in tokens]
    keep = max(len(n) for n in needles) - 1
    overlap = b""
    try:
        with path.open("rb") as handle:
            while chunk := handle.read(64 * 1024):
                value = overlap + chunk.lower()
                if any(n in value for n in needles):
                    return True
                overlap = value[-keep:] if keep else b""
    except OSError:
        return None
    return False
