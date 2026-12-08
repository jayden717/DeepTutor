"""DeepTutor 1.7.3 portable data and integrity checks. Never open a source DB for writing."""
import hashlib
import json
import ntpath
import os
import re
import shutil
import sqlite3
import stat
import tempfile
from contextlib import closing
from pathlib import Path, PurePosixPath, PureWindowsPath
from urllib.parse import parse_qs, unquote, urlsplit
import yaml


class SnapshotError(Exception):
    pass


STATE = ".deeptutor-handoff.json"
SQLITE = b"SQLite format 3\0"
PATH_PREFIX = "@deeptutor-data/"
ASSET = re.compile(r"(?<![\w./:])(?:(?P<origin>https?://[^/\s\"'<>]+))?"
                   r"/api/documents/(?P<doc>[\w-]+)/assets/(?P<name>[\w.-]+)(?:\?[^\s\"'<>\\)\]]*)?")
MIXED_SETTINGS = {"main.yaml", "agents.yaml", "model_catalog.json", "integrations.json",
                  "ima.json", "pageindex.json", "lightrag_server.json", "document_parsing.json",
                  "system.json"}


def mixed(rel):
    parts = PurePosixPath(rel).parts
    return ((len(parts) >= 2 and parts[-2] == "settings" and parts[-1] in MIXED_SETTINGS)
            or (len(parts) >= 3 and parts[0] == "partners" and parts[-1] == "config.yaml"))


def device_field(name):
    name = str(name).lower().replace("-", "_")
    return (name in {"env", "proxy", "auth", "authorization", "url", "endpoint", "host", "origin",
                     "port", "path", "dir", "command", "args", "cwd", "client_id", "cookies",
                     "cors_origins", "next_public_api_base_external", "next_public_api_base"}
            or name.endswith(("_url", "_host", "_port", "_path", "_dir", "_endpoint", "_origin"))
            or name in {"token", "authorization"} or name.endswith("_token")
            or any(x in name for x in ("api_key", "apikey", "password", "secret", "headers", "credential", "encrypt_key")))


def settings_view(value, local=None):
    """Portable fields from source, private/deployment fields from the matching local identity."""
    if isinstance(value, dict):
        old = local if isinstance(local, dict) else {}
        public = {k: settings_view(v, old.get(k)) for k, v in value.items() if not device_field(k)}
        public.update({k: v for k, v in old.items() if device_field(k)})
        return public
    if isinstance(value, list):
        # Never assign a receiver's credentials by list position.
        by_id = {v["id"]: v for v in (local if isinstance(local, list) else [])
                 if isinstance(v, dict) and isinstance(v.get("id"), str)}
        return [settings_view(v, by_id.get(v.get("id")) if isinstance(v, dict) else None) for v in value]
    return value


def config_value(path):
    return yaml.safe_load(path.read_text(encoding="utf-8-sig")) if path.suffix == ".yaml" else read_json(path)


def write_config(path, value):
    if path.suffix == ".yaml":
        path.write_text(yaml.safe_dump(value, allow_unicode=True, sort_keys=False), encoding="utf-8")
    else:
        write_json(path, value)


def json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def write_json(path, obj):
    path.write_bytes(json_bytes(obj))


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def clean_rel(value):
    # Use Windows rules even when inspecting an archive on another platform.
    if not isinstance(value, str) or not value or "\\" in value or value.startswith("/"):
        raise SnapshotError("Invalid archive path")
    for part in value.split("/"):
        reserved = ntpath.isreserved(part) if hasattr(ntpath, "isreserved") else PureWindowsPath(part).is_reserved()
        if (part in {"", ".", ".."} or part.endswith((" ", ".")) or
                re.search(r'[\x00-\x1f<>:"|?*]', part) or reserved):
            raise SnapshotError("Invalid archive path")
    return value


def physical(path):
    st = path.lstat()
    if stat.S_ISLNK(st.st_mode) or getattr(st, "st_file_attributes", 0) & 1024:
        raise SnapshotError(f"Linked path requires an explicit local copy: {path}")
    return st


