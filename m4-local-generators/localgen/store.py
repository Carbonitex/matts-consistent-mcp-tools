"""Asset library: one encrypted SQLite (SQLCipher) database + an encrypted blob directory per domain (image, sound).

  <library>/library.db                 SQLCipher: assets, versions, prompt history, projects, trash (all metadata)
  <library>/blobs/<xx>/<random>.lge    AES-256-GCM media blobs: final file, untouched model output, thumbnail

Nothing on disk is readable without the Keychain key (see crypto.py): blob names are random, so even ids and
project names only exist inside the encrypted database. Media leaves the library only through the daemon (MCP tools,
the localhost gallery, export / download to a path you choose).

An asset is (project, id). Its spec (size, alpha, kind, references ...) and current prompt live on the asset; every
generation or manual add appends a version. Version numbers are never reused, even after the asset is removed and
re-created, so "hero.rampart@3" always means the same media.

remove_* moves versions to the trash table (blobs are kept); restore brings them back; only purge deletes.

References are strings: "id" (selected version, else latest), "id@3", "project:id@3", or an absolute file path.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import sqlcipher3

from .crypto import CryptoError, LibraryKeys

log = logging.getLogger("localgen.store")

# Each entry upgrades the schema by one version (PRAGMA user_version). Append, never edit.
MIGRATIONS = [
    """
    CREATE TABLE assets (
      project TEXT NOT NULL, id TEXT NOT NULL,
      prompt TEXT, negative_prompt TEXT, brief TEXT,
      spec TEXT NOT NULL DEFAULT '{}', tags TEXT NOT NULL DEFAULT '[]', notes TEXT,
      selected_version INTEGER, next_version INTEGER NOT NULL DEFAULT 1,
      created_at REAL NOT NULL, updated_at REAL NOT NULL,
      PRIMARY KEY (project, id)
    );
    CREATE TABLE versions (
      project TEXT NOT NULL, id TEXT NOT NULL, version INTEGER NOT NULL,
      ext TEXT NOT NULL, blob TEXT NOT NULL, raw_blob TEXT, thumb_blob TEXT, bytes INTEGER, sha256 TEXT,
      source TEXT NOT NULL, params TEXT NOT NULL DEFAULT '{}', metrics TEXT NOT NULL DEFAULT '{}', analysis TEXT,
      created_at REAL NOT NULL,
      PRIMARY KEY (project, id, version)
    );
    CREATE TABLE prompt_history (
      project TEXT NOT NULL, id TEXT NOT NULL, ts REAL NOT NULL,
      prompt TEXT, negative_prompt TEXT, author TEXT, meta TEXT NOT NULL DEFAULT '{}'
    );
    CREATE INDEX prompt_history_asset ON prompt_history(project, id, ts);
    CREATE TABLE projects (
      project TEXT PRIMARY KEY, style_guide TEXT, defaults TEXT NOT NULL DEFAULT '{}', updated_at REAL
    );
    -- next version number of removed assets, so a re-created id never reuses a number
    CREATE TABLE id_counters (
      project TEXT NOT NULL, id TEXT NOT NULL, next_version INTEGER NOT NULL, PRIMARY KEY (project, id)
    );
    -- removed versions / assets; record is JSON {"version": <versions row>?, "asset": <assets row>?,
    -- "prompt_history": [...]?}; the blobs it names stay on disk until purged
    CREATE TABLE trash (
      trash_id INTEGER PRIMARY KEY AUTOINCREMENT, removed_at REAL NOT NULL,
      project TEXT NOT NULL, id TEXT NOT NULL, version INTEGER, record TEXT NOT NULL
    );
    """,
]

REF_RE = re.compile(r"^(?:(?P<project>[^:@/][^:@]*):)?(?P<id>[^@]+?)(?:@v?(?P<version>\d+))?$")
BLOB_RE = re.compile(r"^[0-9a-f]{32}$")
PLAIN_SQLITE = b"SQLite format 3\x00"


class StoreError(ValueError):
    pass


@dataclass
class Ref:
    project: str
    id: str
    version: int | None = None  # None = selected, else latest
    path: str | None = None     # set for external file references

    def __str__(self) -> str:
        if self.path:
            return self.path
        return f"{self.project}:{self.id}" + (f"@{self.version}" if self.version else "")


def parse_ref(s: str, default_project: str) -> Ref:
    s = s.strip()
    if s.startswith(("/", "~")):
        p = Path(s).expanduser()
        if not p.is_file():
            raise StoreError(f"reference file not found: {s}")
        return Ref(default_project, p.stem, None, str(p))
    m = REF_RE.match(s)
    if not m:
        raise StoreError(f"bad reference {s!r} (use id, id@3 or project:id@3)")
    return Ref(m["project"] or default_project, m["id"], int(m["version"]) if m["version"] else None)


def safe_name(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", s).strip("._") or "_"


def _j(s: str | None, default):
    if not s:
        return default
    try:
        return json.loads(s)
    except Exception:
        return default


class Store:
    def __init__(self, root: Path, keys: LibraryKeys, url_base: str | None = None):
        self.root = Path(root)
        self.keys = keys
        self.url_base = url_base  # e.g. http://127.0.0.1:8740/file/image -> "url" on every version
        self.blobs = self.root / "blobs"
        self.blobs.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.chmod(self.root, 0o700)
        self._lock = threading.RLock()
        db_path = self.root / "library.db"
        legacy = None
        if db_path.exists() and db_path.read_bytes()[:16] == PLAIN_SQLITE:
            legacy = self.root / "library.legacy.db"
            for suffix in ("", "-wal", "-shm"):
                src = Path(str(db_path) + suffix)
                if src.exists():
                    src.rename(Path(str(legacy) + suffix))
        self.db = sqlcipher3.connect(str(db_path), check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlcipher3.Row
        self.db.execute(f"PRAGMA key = \"x'{keys.db_key.hex()}'\"")
        try:
            self.db.execute("SELECT count(*) FROM sqlite_master").fetchone()
        except sqlcipher3.DatabaseError:
            raise CryptoError(f"cannot decrypt {db_path}: wrong key (Keychain item replaced?)") from None
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA temp_store=MEMORY")  # sorts / temp tables never spill to disk
        for f in self.root.glob("library.db*"):
            os.chmod(f, 0o600)
        self._migrate()
        if legacy:
            self._import_legacy(legacy)

    # ------------------------------------------------------------ plumbing

    def _migrate(self) -> None:
        with self._lock:
            have = self.db.execute("PRAGMA user_version").fetchone()[0]
            for n, sql in enumerate(MIGRATIONS[have:], start=have + 1):
                try:
                    self.db.executescript(f"BEGIN IMMEDIATE;\n{sql}\nPRAGMA user_version = {n};\nCOMMIT;")
                except Exception:
                    if self.db.in_transaction:
                        self.db.execute("ROLLBACK")
                    raise
                log.info("%s: schema -> v%d", self.root, n)

    @property
    def schema_version(self) -> int:
        return self._q("PRAGMA user_version")[0][0]

    def _q(self, sql: str, args: tuple = ()) -> list:
        with self._lock:
            return self.db.execute(sql, args).fetchall()

    def _x(self, sql: str, args: tuple = ()) -> None:
        with self._lock:
            self.db.execute(sql, args)

    @contextmanager
    def tx(self):
        """Group statements atomically (re-entrant: nested calls join the outer transaction)."""
        with self._lock:
            if self.db.in_transaction:
                yield
                return
            self.db.execute("BEGIN IMMEDIATE")
            try:
                yield
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise

    # ------------------------------------------------------------ blobs

    def _blob_path(self, name: str) -> Path:
        if not BLOB_RE.match(name or ""):
            raise StoreError(f"bad blob name {name!r}")
        return self.blobs / name[:2] / f"{name}.lge"

    def put_blob(self, data: bytes) -> str:
        name = secrets.token_hex(16)
        p = self._blob_path(name)
        p.parent.mkdir(exist_ok=True, mode=0o700)
        tmp = p.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as f:
            f.write(self.keys.seal(name, data))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
        return name

    def get_blob(self, name: str) -> bytes:
        p = self._blob_path(name)
        if not p.is_file():
            raise StoreError(f"media blob {name} is missing from {self.blobs}")
        return self.keys.open(name, p.read_bytes())

    def drop_blob(self, name: str | None) -> None:
        if name:
            self._blob_path(name).unlink(missing_ok=True)

    # ------------------------------------------------------------ projects

    def project(self, project: str) -> dict:
        rows = self._q("SELECT * FROM projects WHERE project=?", (project,))
        if not rows:
            return {"project": project, "style_guide": None, "defaults": {}}
        r = rows[0]
        return {"project": project, "style_guide": r["style_guide"], "defaults": _j(r["defaults"], {})}

    def set_project(self, project: str, style_guide: str | None = None, defaults: dict | None = None,
                    replace_defaults: bool = False) -> dict:
        cur = self.project(project)
        sg = cur["style_guide"] if style_guide is None else (style_guide or None)
        d = defaults if replace_defaults else {**cur["defaults"], **(defaults or {})}
        d = {k: v for k, v in d.items() if v is not None}
        self._x("INSERT INTO projects(project, style_guide, defaults, updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(project) DO UPDATE SET style_guide=excluded.style_guide, defaults=excluded.defaults, "
                "updated_at=excluded.updated_at", (project, sg, json.dumps(d), time.time()))
        return self.project(project)

    def projects(self) -> list[dict]:
        rows = self._q("SELECT project, COUNT(*) n FROM assets GROUP BY project ORDER BY project")
        names = {r["project"]: r["n"] for r in rows}
        for r in self._q("SELECT project FROM projects"):
            names.setdefault(r["project"], 0)
        return [{"project": p, "assets": n} for p, n in sorted(names.items())]

    # ------------------------------------------------------------ assets

    def get(self, project: str, asset_id: str) -> dict | None:
        rows = self._q("SELECT * FROM assets WHERE project=? AND id=?", (project, asset_id))
        return self._asset(rows[0]) if rows else None

    def require(self, project: str, asset_id: str) -> dict:
        a = self.get(project, asset_id)
        if not a:
            raise StoreError(f"unknown id {project}:{asset_id}")
        return a

    def _asset(self, r) -> dict:
        return {
            "project": r["project"], "id": r["id"], "prompt": r["prompt"], "negative_prompt": r["negative_prompt"],
            "brief": r["brief"], "spec": _j(r["spec"], {}), "tags": _j(r["tags"], []), "notes": r["notes"],
            "selected_version": r["selected_version"], "next_version": r["next_version"],
            "created_at": r["created_at"], "updated_at": r["updated_at"],
        }

    def _create_asset(self, project: str, asset_id: str, now: float) -> None:
        c = self._q("SELECT next_version FROM id_counters WHERE project=? AND id=?", (project, asset_id))
        self._x("INSERT INTO assets(project, id, next_version, created_at, updated_at) VALUES(?,?,?,?,?)",
                (project, asset_id, c[0][0] if c else 1, now, now))

    def upsert(self, project: str, asset_id: str, *, prompt=None, negative_prompt=None, brief=None, spec=None,
               tags=None, notes=None, selected_version=None, prompt_author: str = "manual",
               prompt_meta: dict | None = None) -> dict:
        """Create or update an asset. None leaves a field unchanged; spec is merged key by key (a None value
        deletes the key)."""
        if not asset_id or asset_id != asset_id.strip():
            raise StoreError(f"bad id {asset_id!r}")
        now = time.time()
        with self.tx():
            cur = self.get(project, asset_id)
            if cur is None:
                self._create_asset(project, asset_id, now)
                cur = self.get(project, asset_id)
            merged = dict(cur["spec"])
            for k, v in (spec or {}).items():
                if v is None:
                    merged.pop(k, None)
                else:
                    merged[k] = v
            if selected_version is not None and selected_version != 0:
                if not self.version(project, asset_id, selected_version):
                    raise StoreError(f"{project}:{asset_id} has no version {selected_version}")
            sel = cur["selected_version"] if selected_version is None else (selected_version or None)
            self._x(
                "UPDATE assets SET prompt=?, negative_prompt=?, brief=?, spec=?, tags=?, notes=?, selected_version=?, "
                "updated_at=? WHERE project=? AND id=?",
                (cur["prompt"] if prompt is None else prompt,
                 cur["negative_prompt"] if negative_prompt is None else negative_prompt,
                 cur["brief"] if brief is None else brief,
                 json.dumps(merged), json.dumps(cur["tags"] if tags is None else tags),
                 cur["notes"] if notes is None else notes, sel, now, project, asset_id))
            if (prompt is not None and prompt != cur["prompt"]) or (
                    negative_prompt is not None and negative_prompt != cur["negative_prompt"]):
                self._x("INSERT INTO prompt_history(project, id, ts, prompt, negative_prompt, author, meta) "
                        "VALUES(?,?,?,?,?,?,?)",
                        (project, asset_id, now, prompt if prompt is not None else cur["prompt"],
                         negative_prompt if negative_prompt is not None else cur["negative_prompt"],
                         prompt_author, json.dumps(prompt_meta or {})))
        return self.get(project, asset_id)

    def list(self, project: str | None = None, prefix: str | None = None, tag: str | None = None,
             limit: int = 200, offset: int = 0) -> list[dict]:
        sql, args = "SELECT * FROM assets WHERE 1=1", []
        if project:
            sql += " AND project=?"
            args.append(project)
        if prefix:
            sql += " AND id LIKE ? ESCAPE '\\'"
            args.append(prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
        if tag:
            sql += " AND EXISTS (SELECT 1 FROM json_each(assets.tags) WHERE value=?)"
            args.append(tag)
        sql += " ORDER BY project, id LIMIT ? OFFSET ?"
        args += [limit, offset]
        return [self._asset(r) for r in self._q(sql, tuple(args))]

    def prompt_history(self, project: str, asset_id: str, limit: int = 10) -> list[dict]:
        rows = self._q("SELECT * FROM prompt_history WHERE project=? AND id=? ORDER BY ts DESC LIMIT ?",
                       (project, asset_id, limit))
        return [{"ts": r["ts"], "prompt": r["prompt"], "negative_prompt": r["negative_prompt"], "author": r["author"],
                 "meta": _j(r["meta"], {})} for r in rows]

    # ------------------------------------------------------------ versions

    def url(self, project: str, asset_id: str, version: int) -> str | None:
        if not self.url_base:
            return None
        return f"{self.url_base}/{quote(project, safe='')}/{quote(asset_id, safe='')}/{version}"

    def _version(self, r) -> dict:
        return {
            "project": r["project"], "id": r["id"], "version": r["version"], "ext": r["ext"], "bytes": r["bytes"],
            "sha256": r["sha256"], "source": r["source"], "params": _j(r["params"], {}),
            "metrics": _j(r["metrics"], {}), "analysis": r["analysis"], "created_at": r["created_at"],
            "ref": f"{r['project']}:{r['id']}@{r['version']}", "url": self.url(r["project"], r["id"], r["version"]),
            "blob": r["blob"], "raw_blob": r["raw_blob"], "thumb_blob": r["thumb_blob"],
        }

    def versions(self, project: str, asset_id: str) -> list[dict]:
        rows = self._q("SELECT * FROM versions WHERE project=? AND id=? ORDER BY version", (project, asset_id))
        return [self._version(r) for r in rows]

    def version(self, project: str, asset_id: str, version: int) -> dict | None:
        rows = self._q("SELECT * FROM versions WHERE project=? AND id=? AND version=?", (project, asset_id, version))
        return self._version(rows[0]) if rows else None

    def reserve_versions(self, project: str, asset_id: str, n: int) -> list[int]:
        """Allocate n new version numbers (never reused)."""
        with self.tx():
            a = self.require(project, asset_id)
            start = a["next_version"]
            self._x("UPDATE assets SET next_version=? WHERE project=? AND id=?", (start + n, project, asset_id))
            return list(range(start, start + n))

    def add_version(self, project: str, asset_id: str, version: int, data: bytes, ext: str, raw: bytes | None,
                    source: str, params: dict | None = None, metrics: dict | None = None,
                    analysis: str | None = None) -> dict:
        """Encrypt data (and the untouched model output, raw) into blobs and record the version."""
        ext = ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        blob = self.put_blob(data)
        raw_blob = self.put_blob(raw) if raw is not None else None
        try:
            with self.tx():
                self._x("INSERT INTO versions(project, id, version, ext, blob, raw_blob, bytes, sha256, source, params, "
                        "metrics, analysis, created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (project, asset_id, version, ext, blob, raw_blob, len(data), hashlib.sha256(data).hexdigest(),
                         source, json.dumps(params or {}), json.dumps(metrics or {}), analysis, time.time()))
                self._x("UPDATE assets SET updated_at=? WHERE project=? AND id=?", (time.time(), project, asset_id))
        except Exception:
            self.drop_blob(blob)
            self.drop_blob(raw_blob)
            raise
        return self.version(project, asset_id, version)

    def set_version_fields(self, project: str, asset_id: str, version: int, *, analysis: str | None = None,
                           metrics: dict | None = None) -> None:
        if analysis is not None:
            self._x("UPDATE versions SET analysis=? WHERE project=? AND id=? AND version=?",
                    (analysis, project, asset_id, version))
        if metrics is not None:
            with self.tx():
                v = self.version(project, asset_id, version)
                if v:
                    self._x("UPDATE versions SET metrics=? WHERE project=? AND id=? AND version=?",
                            (json.dumps({**v["metrics"], **metrics}), project, asset_id, version))

    # ------------------------------------------------------------ media access (the only way to read files)

    def data(self, v: dict, raw: bool = False) -> bytes:
        """Decrypted bytes of a version (raw=True: the untouched model output, if kept). External refs are read from
        their path."""
        if v.get("path"):
            return Path(v["path"]).read_bytes()
        name = v["raw_blob"] if raw and v.get("raw_blob") else v["blob"]
        return self.get_blob(name)

    def thumbnail(self, v: dict, make) -> bytes:
        """Cached (encrypted) thumbnail of a version; make(bytes) -> bytes builds it on first use."""
        if v.get("path"):
            return make(self.data(v))
        if v.get("thumb_blob"):
            try:
                return self.get_blob(v["thumb_blob"])
            except StoreError:
                pass
        thumb = make(self.data(v))
        name = self.put_blob(thumb)
        self._x("UPDATE versions SET thumb_blob=? WHERE project=? AND id=? AND version=?",
                (name, v["project"], v["id"], v["version"]))
        self.drop_blob(v.get("thumb_blob"))
        return thumb

    # ------------------------------------------------------------ resolve

    def resolve(self, ref: Ref) -> dict:
        """Ref -> version dict (external file refs give a pseudo-version with source 'external' and a path)."""
        if ref.path:
            p = Path(ref.path)
            return {"project": None, "id": ref.id, "version": None, "path": ref.path, "ext": p.suffix.lower(),
                    "source": "external", "params": {}, "metrics": {}, "analysis": None, "ref": ref.path,
                    "url": None, "blob": None, "raw_blob": None, "thumb_blob": None}
        a = self.require(ref.project, ref.id)
        if ref.version:
            v = self.version(ref.project, ref.id, ref.version)
            if not v:
                raise StoreError(f"{ref.project}:{ref.id} has no version {ref.version}")
            return v
        if a["selected_version"]:
            v = self.version(ref.project, ref.id, a["selected_version"])
            if v:
                return v
        vs = self.versions(ref.project, ref.id)
        if not vs:
            raise StoreError(f"{ref.project}:{ref.id} has no versions yet")
        return vs[-1]

    # ------------------------------------------------------------ trash

    def _row(self, table: str, where: str, args: tuple) -> list[dict]:
        return [dict(r) for r in self._q(f"SELECT * FROM {table} WHERE {where}", args)]

    def remove(self, ref: Ref) -> dict:
        """Move one version (ref has a version) or the whole asset to the trash. Blobs stay until purge."""
        now = time.time()
        with self.tx():
            a = self.require(ref.project, ref.id)
            key = (ref.project, ref.id)
            if ref.version:
                rows = self._row("versions", "project=? AND id=? AND version=?", (*key, ref.version))
                if not rows:
                    raise StoreError(f"{ref.project}:{ref.id} has no version {ref.version}")
            else:
                rows = self._row("versions", "project=? AND id=? ORDER BY version", key)
            ids = []
            for r in rows:
                self._x("INSERT INTO trash(removed_at, project, id, version, record) VALUES(?,?,?,?,?)",
                        (now, *key, r["version"], json.dumps({"version": r})))
                ids.append(self.db.execute("SELECT last_insert_rowid()").fetchone()[0])
                self._x("DELETE FROM versions WHERE project=? AND id=? AND version=?", (*key, r["version"]))
            if ref.version:
                if a["selected_version"] == ref.version:
                    self._x("UPDATE assets SET selected_version=NULL WHERE project=? AND id=?", key)
                return {"removed": f"{ref.project}:{ref.id}@{ref.version}", "trash_ids": ids}
            record = {"asset": self._row("assets", "project=? AND id=?", key)[0],
                      "prompt_history": self._row("prompt_history", "project=? AND id=? ORDER BY ts", key)}
            self._x("INSERT INTO trash(removed_at, project, id, version, record) VALUES(?,?,?,NULL,?)",
                    (now, *key, json.dumps(record)))
            ids.append(self.db.execute("SELECT last_insert_rowid()").fetchone()[0])
            self._x("INSERT INTO id_counters(project, id, next_version) VALUES(?,?,?) ON CONFLICT(project, id) "
                    "DO UPDATE SET next_version=max(next_version, excluded.next_version)", (*key, a["next_version"]))
            self._x("DELETE FROM assets WHERE project=? AND id=?", key)
            self._x("DELETE FROM prompt_history WHERE project=? AND id=?", key)
            return {"removed": f"{ref.project}:{ref.id}", "versions": [r["version"] for r in rows], "trash_ids": ids}

    def trash_list(self, project: str | None = None, limit: int = 200) -> list[dict]:
        sql, args = "SELECT trash_id, removed_at, project, id, version, record FROM trash", ()
        if project:
            sql, args = sql + " WHERE project=?", (project,)
        out = []
        for r in self._q(sql + " ORDER BY trash_id DESC LIMIT ?", (*args, limit)):
            rec = _j(r["record"], {})
            v = rec.get("version") or {}
            out.append({k: x for k, x in {
                "trash_id": r["trash_id"], "removed": time.strftime("%Y-%m-%d %H:%M", time.localtime(r["removed_at"])),
                "ref": f"{r['project']}:{r['id']}" + (f"@{r['version']}" if r["version"] else " (asset record)"),
                "bytes": v.get("bytes"), "prompt": (_j(v.get("params"), {}).get("prompt") or "")[:100] or None,
            }.items() if x is not None})
        return out

    def restore(self, trash_ids: list[int]) -> dict:
        """Put trashed versions / asset records back. Restoring a version of a removed asset recreates the asset
        (from its trashed asset record when there is one)."""
        restored, errors = [], []
        rows = sorted((r for r in (self._q("SELECT * FROM trash WHERE trash_id=?", (int(t),)) for t in trash_ids)
                       if r), key=lambda r: (r[0]["version"] is not None, r[0]["trash_id"]))
        found = {r[0]["trash_id"] for r in rows}
        errors += [{"trash_id": t, "error": "not in trash"} for t in trash_ids if int(t) not in found]
        for (r,) in rows:
            try:
                with self.tx():
                    rec = _j(r["record"], {})
                    key = (r["project"], r["id"])
                    if rec.get("asset"):
                        if self.get(*key):
                            raise StoreError(f"{key[0]}:{key[1]} exists again; restore its versions instead")
                        self._restore_asset(rec)
                    if rec.get("version"):
                        if not self.get(*key):
                            self._restore_asset_for(*key)
                        v = rec["version"]
                        if self.version(*key, v["version"]):
                            raise StoreError(f"{key[0]}:{key[1]}@{v['version']} already exists")
                        cols = list(v)
                        self._x(f"INSERT INTO versions({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                                tuple(v[c] for c in cols))
                        self._x("UPDATE assets SET next_version=max(next_version, ?) WHERE project=? AND id=?",
                                (v["version"] + 1, *key))
                    self._x("DELETE FROM trash WHERE trash_id=?", (r["trash_id"],))
                restored.append({"trash_id": r["trash_id"], "ref": f"{key[0]}:{key[1]}"
                                 + (f"@{rec['version']['version']}" if rec.get("version") else "")})
            except StoreError as e:
                errors.append({"trash_id": r["trash_id"], "error": str(e)})
        return {"restored": restored, **({"errors": errors} if errors else {})}

    def _restore_asset(self, rec: dict) -> None:
        a = rec["asset"]
        c = self._q("SELECT next_version FROM id_counters WHERE project=? AND id=?", (a["project"], a["id"]))
        a = {**a, "next_version": max(a["next_version"], c[0][0] if c else 1), "selected_version": None}
        cols = list(a)
        self._x(f"INSERT INTO assets({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})", tuple(a[k] for k in cols))
        for h in rec.get("prompt_history") or []:
            cols = list(h)
            self._x(f"INSERT INTO prompt_history({', '.join(cols)}) VALUES({', '.join('?' * len(cols))})",
                    tuple(h[k] for k in cols))

    def _restore_asset_for(self, project: str, asset_id: str) -> None:
        rows = self._q("SELECT * FROM trash WHERE project=? AND id=? AND version IS NULL ORDER BY trash_id DESC "
                       "LIMIT 1", (project, asset_id))
        if rows:
            self._restore_asset(_j(rows[0]["record"], {}))
            self._x("DELETE FROM trash WHERE trash_id=?", (rows[0]["trash_id"],))
        else:
            self._create_asset(project, asset_id, time.time())

    def purge(self, trash_ids: list[int] | None = None, older_than_days: float | None = None,
              everything: bool = False) -> dict:
        """Permanently delete trashed entries and their blobs."""
        if trash_ids:
            rows = [r for t in trash_ids for r in self._q("SELECT * FROM trash WHERE trash_id=?", (int(t),))]
        elif older_than_days is not None:
            rows = self._q("SELECT * FROM trash WHERE removed_at < ?", (time.time() - float(older_than_days) * 86400,))
        elif everything:
            rows = self._q("SELECT * FROM trash")
        else:
            raise StoreError("purge needs trash_ids, older_than_days or all=true")
        freed = 0
        for r in rows:
            v = _j(r["record"], {}).get("version") or {}
            with self.tx():
                self._x("DELETE FROM trash WHERE trash_id=?", (r["trash_id"],))
            for k in ("blob", "raw_blob", "thumb_blob"):
                if v.get(k):
                    p = self._blob_path(v[k])
                    freed += p.stat().st_size if p.exists() else 0
                    self.drop_blob(v[k])
        return {"purged": len(rows), "freed_mb": round(freed / 1e6, 2)}

    # ------------------------------------------------------------ maintenance

    def stats(self) -> dict:
        size = sum(p.stat().st_size for p in self.blobs.rglob("*.lge"))
        db = sum(p.stat().st_size for p in self.root.glob("library.db*"))
        return {"schema": self.schema_version, "projects": len(self.projects()),
                "assets": self._q("SELECT count(*) FROM assets")[0][0],
                "versions": self._q("SELECT count(*) FROM versions")[0][0],
                "trash": self._q("SELECT count(*) FROM trash")[0][0],
                "blobs_mb": round(size / 1e6, 1), "db_mb": round(db / 1e6, 2)}

    def referenced_blobs(self) -> set[str]:
        names = set()
        for r in self._q("SELECT blob, raw_blob, thumb_blob FROM versions"):
            names.update(x for x in r if x)
        for (rec,) in self._q("SELECT record FROM trash"):
            v = _j(rec, {}).get("version") or {}
            names.update(v[k] for k in ("blob", "raw_blob", "thumb_blob") if v.get(k))
        return names

    def verify(self, fix: bool = False) -> dict:
        """Decrypt every live blob and check its hash; find missing and orphaned blobs (fix=True deletes orphans
        and stale temp files)."""
        bad, missing = [], []
        for r in self._q("SELECT project, id, version, blob, raw_blob, thumb_blob, sha256 FROM versions"):
            ref = f"{r['project']}:{r['id']}@{r['version']}"
            for k in ("blob", "raw_blob", "thumb_blob"):
                if not r[k]:
                    continue
                try:
                    data = self.get_blob(r[k])
                    if k == "blob" and r["sha256"] and hashlib.sha256(data).hexdigest() != r["sha256"]:
                        bad.append(f"{ref} ({k}: hash mismatch)")
                except StoreError:
                    missing.append(f"{ref} ({k})")
                except CryptoError as e:
                    bad.append(f"{ref} ({k}: {e})")
        refs = self.referenced_blobs()
        orphans = [p for p in self.blobs.rglob("*.lge") if p.stem not in refs]
        temps = list(self.blobs.rglob("*.tmp"))
        if fix:
            for p in orphans + temps:
                p.unlink(missing_ok=True)
        return {"ok": not bad and not missing, "checked_versions": self._q("SELECT count(*) FROM versions")[0][0],
                "bad": bad, "missing": missing, "orphans": len(orphans), "temp_files": len(temps),
                **({"removed_orphans": len(orphans) + len(temps)} if fix else {})}

    # ------------------------------------------------------------ one-time import of a plaintext (v0) library

    def _import_legacy(self, legacy: Path) -> None:
        """Encrypt a pre-encryption library (library.db + files/ + trash/ + .thumbs/) into this store, then delete
        the plaintext copies."""
        old = sqlite3.connect(str(legacy))
        old.row_factory = sqlite3.Row
        n = 0
        with self.tx():
            for r in old.execute("SELECT * FROM projects"):
                self._x("INSERT OR REPLACE INTO projects VALUES(?,?,?,?)", tuple(r))
            for r in old.execute("SELECT * FROM assets"):
                self._x("INSERT OR REPLACE INTO assets VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", tuple(r))
            for r in old.execute("SELECT * FROM prompt_history"):
                self._x("INSERT INTO prompt_history VALUES(?,?,?,?,?,?,?)", tuple(r))
        for r in old.execute("SELECT * FROM versions"):
            f = self.root / r["file"]
            if not f.is_file():
                log.warning("legacy import: %s:%s@%s file missing, skipped", r["project"], r["id"], r["version"])
                continue
            raw = (self.root / r["raw_file"]) if r["raw_file"] else None
            self.add_version(r["project"], r["id"], r["version"], f.read_bytes(), f.suffix,
                             raw.read_bytes() if raw and raw.is_file() else None, r["source"],
                             _j(r["params"], {}), _j(r["metrics"], {}), r["analysis"])
            n += 1
        old.close()
        # files removed before encryption: trash/<stamp>/<project>/<id>/[raw/]v<N>.<ext>
        t = 0
        for f in sorted((self.root / "trash").rglob("v*.*")):
            m = re.match(r"v(\d+)$", f.stem)
            if not m or f.parent.name == "raw":
                continue
            rel = f.relative_to(self.root / "trash").parts  # stamp, project, id, file
            if len(rel) != 4:
                continue
            raw = f.parent / "raw" / f.name
            row = {"project": rel[1], "id": rel[2], "version": int(m[1]), "ext": f.suffix.lower(),
                   "blob": self.put_blob(f.read_bytes()), "raw_blob": self.put_blob(raw.read_bytes()) if raw.is_file()
                   else None, "thumb_blob": None, "bytes": f.stat().st_size, "sha256": hashlib.sha256(
                       f.read_bytes()).hexdigest(), "source": "legacy-trash", "params": "{}", "metrics": "{}",
                   "analysis": None, "created_at": f.stat().st_mtime}
            self._x("INSERT INTO trash(removed_at, project, id, version, record) VALUES(?,?,?,?,?)",
                    (f.stat().st_mtime, rel[1], rel[2], int(m[1]), json.dumps({"version": row})))
            t += 1
        for d in ("files", "trash", ".thumbs"):
            shutil.rmtree(self.root / d, ignore_errors=True)
        for suffix in ("", "-wal", "-shm"):
            Path(str(legacy) + suffix).unlink(missing_ok=True)
        log.info("%s: encrypted %d legacy versions and %d trashed files; plaintext removed", self.root, n, t)

    # ------------------------------------------------------------ summaries

    @staticmethod
    def public(v: dict) -> dict:
        """A version dict without internal blob names."""
        return {k: x for k, x in v.items() if k not in ("blob", "raw_blob", "thumb_blob") and x not in (None, {}, "")}

    def summary(self, a: dict, with_versions: bool = True) -> dict:
        vs = self.versions(a["project"], a["id"]) if with_versions else []
        out = {
            "ref": f"{a['project']}:{a['id']}", "id": a["id"], "project": a["project"],
            "prompt": a["prompt"], "negative_prompt": a["negative_prompt"] or None, "brief": a["brief"],
            "spec": a["spec"], "tags": a["tags"] or None, "notes": a["notes"],
            "selected_version": a["selected_version"],
        }
        if with_versions:
            out["versions"] = [{k: x for k, x in {
                "version": v["version"], "url": v["url"], "format": v["ext"].lstrip("."), "source": v["source"],
                "analysis": v["analysis"], "metrics": v["metrics"] or None}.items() if x is not None} for v in vs]
        return {k: v for k, v in out.items() if v not in (None, "", [], {})}
