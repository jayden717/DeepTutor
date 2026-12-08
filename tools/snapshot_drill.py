"""Exercise two disposable homes through the CLI and the installed DeepTutor API routes."""
import argparse
import hashlib
import io
import json
import os
import secrets
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

from PIL import Image

from snapshot_data import SnapshotError, capture, materialize, native, ordinary, sha


def ensure(ok, message):
    if not ok:
        raise SnapshotError(message)


def cli(command, env, *, expect=None, cwd=None):
    result = subprocess.run([sys.executable, "-B", "-X", "utf8", *map(str, command)],
                            capture_output=True, encoding="utf-8", env=env, cwd=cwd, timeout=240)
    if expect:
        ensure(result.returncode != 0 and expect in result.stderr,
               f"Expected refusal {expect!r}, got {result.stderr[-1200:]}")
        return None
    if result.returncode:
        raise SnapshotError(result.stderr[-3000:] or result.stdout[-1000:])
    # Dependency logging may precede JSON on stdout.
    return json.loads(result.stdout[result.stdout.index("DRILL_RESULT ") + 13:]
                      if "DRILL_RESULT " in result.stdout else result.stdout)


def probe(home, mode):
    """No socket or production URL is contacted. Use the original router/store implementation."""
    ensure((home.parent / "fixture.id").read_text() == os.environ["DT_DRILL_ID"]
           and home.name in {"A", "B"} and Path(os.environ["DEEPTUTOR_HOME"]).resolve() == home,
           "Review probes may run only in a disposable drill home")
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from deeptutor.services.setup import init_user_directories
    from deeptutor.services.config import ensure_runtime_settings_files
    init_user_directories(home)
    ensure_runtime_settings_files()
    from deeptutor.api.routers import co_writer, practice
    from deeptutor.multi_user.models import CurrentUser
    from deeptutor.multi_user.paths import scope_for_user, user_context
    from deeptutor.services.workspace.context import workspace_context
    from deeptutor.services.path_service import get_path_service
    from contextlib import closing
    import sqlite3
    from snapshot_data import study_rows

    app = FastAPI()
    app.include_router(practice.router, prefix="/practice")
    app.include_router(co_writer.router, prefix="/api")
    records = {}
    pngs = {}
    with TestClient(app) as client:
        for db in sorted((home / "data/users").glob("*/user/workspaces/*/.deeptutor/data/user/chat_history.db")):
            ws = db.parents[3]
            owner = ws.parents[2].name
            user = CurrentUser(owner, "snapshot-drill", "user", scope_for_user(owner, is_admin=False))
            with user_context(user), workspace_context(ws.name):
                ensure(get_path_service().get_chat_history_db().resolve() == db.resolve(), "Escaped drill scope")
                with closing(sqlite3.connect(db)) as con:
                    study = study_rows(con, db.parent)
                if not study["entries"]:
                    continue
                for img in (db.parent / "workspace/co-writer/documents").glob("*/assets/*.png"):
                    with Image.open(img) as decoded:
                        decoded.verify()
                    pngs[img.relative_to(home).as_posix()] = sha(img)
                for _, _, doc, name, wanted in study["refs"]:
                    resp = client.get(f"/api/documents/{doc}/assets/{name}", params={"dt_workspace": ws.name})
                    ensure(resp.status_code == 200 and hashlib.sha256(resp.content).hexdigest() == wanted,
                           f"Image route failed for {name}: {resp.status_code}")
                    with Image.open(io.BytesIO(resp.content)) as decoded:
                        decoded.verify()
                with closing(sqlite3.connect(db)) as con:
                    ids = [r[0] for r in con.execute("SELECT id FROM notebook_entries ORDER BY id")]
                for entry_id in ids:
                    res = client.get(f"/practice/questions/{entry_id}")
                    ensure(res.status_code == 200 and res.json()["entry"]["id"] == entry_id,
                           f"Question readback failed for {entry_id}: {res.status_code}")
                state = client.get(f"/practice/questions/{ids[0]}").json()["state"]
                if mode == "review" and study["refs"] and not any(v.get("submitted") for v in records.values()):
                    payload = {"answer": "", "self_report": True, "rating": "good",
                               "version": state["version"], "request_id": os.environ["DT_DRILL_ID"]}
                    url = f"/practice/questions/{ids[0]}/review"
                    res = client.post(url, json=payload)
                    ensure(res.status_code == 200, f"DeepTutor review failed: {res.status_code}")
                    again = client.post(url, json=payload)
                    ensure(again.status_code == 200 and again.json() == res.json(), "Review retry is not idempotent")
                    submitted = True
                else:
                    submitted = False
                state = client.get(f"/practice/questions/{ids[0]}").json()["state"]
                with closing(sqlite3.connect(db)) as con:
                    post = study_rows(con, db.parent)
                records[ws.name] = {"questions": post["questions_sha256"], "count": post["entries"],
                                    "mistakes": post["mistakes"], "refs": post["refs"], "events": post["events"],
                                    "events_hash": post["events_sha256"], "states_hash": post["states_sha256"],
                                    "review_count": state["review_count"], "due_at": state["due_at"], "submitted": submitted}
    return {"workspaces": records, "pngs": pngs}