def native(path):
    """Use long Windows paths for the staging tree, including deeply nested KB bundles."""
    path = Path(os.path.abspath(path))
    value = str(path)
    if os.name != "nt" or value.startswith("\\\\?\\"):
        return path
    if value.startswith("\\\\"):
        return Path("\\\\?\\UNC\\" + value[2:])
    return Path("\\\\?\\" + value)


def ordinary(path):
    value = str(path.resolve())
    if value.startswith("\\\\?\\UNC\\"):
        return Path("\\\\" + value[8:])
    return Path(value.removeprefix("\\\\?\\"))


def category(rel):
    parts = PurePosixPath(rel).parts
    name = parts[-1]
    if name == STATE or name.endswith(("-shm", "-wal", "-journal")):
        return "skip"
    if ((name.endswith(".lock") and (name.startswith(".") or name.endswith(".migrate.lock")))
            or name in {"__pycache__", ".lightrag-locks"}):
        return "skip"
    if (parts[:2] in {("system", "user-secrets"), ("system", "user-mcp"),
                       ("system", "backups"), ("partners", "_runtime")} or
            (parts[:2] == ("system", "auth") and len(parts) > 2 and name != "users.json") or
            (len(parts) >= 2 and parts[-2] == "user" and name in {"runtime", "logs", "private"}) or
            name in {"auth_secret", ".env", "credentials.json"} or
            (len(parts) > 1 and parts[-2:] == ("settings", "mcp.json")) or
            name == "mcp" or name == "workspace-activity.sqlite3"):
        return "local"
    return "portable"


def walk(root, prefix="", local=False):
    """Yield eligible files and directories. Skip sidecars only after snapshotting their DB."""
    root = native(root)
    physical(root)
    for p in sorted(root.iterdir()):
        rel = f"{prefix}/{p.name}" if prefix else p.name
        policy = category(rel)
        if policy == "skip":
            continue
        physical(p)
        if policy == "local":
            if local:
                yield rel, p
            continue
        if not local:
            yield rel, p
        if p.is_dir():
            yield from walk(p, rel, local)
        elif not p.is_file():
            raise SnapshotError(f"Unsupported special file: {p}")


def sqlite_file(path):
    with path.open("rb") as fp:
        return fp.read(16) == SQLITE


def copy_db(source, dest):
    # A read-only SQLite connection can still touch the original shared-memory file.
    # Copy the main database and its journals first, then let SQLite recover that copy.
    with tempfile.TemporaryDirectory(dir=dest.parent) as work:
        raw = Path(work) / "source.db"
        for suffix in ("", "-wal", "-journal"):
            p = Path(str(source) + suffix)
            if p.exists():
                physical(p)
                shutil.copyfile(p, Path(str(raw) + suffix))
        with closing(sqlite3.connect(raw)) as src, closing(sqlite3.connect(dest)) as out:
            src.backup(out)
            out.execute("PRAGMA journal_mode=DELETE")
            check_db(out, source.name)


def check_db(conn, name):
    if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise SnapshotError(f"SQLite integrity check failed: {name}")


def db_digest(path):
    with closing(sqlite3.connect(path)) as conn:
        digest = hashlib.sha256()
        for stmt in conn.iterdump():
            digest.update(stmt.encode())
            digest.update(b"\0")
        return digest.hexdigest()


def map_kb(obj, convert):
    if isinstance(obj, dict):
        if (obj.get("server_url") or obj.get("api_key") or
                obj.get("type") in ("lightrag_server", "weknora", "ima", "kiwix")):
            raise SnapshotError("Externally hosted KB or inline KB credential needs a separate backup/configuration")
        return {k: convert(v) if k in {"storage_path", "version_path", "external_path"} and isinstance(v, str) and v
                else map_kb(v, convert) for k, v in obj.items()}
    if isinstance(obj, list):
        return [map_kb(v, convert) for v in obj]
    return obj


