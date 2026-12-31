"""Read-only RadioDJ database reader (v3 / InnoDB aware, v2 tolerant).

Nothing here writes to RadioDJ. The code inspects the schema at connect time
and picks table and column names from small candidate lists, so small schema
differences between RadioDJ versions do not break the app.
"""
from __future__ import annotations

from typing import Any

import pymysql


class RadioDJError(RuntimeError):
    pass


# Candidate column names seen in RadioDJ databases (lower case compare).
SONG_COLUMNS = {
    "id": ["id"],
    "artist": ["artist"],
    "title": ["title"],
    "path": ["path", "filename", "file"],
    "duration": ["duration", "length"],
    "id_subcat": ["id_subcat", "subcat_id", "id_subcategory"],
    "id_genre": ["id_genre", "genre_id"],
    "enabled": ["enabled"],
    "song_type": ["song_type", "type"],
    "bpm": ["bpm"],
}
LOOKUP_COLUMNS = {
    "id": ["id"],
    "name": ["name", "title"],
    "parent": ["parentid", "id_category", "category_id", "id_cat", "parent", "parent_id"],
}


def _pick(cols: list[str], candidates: list[str]) -> str | None:
    lower = {c.lower(): c for c in cols}
    for cand in candidates:
        if cand in lower:
            return lower[cand]
    return None


