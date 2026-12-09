"""Verbatim vendored modules from NVlabs/Skill2Env (Apache-2.0).

This __init__.py is OURS, not upstream's -- it exists only so `axes`, `models` and `prompts`
import as a package with their relative imports intact. Every other .py here is byte-identical
to the pinned upstream commit (see ../UPSTREAM.json; ../check_vendor.py enforces it).

`validation.py` is REFERENCE ONLY and does not import: it depends on upstream's
`task_config.py`, which needs the `harbor` and `pydantic` packages we deliberately did not
vendor. The parts of it we use live, modified, in ../adapted/gates.py.
"""