def map_catalog(db, convert, root_convert=None):
    with closing(sqlite3.connect(db)) as conn, conn:
        for key, payload in conn.execute("SELECT id,payload FROM workspaces").fetchall():
            row = json.loads(payload)
            row["path"] = convert(row["path"])
            conn.execute("UPDATE workspaces SET payload=? WHERE id=?", (json_bytes(row).decode(), key))
        for key, val in conn.execute("SELECT key,value FROM metadata").fetchall():
            if key == "root" and json.loads(val):
                mapper = root_convert or convert
                conn.execute("UPDATE metadata SET value=? WHERE key=?", (json.dumps(mapper(json.loads(val))), key))


def stamp(p):
    s = physical(p)
    return s.st_size, s.st_mtime_ns


def inventory(roots):
    files = {}
    dirs = set()
    stamps = {}
    for prefix, root in roots:
        if prefix:
            dirs.add(prefix)
        for rel, p in walk(root, prefix):
            clean_rel(rel)
            if rel in files or rel in dirs:
                raise SnapshotError(f"Overlapping workspace paths: {rel}")
            if p.is_dir():
                dirs.add(rel)
                continue
            files[rel] = p
            stamps[rel] = stamp(p)
            for suffix in ("-wal", "-journal"):
                side = Path(str(p) + suffix)
                if side.exists():
                    stamps[rel + suffix] = stamp(side)
    return files, dirs, stamps


def source_roots(data, work):
    roots = [("", data)]
    known = list(data.glob("user/.runtime/workspaces.sqlite3")) + list(
        data.glob("users/*/user/.runtime/workspaces.sqlite3"))
    for cat in known:
        with tempfile.TemporaryDirectory(dir=work) as tmp:
            db = Path(tmp) / "catalog"
            copy_db(cat, db)
            with closing(sqlite3.connect(db)) as conn:
                rows = conn.execute("SELECT id,payload FROM workspaces").fetchall()
        for key, payload in rows:
            row = json.loads(payload)
            p = Path(row["path"])
            if not p.is_absolute() or not p.is_dir():
                raise SnapshotError(f"Registered workspace is unavailable: {key}")
            physical(p)
            if p.resolve().is_relative_to(data):
                continue
            if not re.fullmatch(r"ws_[0-9a-f]{32}", key):
                raise SnapshotError("Invalid external workspace ID")
            rel = (cat.parent.parent / "workspaces" / key).relative_to(data).as_posix()
            if (data / rel).exists():
                raise SnapshotError("External workspace would collide with an existing managed directory")
            if any(p.resolve().is_relative_to(r) or r.is_relative_to(p.resolve()) for _, r in roots):
                raise SnapshotError("Overlapping external workspace roots")
            roots.append((rel, p.resolve()))
    return roots


def capture(data, dest):
    data = ordinary(data)
    settings = data / "user/settings"
    for filename, field in (("integrations.json", "pocketbase_url"), ("system.json", "chat_attachment_dir")):
        conf = settings / filename
        if conf.is_file() and read_json(conf).get(field):
            raise SnapshotError(f"Local snapshot needs a separate mapping/backup for {field}")
    dest.mkdir(parents=True, exist_ok=True)
    roots = source_roots(data, dest)
    if any(ordinary(dest).is_relative_to(r) for _, r in roots):
        raise SnapshotError("Staging directory overlaps source data")
    dest = native(dest)
    files, dirs, before = inventory(roots)
    def encode(value):
        p = Path(value)
        if not p.is_absolute():
            return value
        for prefix, root in reversed(roots):
            if p.resolve().is_relative_to(root):
                rel = (Path(prefix) / p.resolve().relative_to(root)).as_posix()
                return PATH_PREFIX + clean_rel(rel)
        raise SnapshotError("An absolute business path is outside the inventoried workspace roots")
    for rel in sorted(dirs):
        (dest / rel).mkdir(parents=True, exist_ok=True)
    for rel, p in files.items():
        to = dest / rel
        to.parent.mkdir(parents=True, exist_ok=True)
        if p.name == "operation.json" and "data-migrations" in p.parts:
            if read_json(p).get("status") not in {"completed", "exported", "recovered", "failed"}:
                raise SnapshotError("Finish or recover the pending workspace migration first")
        if sqlite_file(p):
            copy_db(p, to)
            if p.name == "workspaces.sqlite3" and p.parent.name == ".runtime":
                def catalog_path(value):
                    # An external managed parent may also govern future workspaces.
                    # Registered folders were inventoried separately using their original IDs.
                    try:
                        return encode(value)
                    except SnapshotError:
                        default = (PurePosixPath(rel).parent.parent / "workspaces").as_posix()
                        return PATH_PREFIX + clean_rel(default)
                map_catalog(to, encode, catalog_path)
        elif mixed(rel):
            write_config(to, settings_view(config_value(p)))
        elif p.name == "kb_config.json" and p.parent.name == "knowledge_bases":
            write_json(to, map_kb(read_json(p), encode))
        else:
            shutil.copyfile(p, to)
    _, after_dirs, after = inventory(roots)
    if before != after or dirs != after_dirs:
        raise SnapshotError("Source changed while making the snapshot; retry after writers stop")
    return audit(dest)


