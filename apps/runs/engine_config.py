"""Immutable, non-secret engine identity captured when a Run is created.

Constructing an adapter reads local metadata only; it must never call a model.
Credentials are deliberately excluded: rotating a key does not change results.
"""
from copy import deepcopy
import hashlib
import json

from django.conf import settings

from adapters.engines.mock import EngineTechnicalError
from adapters.engines.protocols import get_engine
from adapters.engines.reference_bundle import ReferenceBundleError


VERSION_FIELDS = ("engine_version", "prompt_version", "rules_version")


def current_engine_snapshot(engine=None, *, snapshot=None):
    mode = settings.ENGINE_MODE
    if engine is None:
        engine = get_engine(snapshot=snapshot) if mode == "skill_openai" else get_engine()
    studio_snapshot = getattr(engine, "studio_snapshot", None)
    if mode == "skill_openai" and isinstance(studio_snapshot, dict):
        return deepcopy(studio_snapshot)
    config = {"engine_mode": mode}
    reference = {}
    if mode in ("openai", "skill_openai"):
        config.update(api_base=settings.CUSTOMS_AI_API_BASE, model=settings.CUSTOMS_AI_MODEL)
    if mode == "skill_openai":
        reference = {"reference": dict(engine.reference_identity)}
        config.update(reference)
    return {
        "engine_mode": mode,
        "result_mode": "mock" if mode == "mock" else "live",
        **{key: getattr(engine, key, "") for key in VERSION_FIELDS},
        **reference,
        "config_hash": hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest(),
    }


def snapshot_complete(snapshot):
    complete = (isinstance(snapshot, dict)
            and snapshot.get("engine_mode") in ("mock", "openai", "skill_openai")
            and snapshot.get("result_mode") == ("mock" if snapshot["engine_mode"] == "mock" else "live")
            and all(snapshot.get(key) for key in VERSION_FIELDS))
    if complete and snapshot["engine_mode"] == "skill_openai":
        from adapters.engines.skill_openai import valid_reference_identity

        return bool(snapshot.get("config_hash")) and valid_reference_identity(snapshot.get("reference"))
    return complete


def engine_matches(run, engine=None):
    snapshot = run.engine_snapshot
    if not snapshot_complete(snapshot) or snapshot["engine_mode"] != settings.ENGINE_MODE:
        return False
    try:
        return snapshot == current_engine_snapshot(engine, snapshot=snapshot)
    except (ReferenceBundleError, EngineTechnicalError):
        return False


def result_metadata(run):
    return {key: run.engine_snapshot.get(key, "") for key in ("result_mode", *VERSION_FIELDS)}


def result_matches(run, result):
    return (snapshot_complete(run.engine_snapshot) and isinstance(result, dict)
            and all(result.get(key) == value for key, value in result_metadata(run).items()))


def rows_match(run):
    return all(result_matches(run, row.result) for row in run.items.all())


def run_result_mode(run):
    """Only complete, consistent persisted engine identity permits a live badge.

    Historical/empty/mixed/unknown rows fail closed to mock, never to today's
    deployment mode. Queued rows have persisted identity too, but no empty Run
    can claim that live work has happened.
    """
    from apps.api.schemas import ResultMode

    if run is None or not snapshot_complete(run.engine_snapshot):
        return ResultMode.MOCK
    rows = list(run.items.all())
    if (run.engine_snapshot["result_mode"] == "live" and rows
            and all(result_matches(run, row.result) for row in rows)):
        return ResultMode.LIVE
    return ResultMode.MOCK
