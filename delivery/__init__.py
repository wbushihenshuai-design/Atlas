"""Delivery package: M1 install/upgrade/rollback, signing, soak, multi-DB backup.

The modules here import each other by *flat* sibling names (``from atlasctl import
...``, ``from soak import ...``) because two execution modes must both work:

* ``python delivery/atlasctl.py`` / ``python delivery/soak.py`` — script mode, where
  ``sys.path[0]`` is already ``delivery/``;
* ``import delivery.signing`` (services, deploy, probes) — package mode, where only
  the repo root is on ``sys.path`` and a flat ``atlasctl``/``soak`` would not resolve.

Adding this directory to ``sys.path`` once at package import time makes the flat
imports work in both modes without rewriting every module. Scratch name avoidance:
``atlasctl``/``soak``/``signing`` are unique inside this repo.
"""
from __future__ import annotations

import sys as _sys
from pathlib import Path as _Path

_PKG_DIR = str(_Path(__file__).resolve().parent)
if _PKG_DIR not in _sys.path:
    _sys.path.insert(0, _PKG_DIR)