class RadioDJReader:
    def __init__(self, host: str, port: int, database: str, user: str, password: str) -> None:
        self.host = host
        self.port = int(port)
        self.database = database
        self.user = user
        self.password = password
        self._schema: dict[str, list[str]] | None = None

    def _connect(self):
        try:
            conn = pymysql.connect(
                host=self.host, port=self.port, user=self.user, password=self.password,
                database=self.database, charset="utf8mb4", autocommit=True,
                connect_timeout=5, read_timeout=15, write_timeout=5,
                cursorclass=pymysql.cursors.DictCursor,
            )
        except Exception as exc:
            raise RadioDJError(f"Cannot connect to RadioDJ database: {exc}") from exc
        # Ask the server to refuse writes on this session too (belt and braces).
        try:
            with conn.cursor() as cur:
                cur.execute("SET SESSION TRANSACTION READ ONLY")
        except Exception:
            pass
        return conn

    def _tables_and_columns(self, conn) -> dict[str, list[str]]:
        with conn.cursor() as cur:
            cur.execute("SHOW TABLES")
            tables = [list(r.values())[0] for r in cur.fetchall()]
        out: dict[str, list[str]] = {}
        for table in tables:
            with conn.cursor() as cur:
                cur.execute(f"SHOW COLUMNS FROM `{table}`")
                out[table] = [r["Field"] for r in cur.fetchall()]
        return out

    def _schema_for(self, conn, refresh: bool = False) -> dict[str, list[str]]:
        if refresh or self._schema is None:
            self._schema = self._tables_and_columns(conn)
        return self._schema

    def _find_table(self, schema: dict[str, list[str]], candidates: list[str]) -> str | None:
        lower = {t.lower(): t for t in schema}
        for cand in candidates:
            if cand in lower:
                return lower[cand]
        return None

    def test_connection(self) -> dict[str, Any]:
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT VERSION() AS v")
                version = cur.fetchone()["v"]
            schema = self._tables_and_columns(conn)
            songs = self._find_table(schema, ["songs"])
            if not songs:
                raise RadioDJError("No 'songs' table found in database.")
            return {
                "server_version": version,
                "tables": sorted(schema.keys()),
                "songs_table": songs,
                "song_columns": schema[songs],
            }
        finally:
            conn.close()

    def _read_lookup(self, conn, schema: dict[str, list[str]], table: str | None) -> dict[int, dict]:
        if not table:
            return {}
        cols = schema[table]
        id_c = _pick(cols, LOOKUP_COLUMNS["id"])
        name_c = _pick(cols, LOOKUP_COLUMNS["name"])
        parent_c = _pick(cols, LOOKUP_COLUMNS["parent"])
        if not id_c or not name_c:
            return {}
        parent_sql = f", `{parent_c}` AS parent" if parent_c else ", NULL AS parent"
        with conn.cursor() as cur:
            cur.execute(f"SELECT `{id_c}` AS id, `{name_c}` AS name{parent_sql} FROM `{table}`")
            rows = cur.fetchall()
        return {int(r["id"]): {"name": r["name"] or "", "parent": r["parent"]} for r in rows}

    def _load_lookups(self, conn, schema: dict[str, list[str]]) -> tuple[dict, dict, dict]:
        categories_t = self._find_table(schema, ["categories", "category"])
        subcats_t = self._find_table(schema, ["subcategories", "subcategory", "subcats"])
        genres_t = self._find_table(schema, ["genres", "genre"])
        return (
            self._read_lookup(conn, schema, categories_t),
            self._read_lookup(conn, schema, subcats_t),
            self._read_lookup(conn, schema, genres_t),
        )

    def _song_select(self, cols: list[str]) -> str:
        sel = {}
        for field, cands in SONG_COLUMNS.items():
            col = _pick(cols, cands)
            if col:
                sel[field] = f"`{col}` AS `{field}`"
        if "id" not in sel or "path" not in sel:
            raise RadioDJError(f"Songs table columns not recognised: {cols}")
        return ", ".join(sel.values())

    def _convert_rows(self, raw: list[dict], categories: dict, subcats: dict, genres: dict) -> list[dict]:
        out_rows = []
        for r in raw:
            id_subcat = r.get("id_subcat")
            id_genre = r.get("id_genre")
            sub = subcats.get(int(id_subcat)) if id_subcat is not None else None
            cat = categories.get(int(sub["parent"])) if sub and sub["parent"] is not None else None
            genre = genres.get(int(id_genre)) if id_genre is not None else None
            out_rows.append(
                {
                    "id": int(r["id"]),
                    "artist": (r.get("artist") or "").strip(),
                    "title": (r.get("title") or "").strip(),
                    "path": (r.get("path") or "").strip(),
                    "duration": float(r["duration"]) if r.get("duration") not in (None, "") else None,
                    "enabled": 1 if r.get("enabled") is None else int(r["enabled"]),
                    "song_type": 0 if r.get("song_type") is None else int(r["song_type"]),
                    "id_subcat": int(id_subcat) if id_subcat is not None else None,
                    "id_genre": int(id_genre) if id_genre is not None else None,
                    "category": cat["name"] if cat else "",
                    "subcategory": sub["name"] if sub else "",
                    "genre": genre["name"] if genre else "",
                    "bpm": float(r["bpm"]) if r.get("bpm") not in (None, "", 0) else None,
                }
            )
        return out_rows

    def fetch_library(self) -> dict[str, Any]:
        """Read categories, subcategories, genres and all songs. Returns a snapshot dict."""
        conn = self._connect()
        try:
            schema = self._schema_for(conn, refresh=True)
            songs_t = self._find_table(schema, ["songs"])
            if not songs_t:
                raise RadioDJError("No 'songs' table found in database.")
            categories, subcats, genres = self._load_lookups(conn, schema)
            cols = schema[songs_t]
            select_sql = self._song_select(cols)
            query = f"SELECT {select_sql} FROM `{songs_t}`"
            with conn.cursor() as cur:
                cur.execute("SELECT UNIX_TIMESTAMP(NOW()) AS now_epoch")
                now_epoch = float(cur.fetchone()["now_epoch"])
                cur.execute(query)
                raw = cur.fetchall()
            out_rows = self._convert_rows(raw, categories, subcats, genres)
            return {
                "categories": categories,
                "subcategories": subcats,
                "genres": genres,
                "songs": out_rows,
                "now_epoch": now_epoch,
            }
        finally:
            conn.close()

    def fetch_library_incremental(self, since_epoch: float) -> dict[str, Any]:
        """Read only songs added or changed at or after since_epoch.

        Uses RadioDJ's date_added and date_modified columns. If the table has
        neither column, returns unsupported=True so the caller can use full sync.
        """
        conn = self._connect()
        try:
            schema = self._schema_for(conn)
            songs_t = self._find_table(schema, ["songs"])
            if not songs_t:
                raise RadioDJError("No 'songs' table found in database.")
            cols = schema[songs_t]
            added_c = _pick(cols, ["date_added"])
            modified_c = _pick(cols, ["date_modified"])
            with conn.cursor() as cur:
                cur.execute("SELECT UNIX_TIMESTAMP(NOW()) AS now_epoch")
                now_epoch = float(cur.fetchone()["now_epoch"])
            if not added_c and not modified_c:
                return {"songs": [], "categories": {}, "subcategories": {}, "genres": {},
                        "now_epoch": now_epoch, "unsupported": True}
            categories, subcats, genres = self._load_lookups(conn, schema)
            select_sql = self._song_select(cols)
            conds = []
            params: list[float] = []
            since = float(since_epoch)
            if added_c:
                conds.append(f"`{added_c}` >= FROM_UNIXTIME(%s)")
                params.append(since)
            if modified_c:
                conds.append(f"`{modified_c}` >= FROM_UNIXTIME(%s)")
                params.append(since)
            query = f"SELECT {select_sql} FROM `{songs_t}` WHERE " + " OR ".join(conds)
            with conn.cursor() as cur:
                cur.execute(query, params)
                raw = cur.fetchall()
            out_rows = self._convert_rows(raw, categories, subcats, genres)
            return {
                "categories": categories,
                "subcategories": subcats,
                "genres": genres,
                "songs": out_rows,
                "now_epoch": now_epoch,
                "unsupported": False,
            }
        finally:
            conn.close()
