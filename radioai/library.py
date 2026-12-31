"""Local SQLite cache: RadioDJ song list, analysis results, tags, play log.

RadioDJ stays the source of truth for songs. This cache never writes to RadioDJ.

The cache uses SQLite WAL mode and one connection per thread. Readers (library
view, queue fill, playback) never wait for the background sync writer and
never hold a shared lock while SQLite reads 90,000 songs.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any, Iterable

from .config import DB_FILE, DATA_DIR


def track_key(track_id: int, path: str) -> str:
    return f"{track_id}|{path}"


def _unicode_nocase(a: str | None, b: str | None) -> int:
    """Case-insensitive sort that also folds accented letters (Måneskin, MØ)."""
    la = (a or "").lower()
    lb = (b or "").lower()
    return (la > lb) - (la < lb)


class Library:
    def __init__(self) -> None:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        self._write_lock = threading.Lock()
        self._conns_lock = threading.Lock()
        self._conns: list[tuple[threading.Thread, sqlite3.Connection]] = []
        self._local = threading.local()
        # kept for compatibility; main thread uses this connection
        self._conn = self._open_conn()
        self._local.conn = self._conn
        self._init_schema()

    def _open_conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(DB_FILE, timeout=10.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        conn.create_collation("UNICODE_NOCASE", _unicode_nocase)
        with self._conns_lock:
            self._conns.append((threading.current_thread(), conn))
        return conn

    def _prune_dead_conns(self) -> None:
        """Close connections owned by short-lived threads that have exited."""
        me = threading.current_thread()
        keep: list[tuple[threading.Thread, sqlite3.Connection]] = []
        with self._conns_lock:
            for owner, conn in self._conns:
                if owner is me or owner.is_alive():
                    keep.append((owner, conn))
                else:
                    try:
                        conn.close()
                    except Exception:
                        pass
            self._conns = keep

    def _conn_for_thread(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            self._prune_dead_conns()
            conn = self._open_conn()
            self._local.conn = conn
        return conn

    def _init_schema(self) -> None:
        with self._write_lock:
            conn = self._conn_for_thread()
            # WAL lets readers run while the sync thread writes.
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            with conn:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS tracks (
                        id INTEGER PRIMARY KEY,
                        artist TEXT, title TEXT, path TEXT, duration REAL,
                        enabled INTEGER DEFAULT 1, song_type INTEGER DEFAULT 0,
                        id_subcat INTEGER, id_genre INTEGER,
                        category TEXT, subcategory TEXT, genre TEXT,
                        radiodj_bpm REAL,
                        absent INTEGER DEFAULT 0,
                        synced_at REAL
                    );
                    CREATE TABLE IF NOT EXISTS analysis (
                        track_key TEXT PRIMARY KEY,
                        track_id INTEGER, path TEXT,
                        bpm REAL, bpm_conf REAL, key TEXT, key_conf REAL,
                        energy REAL, mood TEXT,
                        intro_end REAL, outro_start REAL, drop_at REAL, duration REAL,
                        beat_offset REAL DEFAULT 0,
                        updated REAL
                    );
                    CREATE TABLE IF NOT EXISTS tags (
                        track_key TEXT PRIMARY KEY,
                        genre TEXT, mood TEXT, language TEXT,
                        energy_hint TEXT, updated REAL
                    );
                    CREATE TABLE IF NOT EXISTS play_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        track_id INTEGER, artist TEXT, played_at REAL
                    );
                    CREATE TABLE IF NOT EXISTS meta (
                        key TEXT PRIMARY KEY,
                        value TEXT
                    );
                    """
                )
                cols = [r["name"] for r in conn.execute("PRAGMA table_info(play_log)").fetchall()]
                if "title" not in cols:
                    conn.execute("ALTER TABLE play_log ADD COLUMN title TEXT DEFAULT ''")

    # ---- tracks ----
    _TRACK_WRITE = (
        """INSERT INTO tracks (id,artist,title,path,duration,enabled,song_type,
            id_subcat,id_genre,category,subcategory,genre,radiodj_bpm,absent,synced_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,0,?)
           ON CONFLICT(id) DO UPDATE SET
            artist=excluded.artist,title=excluded.title,path=excluded.path,
            duration=excluded.duration,enabled=excluded.enabled,
            song_type=excluded.song_type,id_subcat=excluded.id_subcat,
            id_genre=excluded.id_genre,category=excluded.category,
            subcategory=excluded.subcategory,genre=excluded.genre,
            radiodj_bpm=excluded.radiodj_bpm,absent=0,synced_at=excluded.synced_at"""
    )
    _WRITE_CHUNK = 1000

    def upsert_tracks(self, rows: Iterable[dict[str, Any]]) -> tuple[int, int]:
        """Insert or update songs from RadioDJ. Returns (added, changed).

        Comparison and reading run without the write lock. Writes are short
        transactions in small chunks, so readers never wait for the whole sync.
        """
        added = changed = 0
        now = time.time()
        conn = self._conn_for_thread()
        raw = conn.execute(
            "SELECT id,artist,title,path,duration,enabled,id_subcat,id_genre,radiodj_bpm,"
            "category,subcategory,genre,absent FROM tracks"
        ).fetchall()
        existing = {r[0]: r for r in raw}
        pending: list[tuple] = []
        for row in rows:
            fields = (
                row.get("artist", ""), row.get("title", ""), row.get("path", ""),
                row.get("duration"), int(row.get("enabled", 1)), int(row.get("song_type", 0)),
                row.get("id_subcat"), row.get("id_genre"), row.get("category", ""),
                row.get("subcategory", ""), row.get("genre", ""), row.get("bpm"),
            )
            old = existing.get(row["id"])
            if old is None:
                added += 1
            else:
                core_same = (
                    (old[1], old[2], old[3], old[4], old[5], old[6], old[7], old[8])
                    == (fields[0], fields[1], fields[2], fields[3], fields[4], fields[6], fields[7], fields[11])
                )
                names_same = (old[9], old[10], old[11]) == fields[8:11]
                if not core_same or old[12]:
                    changed += 1
                elif names_same:
                    continue
            pending.append((row["id"], *fields, now))
            if len(pending) >= self._WRITE_CHUNK:
                self._write_track_chunk(pending)
                pending = []
        if pending:
            self._write_track_chunk(pending)
        return added, changed

    def _write_track_chunk(self, chunk: list[tuple]) -> None:
        """Write one small batch in its own transaction and write-lock scope."""
        with self._write_lock:
            conn = self._conn_for_thread()
            with conn:
                conn.executemany(self._TRACK_WRITE, chunk)

    def mark_absent(self, seen_ids: set[int]) -> int:
        conn = self._conn_for_thread()
        raw = conn.execute("SELECT id FROM tracks WHERE absent=0").fetchall()
        gone = [r[0] for r in raw if r[0] not in seen_ids]
        for i in range(0, len(gone), self._WRITE_CHUNK):
            chunk = [(tid,) for tid in gone[i:i + self._WRITE_CHUNK]]
            with self._write_lock:
                c = self._conn_for_thread()
                with c:
                    c.executemany("UPDATE tracks SET absent=1 WHERE id=?", chunk)
        return len(gone)

    def all_tracks(self, include_disabled: bool = False) -> list[dict]:
        q = "SELECT * FROM tracks WHERE absent=0"
        if not include_disabled:
            q += " AND enabled=1"
        q += " ORDER BY artist, title"
        conn = self._conn_for_thread()
        return [dict(r) for r in conn.execute(q).fetchall()]

    def radiodj_subcategory_tree(self) -> dict[str, list[str]]:
        """Category -> subcategory names saved from the RadioDJ parent ids."""
        raw = self.get_meta("radiodj_subcategory_tree")
        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except Exception:
            return {}
        if not isinstance(data, dict):
            return {}
        out: dict[str, list[str]] = {}
        for cat, subs in data.items():
            if isinstance(subs, list):
                out[str(cat)] = sorted({str(s).strip() for s in subs if str(s).strip()})
        return out

    _LIB_SORT = {
        "title": ("t.title COLLATE UNICODE_NOCASE",),
        "artist": ("t.artist COLLATE UNICODE_NOCASE",),
        "cat": ("COALESCE(t.category,'') COLLATE UNICODE_NOCASE",
                "COALESCE(t.subcategory,'') COLLATE UNICODE_NOCASE",
                "COALESCE(t.genre,'') COLLATE UNICODE_NOCASE"),
        "bpm": ("COALESCE(a.bpm, t.radiodj_bpm)",),
        "key": ("a.key COLLATE UNICODE_NOCASE",),
    }

    def library_page(self, query: str = "", category: str = "All categories",
                     subcategory: str = "All subcategories", limit: int = 400,
                     sort: str = "artist", desc: bool = False) -> dict:
        """Return only the rows needed for the library view (bounded by limit)."""
        conn = self._conn_for_thread()
        total = int(conn.execute(
            "SELECT COUNT(*) FROM tracks WHERE absent=0 AND enabled=1"
        ).fetchone()[0])
        cats = [r[0] for r in conn.execute(
            "SELECT DISTINCT COALESCE(NULLIF(TRIM(category),''),'Uncategorised') AS c "
            "FROM tracks WHERE absent=0 AND enabled=1 ORDER BY c"
        ).fetchall()]
        if category and category != "All categories" and category not in cats:
            category = "All categories"
        where = ["t.absent=0", "t.enabled=1"]
        params: list[Any] = []
        if category and category != "All categories":
            where.append("COALESCE(NULLIF(TRIM(t.category),''),'Uncategorised') = ?")
            params.append(category)
        # Subcategory list follows the selected category.
        sub_where = ["absent=0", "enabled=1", "COALESCE(NULLIF(TRIM(subcategory),''),'') <> ''"]
        sub_params: list[Any] = []
        if category and category != "All categories":
            sub_where.append("COALESCE(NULLIF(TRIM(category),''),'Uncategorised') = ?")
            sub_params.append(category)
        sub_set = {r[0] for r in conn.execute(
            "SELECT DISTINCT TRIM(subcategory) AS s FROM tracks WHERE " + " AND ".join(sub_where),
            sub_params
        ).fetchall()}
        # Add subcategories that RadioDJ lists under the parent category id,
        # even when they have no songs in the cache yet.
        tree = self.radiodj_subcategory_tree()
        if category and category != "All categories":
            sub_set.update(tree.get(category, []))
        elif category == "All categories":
            for cat in cats:
                sub_set.update(tree.get(cat, []))
        subcats = sorted(s for s in sub_set if s)
        if subcategory and subcategory != "All subcategories" and subcategory not in subcats:
            subcategory = "All subcategories"
        if subcategory and subcategory != "All subcategories":
            where.append("TRIM(COALESCE(t.subcategory,'')) = ?")
            params.append(subcategory)
        q = (query or "").strip().lower()
        if q:
            like = f"%{q}%"
            where.append(
                "(LOWER(COALESCE(t.artist,'')) LIKE ? OR LOWER(COALESCE(t.title,'')) LIKE ? "
                "OR LOWER(COALESCE(t.category,'')) LIKE ? OR LOWER(COALESCE(t.subcategory,'')) LIKE ? "
                "OR LOWER(COALESCE(t.genre,'')) LIKE ?)"
            )
            params.extend([like] * 5)
        if sort not in self._LIB_SORT:
            sort = "artist"
        order: list[str] = []
        direction = "DESC" if desc else "ASC"
        if sort == "bpm":
            order.append("(COALESCE(a.bpm, t.radiodj_bpm) IS NULL)")
        for term in self._LIB_SORT[sort]:
            order.append(f"{term} {direction}")
        order.append("t.title COLLATE UNICODE_NOCASE ASC")
        order.append("t.id ASC")
        sql = (
            "SELECT t.id AS id,t.title AS title,t.artist AS artist,t.path AS path,"
            "t.category AS category,t.subcategory AS subcategory,t.genre AS genre,"
            "t.radiodj_bpm AS radiodj_bpm,a.bpm AS analysis_bpm,a.key AS analysis_key "
            "FROM tracks t LEFT JOIN analysis a ON a.track_key = "
            "(CAST(t.id AS TEXT) || '|' || COALESCE(t.path,'')) "
            "WHERE " + " AND ".join(where) +
            " ORDER BY " + ", ".join(order) + " LIMIT ?"
        )
        rows = conn.execute(sql, (*params, int(limit))).fetchall()
        out = []
        for r in rows:
            bpm = r["analysis_bpm"] or r["radiodj_bpm"] or None
            out.append({
                "id": r["id"],
                "title": r["title"] or "",
                "artist": r["artist"] or "",
                "cat": " / ".join(x for x in (r["category"], r["subcategory"], r["genre"]) if x),
                "bpm": bpm,
                "key": r["analysis_key"] or "",
            })
        return {"rows": out, "categories": cats, "subcategories": subcats, "total": total,
                "sort": sort, "desc": bool(desc)}

    def category_tree(self) -> dict[str, list[str]]:
        """Map each category name to its sorted subcategory names (for pickers)."""
        conn = self._conn_for_thread()
        out: dict[str, set[str]] = {}
        for r in conn.execute(
            "SELECT COALESCE(NULLIF(TRIM(category),''),'Uncategorised') AS c, "
            "TRIM(COALESCE(subcategory,'')) AS s FROM tracks "
            "WHERE absent=0 AND enabled=1"
        ).fetchall():
            out.setdefault(r[0], set())
            if r[1]:
                out[r[0]].add(r[1])
        return {c: sorted(subs) for c, subs in sorted(out.items())}

    def subcategory_names(self) -> list[str]:
        conn = self._conn_for_thread()
        rows = conn.execute(
            "SELECT DISTINCT TRIM(subcategory) AS s FROM tracks "
            "WHERE absent=0 AND enabled=1 AND TRIM(COALESCE(subcategory,'')) <> '' ORDER BY s"
        ).fetchall()
        return [r["s"] for r in rows]

    def category_names(self) -> list[str]:
        """All category names seen in the local cache, including filtered-out (absent) rows."""
        # kept for settings servers; the pickers use category_tree()
        conn = self._conn_for_thread()
        rows = conn.execute(
            "SELECT DISTINCT category FROM tracks WHERE category IS NOT NULL AND category <> '' ORDER BY category"
        ).fetchall()
        return [r["category"] for r in rows]

    def get_track(self, track_id: int) -> dict | None:
        conn = self._conn_for_thread()
        row = conn.execute("SELECT * FROM tracks WHERE id=?", (track_id,)).fetchone()
        return dict(row) if row else None

    def set_duration(self, track_id: int, duration: float) -> None:
        with self._write_lock:
            conn = self._conn_for_thread()
            with conn:
                conn.execute("UPDATE tracks SET duration=? WHERE id=?", (duration, track_id))

    # ---- analysis ----
    def save_analysis(self, key: str, track_id: int, path: str, data: dict) -> None:
        with self._write_lock:
            conn = self._conn_for_thread()
            with conn:
                conn.execute(
                    """INSERT INTO analysis (track_key,track_id,path,bpm,bpm_conf,key,key_conf,
                        energy,mood,intro_end,outro_start,drop_at,duration,beat_offset,updated)
                       VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(track_key) DO UPDATE SET
                        bpm=excluded.bpm,bpm_conf=excluded.bpm_conf,key=excluded.key,
                        key_conf=excluded.key_conf,energy=excluded.energy,mood=excluded.mood,
                        intro_end=excluded.intro_end,outro_start=excluded.outro_start,
                        drop_at=excluded.drop_at,duration=excluded.duration,beat_offset=excluded.beat_offset,
                        updated=excluded.updated""",
                    (key, track_id, path, data.get("bpm"), data.get("bpm_conf"), data.get("key"),
                     data.get("key_conf"), data.get("energy"), data.get("mood"),
                     data.get("intro_end"), data.get("outro_start"), data.get("drop_at"),
                     data.get("duration"), data.get("beat_offset", 0.0), time.time()),
                )

    def get_analysis(self, key: str) -> dict | None:
        conn = self._conn_for_thread()
        row = conn.execute("SELECT * FROM analysis WHERE track_key=?", (key,)).fetchone()
        return dict(row) if row else None

    def analysis_map(self) -> dict[str, dict]:
        conn = self._conn_for_thread()
        return {r["track_key"]: dict(r) for r in conn.execute("SELECT * FROM analysis")}

    def analysis_map_for(self, track_ids: Iterable[int]) -> dict[str, dict]:
        """Analysis rows only for the given track ids (keeps queue refresh light)."""
        ids = [int(i) for i in dict.fromkeys(track_ids)]
        if not ids:
            return {}
        conn = self._conn_for_thread()
        marks = ",".join("?" * len(ids))
        rows = conn.execute(f"SELECT * FROM analysis WHERE track_id IN ({marks})", ids).fetchall()
        return {r["track_key"]: dict(r) for r in rows}

    # ---- tags ----
    def save_tags(self, key: str, genre: str, mood: str, language: str) -> None:
        with self._write_lock:
            conn = self._conn_for_thread()
            with conn:
                conn.execute(
                    """INSERT INTO tags (track_key,genre,mood,language,updated) VALUES (?,?,?,?,?)
                       ON CONFLICT(track_key) DO UPDATE SET genre=excluded.genre,
                       mood=excluded.mood,language=excluded.language,updated=excluded.updated""",
                    (key, genre, mood, language, time.time()),
                )

    def tags_map(self) -> dict[str, dict]:
        conn = self._conn_for_thread()
        return {r["track_key"]: dict(r) for r in conn.execute("SELECT * FROM tags")}

    # ---- play log ----
    def log_play(self, track_id: int, artist: str, title: str = "") -> None:
        with self._write_lock:
            conn = self._conn_for_thread()
            with conn:
                conn.execute(
                    "INSERT INTO play_log (track_id,artist,title,played_at) VALUES (?,?,?,?)",
                    (track_id, artist, title, time.time()),
                )

    def recent_plays(self, limit: int = 500) -> list[dict]:
        conn = self._conn_for_thread()
        rows = conn.execute(
            """SELECT p.track_id, p.artist, p.played_at,
                      COALESCE(NULLIF(p.title, ''), t.title, '') AS title
               FROM play_log p LEFT JOIN tracks t ON t.id = p.track_id
               ORDER BY p.id DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        return [dict(r) for r in rows]

    # ---- simple key/value state ----
    def set_meta(self, key: str, value: str) -> None:
        with self._write_lock:
            conn = self._conn_for_thread()
            with conn:
                conn.execute(
                    "INSERT INTO meta (key,value) VALUES (?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value),
                )

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        conn = self._conn_for_thread()
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else default

    def close(self) -> None:
        with self._conns_lock:
            conns, self._conns = self._conns, []
        for _owner, conn in conns:
            try:
                conn.close()
            except Exception:
                pass