def drill(source):
    script = Path(__file__).resolve()
    exchange_password = secrets.token_urlsafe(32)
    env = {**os.environ, "DEEPTUTOR_SNAPSHOT_PASSWORD": exchange_password,
           "DT_DRILL_ID": uuid.uuid4().hex, "PYTHONIOENCODING": "utf-8"}
    # Short paths also keep the installed app's legacy Windows path consumers portable.
    with tempfile.TemporaryDirectory(prefix="dt-", dir=native(source)) as folder:
        # Store ordinary absolute paths in the application's catalog.
        root = ordinary(Path(folder))
        a, b, exchange = root / "A", root / "B", root / "exchange"
        (root / "fixture.id").write_text(env["DT_DRILL_ID"])
        a.mkdir()
        original = capture(source / "data", a / "data")
        materialize(a / "data", a / "data")
        for machine in (a, b):
            auth = machine / "data/system/auth"
            auth.mkdir(parents=True, exist_ok=True)
            (auth / "auth_secret").write_text(secrets.token_hex(32))
        private_path = Path("data/system/auth/auth_secret")
        private_hashes = {machine: sha(machine / private_path) for machine in (a, b)}
        def action(op, home, *args, expect=None):
            return cli([script.with_name("snapshot.py"), op, "--home", home, "--exchange", exchange,
                        "--device", home.name, *args], env, expect=expect, cwd=root)
        def backend(home, mode):
            return cli([script, "--probe", mode, "--home", home], {**env, "DEEPTUTOR_HOME": str(home)}, cwd=home)
        start = backend(a, "read")
        ensure(sum(s["entries"] for s in original["study"].values()) ==
               sum(s["count"] for s in start["workspaces"].values()), "Seed inventory changed")
        source_questions = sorted(s["questions_sha256"] for s in original["study"].values() if s["entries"])
        ensure(source_questions == sorted(s["questions"] for s in start["workspaces"].values()),
               "Initial API fixture differs from the production question records")
        first = action("export", a, "--to", "B")
        action("verify", b, "--snapshot", first["snapshot"])
        action("import", b)
        ensure(sha(b / private_path) == private_hashes[b], "B's signing secret was replaced")
        ensure(action("verify", b, "--local")["local_data_matches"], "Restored B differs from archive")
        ensure(backend(b, "read") == start, "A → B questions, images or previous reviews differ")
        ensure(action("import", b)["status"] == "already received", "Duplicate import not recognized")
        reviewed = backend(b, "review")
        changed = [k for k, v in reviewed["workspaces"].items() if v.pop("submitted")]
        ensure(len(changed) == 1, "Expected exactly one reviewed workspace")
        k = changed[0]
        before, after = start["workspaces"][k], reviewed["workspaces"][k]
        ensure(after["events"] == before["events"] + 1 and after["review_count"] == before["review_count"] + 1
               and after["due_at"] is not None, "Review state/event did not advance exactly once")
        for name, ws in reviewed["workspaces"].items():
            ensure(ws["questions"] == start["workspaces"][name]["questions"] and
                   ws["refs"] == start["workspaces"][name]["refs"], "Question content or attachment changed")
            ws["submitted"] = False
        ensure(start["pngs"] == reviewed["pngs"], "Attachment bytes changed during review")
        second = action("export", b, "--to", "A")
        action("verify", a)
        # Introduce a local change, observe refusal, then undo only this synthetic edit.
        change = a / "data/user/drill-local-note.txt"
        change.write_text("unsent test change", encoding="utf-8")
        action("import", a, expect="Unsent local changes")
        ensure(change.is_file(), "Conflict discarded local data")
        change.unlink()
        archive = exchange / (second["snapshot"] + ".dts")
        with archive.open("r+b") as fp:
            fp.seek(-1, os.SEEK_END)
            last = fp.read(1)
            fp.seek(-1, os.SEEK_END)
            fp.write(bytes([last[0] ^ 1]))
        action("verify", a, expect="SHA-256 mismatch")
        with archive.open("r+b") as fp:
            fp.seek(-1, os.SEEK_END)
            fp.write(last)
        final = action("import", a)
        ensure(sha(a / private_path) == private_hashes[a], "A's signing secret was replaced")
        ensure(action("verify", a, "--local")["local_data_matches"], "Restored A differs from archive")
        ensure(backend(a, "read") == reviewed, "B → A returned content, assets or reviews differ")
        ensure(action("import", a)["status"] == "already received", "Return snapshot imported twice")
        ensure(backend(a, "read") == reviewed, "Repeat import duplicated the review")
        return {"status": "passed", "source_files": len(original["files"]), "questions": final["questions"],
                "mistakes": final["mistakes"], "workspace_counts": sorted(v["count"] for v in reviewed["workspaces"].values()),
                "pngs_verified": len(start["pngs"]), "served_image_references": final["image_references"],
                "review_events_before": first["review_events"], "review_events_after": final["review_events"],
                "review_count_before": before["review_count"], "review_count_after": after["review_count"],
                "return_due_at_matches": True, "duplicate_import": "no-op", "local_secret_preservation": "passed",
                "restore_vs_archive": "both devices matched", "branch_and_corruption_checks": "passed"}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--home", type=Path, required=True)
    parser.add_argument("--probe", choices=["read", "review"])
    options = parser.parse_args()
    result = probe(options.home.resolve(), options.probe) if options.probe else drill(options.home.resolve())
    print(("DRILL_RESULT " if options.probe else "") + json.dumps(result, ensure_ascii=False, indent=2))