def materialize(data, final_data):
    def decode(value):
        if value.startswith(PATH_PREFIX):
            return str(final_data / clean_rel(value[len(PATH_PREFIX):]))
        if Path(value).is_absolute() or PureWindowsPath(value).is_absolute():
            raise SnapshotError("Unmapped absolute workspace path in archive")
        return value
    for rel, path in list(walk(data)):
        if path.name == "workspaces.sqlite3" and path.parent.name == ".runtime":
            map_catalog(path, decode)
        elif path.name == "kb_config.json" and path.parent.name == "knowledge_bases":
            write_json(path, map_kb(read_json(path), decode))


def audit(data):
    hashes, logical, directories, study = {}, {}, [], {}
    for rel, p in walk(data):
        if p.is_dir():
            directories.append(rel)
            continue
        hashes[rel] = sha(p)
        if sqlite_file(p):
            with closing(sqlite3.connect(p)) as conn:
                check_db(conn, rel)
                if p.name == "chat_history.db" and p.parent.name == "user":
                    study[rel] = study_rows(conn, p.parent)
            logical[rel] = db_digest(p)
        else:
            logical[rel] = hashes[rel]
    return {"files": hashes, "logical": logical, "dirs": sorted(directories), "study": study}


def study_rows(conn, user):
    conn.row_factory = sqlite3.Row
    entries = conn.execute("SELECT * FROM notebook_entries ORDER BY id").fetchall()
    states = conn.execute("SELECT * FROM practice_review_state ORDER BY entry_id").fetchall()
    events = conn.execute("SELECT * FROM practice_review_events ORDER BY request_id").fetchall()
    def rows_hash(rows):
        return hashlib.sha256(json_bytes([dict(r) for r in rows])).hexdigest()
    refs = []
    for row in entries:
        for field in row.keys():
            if not isinstance(row[field], str):
                continue
            for m in ASSET.finditer(row[field]):
                doc, name = m.group("doc", "name")
                clean_rel(name)
                folder = user / "workspace" / "co-writer" / "documents" / ("doc_" + doc)
                host = urlsplit(m.group("origin") or "").hostname
                if host not in {None, "localhost", "127.0.0.1", "::1"} and not folder.is_dir():
                    continue  # A link to another website, outside the local document service.
                query = parse_qs(urlsplit(m.group().replace("&amp;", "&")).query)
                expected = next((part for part in reversed(user.parts) if re.fullmatch(r"ws_[\da-f]{32}", part)), "")
                if expected and query.get("dt_workspace", [expected])[0] != expected:
                    raise SnapshotError(f"Image points to another workspace: entry {row['id']}")
                asset = folder / "assets" / unquote(name)
                if not asset.is_file() or read_json(folder / "manifest.json").get("id") != doc:
                    raise SnapshotError(f"Missing document or image: entry {row['id']} / {name}")
                refs.append([row["id"], field, doc, name, sha(asset)])
    return {"entries": len(entries), "mistakes": sum(r["is_mistake"] for r in states),
            "events": len(events), "questions_sha256": rows_hash(entries),
            "states_sha256": rows_hash(states), "events_sha256": rows_hash(events), "refs": refs}
