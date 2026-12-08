"""Offline DeepTutor handoff CLI. Use snapshot.ps1 to select the installed DeepTutor interpreter."""
import argparse
import getpass
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
import uuid
import zipfile
from datetime import datetime, timezone
from importlib.metadata import distributions, version
from pathlib import Path

import psutil
from filelock import FileLock, Timeout

from snapshot_archive import FORMAT, pack, unpack
from snapshot_data import (STATE, SnapshotError, capture, config_value, json_bytes, materialize,
                           mixed, native, physical, read_json, settings_view, sha, walk, write_config)


def atomic_json(path, value):
    tmp = path.with_name("." + uuid.uuid4().hex + ".partial")
    try:
        with tmp.open("xb") as out:
            out.write(json_bytes(value))
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def versions():
    installed = {d.metadata["Name"].lower().replace("_", "-"): d.version for d in distributions()
                 if (d.metadata["Name"] or "").lower().startswith("deeptutor")}
    return {"deeptutor": version("deeptutor"), "lightrag": version("lightrag-hku"), "modules": installed}


def stopped(home):
    launcher = home / "data/user/runtime/launcher.json"
    if launcher.is_file():
        info = read_json(launcher)
        pid = info.get("pid")
        if isinstance(pid, int) and info.get("status") not in {"stopped", "failed"} and psutil.pid_exists(pid):
            raise SnapshotError("DeepTutor is running. Finish active work and stop this home before handoff")
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        if proc.pid == os.getpid() or "python" not in (proc.info["name"] or "").lower():
            continue
        args = proc.info["cmdline"] or []
        if not any(t in a.lower() for a in args for t in ("deeptutor.runtime", "deeptutor_cli", "uvicorn")):
            continue
        try:
            proc_home = proc.environ().get("DEEPTUTOR_HOME")
            if proc_home and Path(proc_home).resolve() == home:
                raise SnapshotError("A DeepTutor worker is still active in this home")
        except (psutil.AccessDenied, psutil.NoSuchProcess):
            continue
    config = home / "data/user/settings/integrations.json"
    if config.is_file() and read_json(config).get("pocketbase_url"):
        raise SnapshotError("External PocketBase data needs a separate backup before handoff")
    system = home / "data/user/settings/system.json"
    if system.is_file() and read_json(system).get("chat_attachment_dir"):
        raise SnapshotError("Configured external attachment directory needs explicit mapping")


def clock():
    return datetime.now(timezone.utc).isoformat()


def summary(report):
    studies = list(report["study"].values())
    return {"files": len(report["files"]), "questions": sum(s["entries"] for s in studies),
            "mistakes": sum(s["mistakes"] for s in studies), "review_events": sum(s["events"] for s in studies),
            "image_references": sum(len(s["refs"]) for s in studies)}


def receipt(exchange, header, summary_report):
    path = exchange / (header["snapshot_id"] + ".received.json")
    try:
        if not path.is_file():
            atomic_json(path, {"dataset_id": header["dataset_id"], "snapshot_id": header["snapshot_id"],
                               "device": header["to"], "received_at": clock()})
    except OSError:
        summary_report["receipt"] = "pending; repeat import after exchange becomes writable"
    return summary_report


def baseline(report):
    return {"files": report["logical"], "dirs": report["dirs"]}


def different(a, b):
    names = set(a["files"]) | set(b["files"])
    return sorted({n for n in names if a["files"].get(n) != b["files"].get(n)}
                  | (set(a["dirs"]) ^ set(b["dirs"])))


def parse_manifest(path):
    manifest = read_json(path)
    h = manifest["header"]
    if (h["format"] != FORMAT or uuid.UUID(h["snapshot_id"]).hex != path.stem
            or path.stem != h["snapshot_id"] or uuid.UUID(h["dataset_id"]).hex != h["dataset_id"]):
        raise SnapshotError("Unexpected project, snapshot ID or format")
    return manifest


def select_archive(exchange, device, state, specified):
    if specified:
        return parse_manifest(exchange / (uuid.UUID(specified).hex + ".json"))
    choices, repeats = [], []
    for path in exchange.glob("*.json"):
        if len(path.stem) != 32:
            continue
        m = parse_manifest(path)
        h = m["header"]
        if h["to"] != device or (state and h["dataset_id"] != state["dataset_id"]):
            continue
        if state and h["snapshot_id"] == state["snapshot_id"]:
            repeats.append(m)
        elif (state is None and h["parent_id"] is None) or (state and h["parent_id"] == state["snapshot_id"]):
            choices.append(m)
    options = choices or repeats
    if len(options) != 1:
        raise SnapshotError(f"Found {len(options)} eligible snapshots. Inspect branches; select a snapshot ID explicitly")
    return options[0]


