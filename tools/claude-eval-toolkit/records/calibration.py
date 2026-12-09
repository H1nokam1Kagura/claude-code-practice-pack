"""Score a judge against held-out human labels without manufacturing agreement.

Accepts adjudicated human items (item_id, verdict pass|fail, provenance "human", reviewer,
evidence_ref, split "holdout", rubric_version) and judge predictions (item_id, verdict,
judge_model, rubric_version; a judge may abstain with "insufficient_information"). The policy is
declared before the run: frozen_before_run, rubric_version, development_ids, minimum_items,
minimum_kappa, maximum_false_pass_rate. The flag is an attestation, not proof of preregistration.

Missing or abstaining items stay visible and prevent a pass. Duplicate items and mixed judges are
refused. Kappa, the false-pass rate and the confusion matrix are reported together, because any one
of them alone can look good on a judge that is useless. Human identity is not authenticated here.
"""

from __future__ import annotations

import math
from collections import Counter

from contract import digest


def calibrate(labels, predictions, policy):
    """One verdict per independent item. Repeated ratings are not independent samples.

    This validates declared provenance, not the identity of a purported human reviewer.
    It measures the judge, not the system being judged. Disagreement is retained.
    """
    if not labels:
        raise ValueError("no human labels")
    if policy.get("frozen_before_run") is not True or not policy.get("rubric_version"):
        raise ValueError("predeclared calibration policy required")
    if type(policy.get("minimum_items")) is not int or policy["minimum_items"] < 2:
        raise ValueError("minimum_items must be an integer >= 2")
    for key, lower, upper in (
        ("minimum_kappa", -1, 1),
        ("maximum_false_pass_rate", 0, 1),
    ):
        value = policy.get(key)
        if (
            type(value) not in (int, float)
            or not math.isfinite(value)
            or not lower <= value <= upper
        ):
            raise ValueError("invalid calibration threshold: " + key)
    if set(policy.get("development_ids", [])) & {r["item_id"] for r in labels}:
        raise ValueError("development/holdout contamination")
    truth = {}
    seen = set()
    for r in labels:
        if r["item_id"] in truth:
            raise ValueError("duplicate human item: aggregate adjudication explicitly")
        if (
            r.get("provenance") != "human"
            or not r.get("reviewer")
            or not r.get("evidence_ref")
        ):
            raise ValueError("human provenance and source required")
        if (
            r.get("split") != "holdout"
            or r.get("rubric_version") != policy["rubric_version"]
        ):
            raise ValueError("wrong split or rubric")
        if r.get("verdict") not in ("pass", "fail"):
            raise ValueError("unresolved human label")
        truth[r["item_id"]] = r["verdict"]
    matrix = Counter()
    missing = set(truth)
    abstentions = []
    disagreements = []
    models = set()
    for r in predictions:
        key = r["item_id"]
        if key in seen or key not in truth:
            raise ValueError("duplicate or unexpected prediction")
        seen.add(key)
        missing.discard(key)
        if r.get("rubric_version") != policy["rubric_version"] or not r.get(
            "judge_model"
        ):
            raise ValueError("prediction provenance mismatch")
        models.add(r["judge_model"])
        pred = r.get("verdict")
        if pred == "insufficient_information":
            abstentions.append(key)
            continue
        if pred not in ("pass", "fail"):
            raise ValueError("invalid judge verdict")
        matrix[(truth[key], pred)] += 1
        if truth[key] != pred:
            disagreements.append(key)
    if len(models) > 1:
        raise ValueError(
            "calibrate each judge separately; do not pool model identities"
        )
    n = sum(matrix.values())
    agreement = sum(matrix[(x, x)] for x in ("pass", "fail")) / n if n else None
    pe = (
        sum(
            sum(v for (a, b), v in matrix.items() if a == x)
            * sum(v for (a, b), v in matrix.items() if b == x)
            for x in ("pass", "fail")
        )
        / (n * n)
        if n
        else None
    )
    kappa = (agreement - pe) / (1 - pe) if pe is not None and pe < 1 else None
    failures = sum(v for (a, b), v in matrix.items() if a == "fail")
    false_pass_rate = matrix[("fail", "pass")] / failures if failures else None
    problems = []
    if missing or abstentions:
        problems.append("missing or abstaining predictions")
    if n < policy["minimum_items"]:
        problems.append("insufficient held-out items")
    if set(truth.values()) != {"pass", "fail"}:
        problems.append("both human classes required")
    if kappa is None:
        problems.append("kappa undefined")
    bad = (kappa is not None and kappa < policy["minimum_kappa"]) or (
        false_pass_rate is not None
        and false_pass_rate > policy["maximum_false_pass_rate"]
    )
    return {
        "verdict": "inconclusive" if problems else "fail" if bad else "pass",
        "policy_hash": digest(policy),
        "n": n,
        "agreement": agreement,
        "kappa": kappa,
        "false_pass_rate": false_pass_rate,
        "missing": sorted(missing),
        "abstentions": abstentions,
        "disagreements": disagreements,
        "issues": problems,
        "matrix": {a + "->" + b: v for (a, b), v in matrix.items()},
        "provenance": "human labels are attested, not independently authenticated",
    }
