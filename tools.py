"""Tool handlers.

Contract: every handler takes ``(args: dict, **kwargs)`` and returns a JSON
*string*, including on failure. Nothing is raised into the agent loop.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from .carto.errors import CartoError
from .carto.indexer import open_store
from .carto.maps import clamp_budget, render_map
from .carto.paths import apply_root_error, pick_root
from .carto.query import find_definitions, find_references
from .carto.rename import apply_rename, plan_rename
from .carto.settings import Settings

logger = logging.getLogger(__name__)

_SETTINGS: Settings | None = None


def configure(settings: Settings) -> None:
    """Install the settings ``register()`` derived from the Hermes config."""
    global _SETTINGS
    _SETTINGS = settings


def _error(message: str, hint: str) -> str:
    return json.dumps({"error": message, "hint": hint})


def _root_and_settings(args: dict, **kwargs):
    settings = _SETTINGS or Settings()
    return pick_root(settings, args.get("path")), settings


def code_map(args: dict, **kwargs) -> str:
    """Return a byte-budgeted symbol outline of the repository at ``args["path"]``."""
    try:
        root, settings = _root_and_settings(args, **kwargs)
        raw_budget = args.get("budget")
        if raw_budget not in (None, ""):
            try:
                int(raw_budget)
            except (TypeError, ValueError):
                return _error("budget must be an integer", "pass budget=<characters>")
        budget = clamp_budget(raw_budget, settings.default_map_budget)
        store = open_store(root, settings)
        try:
            text, info = render_map(store, root, budget, args.get("subpath"))
        finally:
            store.close()
        return json.dumps({"root": str(root), "text": text, **info})
    except CartoError as exc:
        return _error(str(exc), "pass path=<existing directory> or set the plugin roots config")
    except Exception as exc:  # noqa: BLE001 - a handler must never raise
        logger.exception("code_map failed")
        return _error(f"code_map failed: {exc}", "check the arguments and try again")


def _limit(value, default: int, high: int = 500) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(1, min(high, number))


def _flag(value) -> bool:
    """Accept only explicit truthy booleans; a string such as ``"false"`` is false."""
    return value is True or value == 1 or (isinstance(value, str) and value.strip().lower() == "true")


def _host_write_guard(path: str) -> str | None:
    """Return Hermes's write-denial message for *path*, refusing when unavailable.

    The import is deliberately lazy: the standalone ``carto`` library and its
    tests must not depend on Hermes. A missing or failing host guard fails
    closed, because an apply without the guard could rewrite a protected file.
    """
    try:
        from agent.file_safety import get_write_denied_error
    except Exception:  # noqa: BLE001 - a missing host module must refuse writes
        return "host write-safety check unavailable"
    try:
        return get_write_denied_error(path)
    except Exception as exc:  # noqa: BLE001 - a failed check must not allow the write
        return f"host write-safety check failed ({exc})"


def symbol_find(args: dict, **kwargs) -> str:
    """Find where a symbol is defined, with exact/prefix/fuzzy matching."""
    try:
        name = str(args.get("name") or "").strip()
        if not name:
            return _error("name is required", "pass name=<symbol name>")
        root, settings = _root_and_settings(args, **kwargs)
        store = open_store(root, settings)
        try:
            definitions = find_definitions(
                store,
                name,
                kind=args.get("kind") or None,
                limit=_limit(args.get("limit"), 50),
                mode=str(args.get("mode") or "exact"),
            )
        finally:
            store.close()
        return json.dumps({"query": name, "definitions": definitions, "count": len(definitions)})
    except CartoError as exc:
        return _error(str(exc), "check the name; mode is exact, prefix or fuzzy")
    except Exception as exc:  # noqa: BLE001 - a handler must never raise
        logger.exception("symbol_find failed")
        return _error(f"symbol_find failed: {exc}", "check the arguments and try again")


def symbol_refs(args: dict, **kwargs) -> str:
    """List references to a name: AST-precise for Python, on-disk scan elsewhere."""
    try:
        name = str(args.get("name") or "").strip()
        if not name:
            return _error("name is required", "pass name=<symbol name>")
        root, settings = _root_and_settings(args, **kwargs)
        store = open_store(root, settings)
        try:
            refs, meta = find_references(
                store,
                name,
                limit=_limit(args.get("limit"), 100),
                include_attributes=_flag(args.get("include_attributes")),
            )
        finally:
            store.close()
        return json.dumps(
            {
                "name": name,
                "refs": refs,
                "count": meta["count"],
                "truncated": meta["truncated"],
                "scanned_files": meta["scanned_files"],
            }
        )
    except CartoError as exc:
        return _error(str(exc), "check the name and the path")
    except Exception as exc:  # noqa: BLE001 - a handler must never raise
        logger.exception("symbol_refs failed")
        return _error(f"symbol_refs failed: {exc}", "check the arguments and try again")


def symbol_rename(args: dict, **kwargs) -> str:
    """Rename a Python symbol across the repo; dry run unless ``dry_run`` is false."""
    try:
        old = str(args.get("old") or "").strip()
        new = str(args.get("new") or "").strip()
        if not old or not new:
            return _error("old and new are required", "pass old=<current name> new=<new name>")
        applied = args.get("dry_run") is False
        root, settings = _root_and_settings(args, **kwargs)
        if applied:
            denial = apply_root_error(root, settings, session_dir=Path.cwd())
            if denial:
                return _error(
                    denial,
                    "configure roots or run from the directory; dry runs may use any path",
                )
        store = open_store(root, settings)
        try:
            plan = plan_rename(
                root,
                store,
                settings,
                old,
                new,
                include_attributes=_flag(args.get("include_attributes")),
            )
            if applied:
                apply_rename(root, store, plan, settings, write_guard=_host_write_guard)
        finally:
            store.close()
        return json.dumps(
            {
                "old": old,
                "new": new,
                "dry_run": not applied,
                "applied": applied,
                "files_changed": len(plan.files),
                "replacements": plan.replacements,
                "diff": plan.diff,
                "warnings": plan.warnings,
                "forced_attributes": plan.forced_attributes,
            }
        )
    except CartoError as exc:
        return _error(
            str(exc),
            "rename supports Python only; dry_run defaults to true; apply is limited "
            "to configured roots and the session directory",
        )
    except Exception as exc:  # noqa: BLE001 - a handler must never raise
        logger.exception("symbol_rename failed")
        return _error(f"symbol_rename failed: {exc}", "check the arguments and try again")