def state_path(home):
    return home / "data" / STATE


def preserve_local(data, candidate):
    if not data.is_dir():
        return
    for rel, new_file in walk(candidate):
        old_file = native(data / rel)
        if mixed(rel) and old_file.is_file():
            write_config(new_file, settings_view(config_value(new_file), config_value(old_file)))
    for rel, p in walk(data, local=True):
        out = native(candidate / rel)
        out.parent.mkdir(exist_ok=True, parents=True)
        if p.is_dir():
            def reject_links(folder, items):
                for name in items:
                    physical(Path(folder) / name)
                return []
            shutil.copytree(p, out, ignore=reject_links)
        else:
            shutil.copy2(p, out)


def recover(home, control):
    marker = control / "pending.json"
    if not marker.is_file():
        return
    job = read_json(marker)
    if job["operation"] == "export":
        published = Path(job["manifest"])
        if not published.parent.is_dir():
            raise SnapshotError("Reconnect the exchange to recover the interrupted export")
        if published.exists():
            if sha(published) != job["manifest_hash"]:
                raise SnapshotError("Pending export manifest changed")
            atomic_json(state_path(home), job["state"])
    else:
        old = control / "history" / uuid.UUID(job["backup_id"]).hex
        if not (home / "data").exists() and old.exists():
            old.rename(home / "data")
    marker.unlink()


