"""Explicit publication destinations, independent of the machine's location."""

from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from .planner import PlanError, read_json


MODES = {"local": "仅本机部署", "remote": "仅远端部署（SSH）", "both": "本地加远端（SSH）"}


def mode(settings):
    value = settings.get("deployment", {}).get("mode", "both")
    if not isinstance(value, str) or value not in MODES:
        raise PlanError("部署方式须为 local、remote 或 both。")
    return value


def uses_local(settings):
    return mode(settings) in {"local", "both"}


def uses_remote(settings):
    return mode(settings) in {"remote", "both"}


def receipt_complete(receipt):
    selected = receipt.get("deployment_mode", "both")
    return (isinstance(selected, str) and selected in MODES and receipt.get("local_verified") is True
            and receipt.get("local_database_verified", selected == "both") is (selected != "remote")
            and receipt.get("remote_verified") is (selected != "local"))


def discover_ids(settings):
    from .preprocess import scan_collection
    from .import_rules import portable_id
    local = settings["local"]
    report = scan_collection(Path(local["input_root"]),
        master=read_json(Path(local["assets_root"]) / "songs/songlist"),
        assets_root=local["assets_root"], import_version=settings["import"]["version"])
    return list(dict.fromkeys(p["id"] for p in report["packages"] if portable_id(p["id"])))


@contextmanager
def baseline_database(settings, ids, *, on_diagnostic=None, on_host_key=None, transport_factory=None):
    """Read only the selected remote songs; never mirror a server installation."""
    if mode(settings) != "remote":
        from .publishing import _database
        yield _database(settings)
        return
    from .ssh_upload import SSHUpload
    factory = transport_factory or SSHUpload
    with TemporaryDirectory(prefix="arcaea-remote-baseline-") as temporary:
        database = Path(temporary)
        with factory(settings, on_host_key=on_host_key) as transport:
            transport.snapshot_songs(ids, database, on_log=lambda level, message:
                on_diagnostic({"level": level, "code": "deployment.baseline", "message": message,
                               "song_id": None}) if on_diagnostic else None)
        yield database


def inspect_settings(data, origin, preprocessed=None, *, on_host_key=None, on_diagnostic=None, transport_factory=None):
    """Full read-only preflight, using the actual deployment's download baseline."""
    from .settings import effective_settings
    from .planner import build_plan, resolve_config
    from .diagnostics import summarize
    settings = effective_settings(data, origin)
    ids = discover_ids(settings) if mode(settings) == 'remote' else []
    with baseline_database(settings, ids, on_host_key=on_host_key, on_diagnostic=on_diagnostic,
                           transport_factory=transport_factory) as database:
        config = deepcopy(settings)
        config['local'].update(server_project_root=str(database.parent), database_relative_path=database.name)
        if preprocessed:
            config['local']['input_root'] = preprocessed['normalized_root']
        with TemporaryDirectory(prefix='arcaea-preflight-') as temporary:
            path = Path(temporary) / 'config.json'
            path.write_text(json.dumps(config, ensure_ascii=False), encoding='utf-8')
            plan = build_plan(resolve_config(path))
    if preprocessed:
        plan['preprocessing_report'] = preprocessed['report_file']
        plan['diagnostics'] = preprocessed.get('diagnostics', []) + plan.get('diagnostics', [])
        summarize(plan)
        plan['valid'] = not plan['errors']
    return plan
