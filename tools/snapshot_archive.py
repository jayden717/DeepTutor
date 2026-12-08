"""Authenticated, streaming snapshot archives. Only ciphertext is published to the exchange."""
import json
import os
import shutil
import uuid
import zipfile
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from snapshot_data import SnapshotError, audit, category, clean_rel, json_bytes, native, sha


FORMAT = "deeptutor-handoff-v1"
BLOCK = 1024 * 1024


def key(password, salt):
    return Scrypt(salt=salt, length=32, n=2**16, r=8, p=1).derive(password.encode())


def encrypt(source, target, password, header):
    salt, iv = os.urandom(16), os.urandom(12)
    cipher = Cipher(algorithms.AES(key(password, salt)), modes.GCM(iv)).encryptor()
    cipher.authenticate_additional_data(json_bytes(header))
    with source.open("rb") as src, target.open("xb") as out:
        out.write(salt + iv)
        for block in iter(lambda: src.read(BLOCK), b""):
            out.write(cipher.update(block))
        out.write(cipher.finalize() + cipher.tag)


def decrypt(source, target, password, header):
    length = source.stat().st_size
    if length < 44:
        raise SnapshotError("Incomplete archive")
    with source.open("rb") as src, target.open("xb") as out:
        salt, iv = src.read(16), src.read(12)
        src.seek(-16, os.SEEK_END)
        cipher = Cipher(algorithms.AES(key(password, salt)), modes.GCM(iv, src.read(16))).decryptor()
        cipher.authenticate_additional_data(json_bytes(header))
        src.seek(28)
        remaining = length - 44
        while remaining:
            chunk = src.read(min(remaining, BLOCK))
            if not chunk:
                raise SnapshotError("Truncated archive")
            out.write(cipher.update(chunk))
            remaining -= len(chunk)
        try:
            out.write(cipher.finalize())
        except InvalidTag as exc:
            raise SnapshotError("Incorrect password or unauthenticated archive/manifest") from exc


def pack(data, report, work, exchange, header, password):
    plain = work / "payload.zip"
    with zipfile.ZipFile(plain, "x", zipfile.ZIP_DEFLATED, compresslevel=2, allowZip64=True) as z:
        z.writestr("inventory.json", json_bytes(report))
        for rel in sorted(report["files"]):
            z.write(native(data / rel), "data/" + rel)
    dest = exchange / (header["snapshot_id"] + ".dts")
    part = exchange / (uuid.uuid4().hex + ".partial")
    try:
        encrypt(plain, part, password, header)
        manifest = {"header": header, "size": part.stat().st_size, "sha256": sha(part)}
        os.replace(part, dest)
        return manifest
    finally:
        part.unlink(missing_ok=True)


def unpack(manifest, exchange, work, password):
    h = manifest["header"]
    src = exchange / (uuid.UUID(h["snapshot_id"]).hex + ".dts")
    local = work / "received.dts"
    shutil.copyfile(src, local)
    if local.stat().st_size != manifest["size"] or sha(local) != manifest["sha256"]:
        raise SnapshotError("Archive length or SHA-256 mismatch; wait for cloud delivery")
    plain = work / "received.zip"
    decrypt(local, plain, password, h)
    data = native(work / "candidate")
    data.mkdir()
    with zipfile.ZipFile(plain) as archive:
        report = json.loads(archive.read("inventory.json"))
        names = set(report["files"])
        all_names = [*names, *report["dirs"]]
        if len({r.casefold() for r in all_names}) != len(all_names):
            raise SnapshotError("Duplicate file/directory in archive")
        expected = {"data/" + r for r in names} | {"inventory.json"}
        if set(archive.namelist()) != expected or len(archive.namelist()) != len(expected):
            raise SnapshotError("Archive entries differ from inventory")
        for rel in all_names:
            clean_rel(rel)
            if any(category(p.as_posix()) != "portable" for p in [Path(rel), *Path(rel).parents] if p.parts):
                raise SnapshotError("Archive contains device-local data")
        for rel in report["dirs"]:
            (data / rel).mkdir(parents=True, exist_ok=True)
        for rel in sorted(names):
            target = data / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open("data/" + rel) as source, target.open("xb") as dest:
                shutil.copyfileobj(source, dest, BLOCK)
    if audit(data) != report:
        raise SnapshotError("Restored candidate differs from the source database, assets or inventory")
    return data, report