def run(action, home, exchange, device, peer, specified, password, local_check=False):
    home, exchange = home.resolve(), exchange.resolve()
    if not device.strip() or (action == "export" and (not peer or peer == device)):
        raise SnapshotError("Specify distinct sender and recipient device names")
    if home.is_relative_to(exchange) or exchange.is_relative_to(home):
        raise SnapshotError("Use an exchange outside the DeepTutor home directory")
    if action == "export" and not (home / "data/user").is_dir():
        raise SnapshotError("DeepTutor data/user is missing")
    if action != "export" and not exchange.is_dir():
        raise SnapshotError("Exchange directory does not exist")
    home.mkdir(parents=True, exist_ok=True)
    control = home / ".deeptutor-sync"
    control.mkdir(exist_ok=True)
    physical(control)
    if (home / "data").exists():
        physical(home / "data")
    with FileLock(str(control / "operation.lock"), timeout=0):
        if action != "verify":
            stopped(home)
            recover(home, control)
        state = read_json(state_path(home)) if state_path(home).exists() else None
        if local_check:
            if action != "verify" or not state:
                raise SnapshotError("Local verification requires a previously imported or exported home")
            stopped(home)
            specified = specified or state["snapshot_id"]
        if state and state["device"] != device:
            raise SnapshotError("This home belongs to a different handoff device")
        with tempfile.TemporaryDirectory(prefix="work-", dir=native(control)) as folder:
            work = Path(folder)
            data = home / "data"
            if action == "export":
                if state and state["outgoing"]:
                    raise SnapshotError("Handoff already exported. Receive the peer's return snapshot before exporting again")
                local = work / "portable"
                report = capture(data, local)
                exchange.mkdir(parents=True, exist_ok=True)
                h = {"format": FORMAT, "dataset_id": state["dataset_id"] if state else uuid.uuid4().hex,
                     "snapshot_id": uuid.uuid4().hex, "parent_id": state["snapshot_id"] if state else None,
                     "from": device, "to": peer, "created_at": clock(), "versions": versions()}
                manifest = pack(local, report, work, exchange, h, password)
                next_state = {"device": device, "dataset_id": h["dataset_id"], "snapshot_id": h["snapshot_id"],
                              "outgoing": True, "peer": peer, "baseline": baseline(report), "sha256": manifest["sha256"]}
                target = exchange / (h["snapshot_id"] + ".json")
                atomic_json(control / "pending.json", {"operation": "export", "manifest": str(target),
                            "manifest_hash": hashlib.sha256(json_bytes(manifest)).hexdigest(), "state": next_state})
                atomic_json(target, manifest)
                atomic_json(state_path(home), next_state)
                (control / "pending.json").unlink()
                return {"action": action, "snapshot": h["snapshot_id"], **summary(report)}

            manifest = select_archive(exchange, device, state, specified)
            h = manifest["header"]
            if h["versions"] != versions():
                raise SnapshotError("DeepTutor, LightRAG or module versions differ. Match versions for handoff; rehearse upgrades separately")
            if action == "import":
                if h["to"] != device or (state and h["dataset_id"] != state["dataset_id"]):
                    raise SnapshotError("Wrong recipient or dataset")
                if h.get("conflict_copy") and state:
                    raise SnapshotError("Inspect this conflict copy in an independent empty home")
                repeated = bool(state and state["snapshot_id"] == h["snapshot_id"])
                if state and not repeated and (not state["outgoing"] or h["parent_id"] != state["snapshot_id"]
                                              or h["from"] != state["peer"]):
                    raise SnapshotError("Divergent snapshot or unexpected sender; both histories retained")
                if not state and data.exists() and any(p.is_file() for _, p in walk(data)):
                    raise SnapshotError("Existing independent data. Restore first into a new empty home")
            candidate, report = unpack(manifest, exchange, work, password)
            result = {"action": action, "snapshot": h["snapshot_id"], **summary(report)}
            if action == "verify":
                if local_check:
                    if h["dataset_id"] != state["dataset_id"]:
                        raise SnapshotError("Local verification dataset mismatch")
                    local_report = capture(data, work / "current")
                    changes = different(baseline(report), baseline(local_report))
                    if changes or local_report["study"] != report["study"]:
                        raise SnapshotError("Local contents differ from the archive: " + ", ".join(changes[:5]))
                    result["local_data_matches"] = True
                return result
            if repeated:
                if state["sha256"] != manifest["sha256"]:
                    raise SnapshotError("Snapshot ID was reused with different content")
                return receipt(exchange, h, {**result, "status": "already received"})
            if state:
                current = capture(data, work / "current")
                changes = different(state["baseline"], baseline(current))
                if changes:
                    conflicts = control / "conflicts"
                    conflicts.mkdir(exist_ok=True)
                    branch = {**h, "snapshot_id": uuid.uuid4().hex, "parent_id": state["snapshot_id"],
                              "from": device, "to": h["from"], "created_at": clock(), "conflict_copy": True}
                    saved = pack(work / "current", current, work, conflicts, branch, password)
                    atomic_json(conflicts / (branch["snapshot_id"] + ".json"), saved)
                    raise SnapshotError(f"Unsent local changes ({len(changes)} paths); encrypted branch {branch['snapshot_id']} at {conflicts}. Changed: " + ", ".join(changes[:5]))
            materialize(candidate, data)
            preserve_local(data, candidate)
            atomic_json(candidate / STATE, {"device": device, "dataset_id": h["dataset_id"],
                        "snapshot_id": h["snapshot_id"], "outgoing": False, "peer": h["from"],
                        "baseline": baseline(report), "sha256": manifest["sha256"]})
            stopped(home)
            backup = control / "history" / uuid.uuid4().hex
            backup.parent.mkdir(exist_ok=True)
            atomic_json(control / "pending.json", {"operation": "import", "backup_id": backup.name})
            try:
                if data.exists():
                    data.rename(backup)
                candidate.rename(native(data))
            except OSError:
                recover(home, control)
                raise
            (control / "pending.json").unlink()
            if backup.exists():
                result["rollback"] = str(backup)
            return receipt(exchange, h, result)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["export", "import", "verify"])
    p.add_argument("--home", type=Path, required=True)
    p.add_argument("--exchange", type=Path, required=True)
    p.add_argument("--device", default=socket.gethostname())
    p.add_argument("--to")
    p.add_argument("--snapshot")
    p.add_argument("--local", action="store_true", help="Verify the current local data against its last snapshot")
    a = p.parse_args()
    password = os.environ.get("DEEPTUTOR_SNAPSHOT_PASSWORD") or getpass.getpass("Snapshot passphrase: ")
    if not password:
        p.error("Empty passphrase")
    if a.action == "export" and not os.environ.get("DEEPTUTOR_SNAPSHOT_PASSWORD"):
        if getpass.getpass("Confirm passphrase: ") != password:
            p.error("Passphrases differ")
    try:
        result = run(a.action, a.home, a.exchange, a.device, a.to, a.snapshot, password, a.local)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    except (SnapshotError, Timeout, OSError, sqlite3.Error, zipfile.BadZipFile, ValueError, KeyError) as exc:
        sys.exit(f"Snapshot failed: {exc}")


if __name__ == "__main__":
    main()
