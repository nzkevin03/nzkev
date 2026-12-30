# -*- coding: utf-8 -*-
"""
QuickFind - an Everything-style instant file search app for Windows (stdlib only)

Features
    1. Local index: scan drives/folders and store name / path / size / mtime / attributes in SQLite
    2. Instant search: the index lives in memory, results appear as you type (substring, wildcard, regex, whole word, case sensitive)
    3. Query syntax: space separated terms are ANDed; ext:pdf  size:>10mb  path:xxx  folder:  file:
    4. Result actions: double click to open, right click for containing folder / copy path / recycle bin / properties, export CSV
    5. Maintenance: F5 rebuilds the index, the snapshot is reused so later launches are instant
    6. Auto sync: every launch runs a short background pass that rescans only the folders whose
       mtime changed, so files created after the last build show up without pressing anything

Run:     python QuickFind.py
Self-test: python QuickFind.py --selftest
Headless: python QuickFind.py --sync   (incremental) / --build (full rebuild)
"""

import csv
import ctypes
import json
import os
import pickle
import re
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import gzip

APP_NAME = "QuickFind"
APP_TITLE = "QuickFind File Search"

APP_DIR = os.path.join(os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"), "QuickFind")
DB_PATH = os.path.join(APP_DIR, "index.db")
PKL_PATH = os.path.join(APP_DIR, "index.pkl.gz")
CFG_PATH = os.path.join(APP_DIR, "config.json")

SHOW_LIMIT = 5000          # max rows rendered in the table (keeps Treeview responsive)
MATCH_LIMIT = 120000       # max matches collected before sorting
SCAN_BATCH = 4000          # rows per database batch
SCHEMA_VERSION = "2"       # stored in meta; a mismatch forces a full rebuild
SYNC_MIN_SECONDS = 1800    # skip the launch sync when the index was refreshed more recently

FILE_ATTRIBUTE_HIDDEN = 0x2
FILE_ATTRIBUTE_SYSTEM = 0x4
FILE_ATTRIBUTE_REPARSE_POINT = 0x400


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def ensure_app_dir():
    try:
        os.makedirs(APP_DIR, exist_ok=True)
    except OSError:
        pass


def fmt_size(n):
    if n is None or n < 0:
        return ""
    if n < 1024:
        return "%d B" % n
    for unit in ("KB", "MB", "GB", "TB"):
        n = n / 1024.0
        if n < 1024 or unit == "TB":
            return ("%.0f %s" % (n, unit)) if n >= 100 else ("%.1f %s" % (n, unit))
    return ""


def parse_size(text):
    """Turn '10mb' / '>5k' / '100' into a byte count"""
    text = text.strip().lower().replace(" ", "")
    m = re.match(r"^([0-9.]+)\s*([kmgt]?)(i?b)?$", text)
    if not m:
        return None
    try:
        val = float(m.group(1))
    except ValueError:
        return None
    unit = m.group(2)
    mult = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}[unit]
    return int(val * mult)


def fmt_time(ts):
    if not ts:
        return ""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))
    except (OSError, ValueError):
        return ""


def open_path(path):
    try:
        os.startfile(path)  # noqa: Windows only
        return True
    except Exception:
        return False


def reveal_in_explorer(path):
    try:
        if os.path.isdir(path):
            subprocess.Popen(["explorer", os.path.normpath(path)])
        else:
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        return True
    except Exception:
        return False


def recycle(path):
    """Delete to the Recycle Bin instead of deleting permanently"""
    try:
        from ctypes import wintypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [
                ("hwnd", wintypes.HWND),
                ("wFunc", wintypes.UINT),
                ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR),
                ("fFlags", ctypes.c_uint16),
                ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p),
                ("lpszProgressTitle", wintypes.LPCWSTR),
            ]

        FO_DELETE = 3
        FOF_ALLOWUNDO = 0x0040
        FOF_NOCONFIRMATION = 0x0010
        FOF_SILENT = 0x0004
        op = SHFILEOPSTRUCTW()
        op.wFunc = FO_DELETE
        op.pFrom = os.path.abspath(path) + "\0\0"
        op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT
        ret = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        return ret == 0 and not op.fAnyOperationsAborted
    except Exception:
        return False


# --------------------------------------------------------------------------- #
# scanning helpers (shared by the full build and the incremental sync)
# --------------------------------------------------------------------------- #
def entry_row(entry, excludes_low):
    """Index row for one scandir entry, or None when the entry is skipped"""
    try:
        st = entry.stat(follow_symlinks=False)
    except OSError:
        return None
    attrs = getattr(st, "st_file_attributes", 0)
    if attrs & FILE_ATTRIBUTE_REPARSE_POINT:
        return None
    name = entry.name
    path = entry.path
    try:
        isdir = entry.is_dir(follow_symlinks=False)
    except OSError:
        isdir = False
    if isdir and excludes_low:
        low = path.lower()
        if any(x in low for x in excludes_low):
            return None
    ext = "" if isdir else os.path.splitext(name)[1].lower().lstrip(".")
    hidden = 1 if attrs & (FILE_ATTRIBUTE_HIDDEN | FILE_ATTRIBUTE_SYSTEM) else 0
    return (path, name, name.lower(), ext, int(st.st_size), int(st.st_mtime),
            1 if isdir else 0, hidden)


def scan_folder(folder, excludes_low):
    """Rows for the direct entries of one folder (no recursion)"""
    rows = []
    try:
        with os.scandir(folder) as it:
            for entry in it:
                row = entry_row(entry, excludes_low)
                if row is not None:
                    rows.append(row)
    except (PermissionError, FileNotFoundError, OSError):
        pass
    return rows


def root_mtime_map(roots):
    """mtime of each root folder, so a later sync can tell whether anything was added at the top"""
    out = {}
    for r in roots or []:
        if not r:
            continue
        try:
            out[os.path.normpath(r).lower()] = int(os.stat(r).st_mtime)
        except OSError:
            continue
    return out


# --------------------------------------------------------------------------- #
# index
# --------------------------------------------------------------------------- #
class FileIndex:
    """Build the on-disk file list into an in-memory table plus a SQLite cache"""

    def __init__(self, db_path=DB_PATH, pkl_path=PKL_PATH):
        self.db_path = db_path
        self.pkl_path = pkl_path
        self.paths = []
        self.names = []
        self.lnames = []
        self.exts = []
        self.sizes = []
        self.mtimes = []
        self.isdirs = []
        self.hiddens = []
        self.built_at = 0
        self.count = 0
        self.roots = []
        self.loaded = False

    # ---------------- build ----------------
    def build(self, roots, excludes=None, on_progress=None, cancel_event=None, on_batch=None):
        """Scan the given roots and build the index. Returns the row count."""
        ensure_app_dir()
        tmp_db = self.db_path + ".building"
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(tmp_db + suffix)
            except OSError:
                pass

        con = sqlite3.connect(tmp_db)
        con.execute("PRAGMA journal_mode=OFF")
        con.execute("PRAGMA synchronous=OFF")
        con.execute("PRAGMA temp_store=MEMORY")
        con.execute(
            "CREATE TABLE files(path TEXT, name TEXT, lname TEXT, ext TEXT,"
            " size INTEGER, mtime INTEGER, isdir INTEGER, hidden INTEGER)"
        )

        excludes_low = [e.lower().rstrip("\\/") for e in (excludes or []) if e.strip()]
        buf = []
        total = 0
        started = time.time()
        last_report = 0

        def flush():
            nonlocal buf
            if buf:
                con.executemany(
                    "INSERT INTO files VALUES (?,?,?,?,?,?,?,?)", buf
                )
                buf = []
                con.commit()

        stack = [r for r in roots if os.path.isdir(r)]
        while stack:
            if cancel_event is not None and cancel_event.is_set():
                break
            folder = stack.pop()
            for row in scan_folder(folder, excludes_low):
                buf.append(row)
                total += 1
                if row[6]:
                    stack.append(row[0])
                if len(buf) >= SCAN_BATCH:
                    flush()
                    if on_batch is not None:
                        on_batch(total)
            if on_progress is not None and total - last_report >= 4000:
                last_report = total
                on_progress(total, folder, total)

        flush()
        if cancel_event is not None and cancel_event.is_set():
            con.close()
            try:
                os.remove(tmp_db)
            except OSError:
                pass
            return 0

        con.execute("CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT)")
        meta = {
            "built_at": str(int(time.time())),
            "count": str(total),
            "roots": json.dumps(list(roots), ensure_ascii=False),
            "root_mtimes": json.dumps(root_mtime_map(roots)),
            "excludes": json.dumps(excludes_low),
            "schema": SCHEMA_VERSION,
            "scan_seconds": "%.1f" % (time.time() - started),
        }
        con.executemany("INSERT INTO meta VALUES (?,?)", list(meta.items()))
        con.commit()
        con.close()

        try:
            os.replace(tmp_db, self.db_path)
        except OSError:
            try:
                os.remove(self.db_path)
                os.replace(tmp_db, self.db_path)
            except OSError:
                pass
        # drop the stale in-memory snapshot
        try:
            os.remove(self.pkl_path)
        except OSError:
            pass
        return total

    # ---------------- incremental sync ----------------
    def sync(self, roots, excludes=None, on_progress=None, cancel_event=None):
        """Refresh an existing index in place, without rescanning everything.

        A folder's mtime changes only when an entry inside it is added, removed or
        renamed, so untouched folders can be copied straight out of the previous
        index. Only folders that changed get a fresh scandir, which turns a 100 s
        rebuild into a couple of seconds when little has happened.

        Trade-off: a file whose content changed inside an untouched folder keeps its
        indexed size/mtime until the next full rebuild (F5). Names are always right.

        Returns (total, added, removed, elapsed) or None when a full rebuild is needed.
        """
        ensure_app_dir()
        if not os.path.exists(self.db_path):
            return None
        roots = [r for r in (roots or []) if r]
        if not roots:
            return None
        started = time.time()
        excludes_low = sorted(e.lower().rstrip("\\/") for e in (excludes or []) if e.strip())

        # ---- is this index still comparable? ----
        try:
            con = sqlite3.connect(self.db_path)
            con.execute("PRAGMA query_only=ON")
            meta = dict(con.execute("SELECT k, v FROM meta").fetchall())
        except sqlite3.Error:
            return None
        try:
            old_roots = sorted(os.path.normpath(r).lower() for r in json.loads(meta.get("roots") or "[]"))
            new_roots = sorted(os.path.normpath(r).lower() for r in roots)
            old_excludes = sorted(json.loads(meta.get("excludes") or "[]"))
        except (ValueError, TypeError):
            con.close()
            return None
        old_count = int(meta.get("count") or 0)
        if meta.get("schema") != SCHEMA_VERSION or not old_count \
                or old_roots != new_roots or old_excludes != excludes_low:
            con.close()
            return None
        con.close()   # keep no handle open: the database file gets replaced later on

        # ---- probe: walk the known folder tree and compare mtimes ----
        # A folder's mtime changes when an entry inside it is added, removed or renamed,
        # so an unchanged tree of folder mtimes proves there is nothing to refresh.
        try:
            pcon = sqlite3.connect(self.db_path)
            pcon.execute("PRAGMA query_only=ON")
            dir_mtimes = {}
            child_dirs = {}
            for path, mtime in pcon.execute("SELECT path, mtime FROM files WHERE isdir=1"):
                low = path.lower()
                dir_mtimes[low] = mtime
                child_dirs.setdefault(low.rsplit("\\", 1)[0], []).append(path)
            pcon.close()
        except sqlite3.Error:
            return None

        try:
            root_mtimes = {k.lower(): v for k, v in json.loads(meta.get("root_mtimes") or "{}").items()}
        except (ValueError, TypeError, AttributeError):
            root_mtimes = {}
        roots_low = {os.path.normpath(r).lower() for r in roots}

        stack = [os.path.normpath(r) for r in roots if os.path.isdir(r)]
        dirty = False
        while stack and not dirty:
            if cancel_event is not None and cancel_event.is_set():
                return None
            folder = stack.pop()
            low = folder.lower()
            ref = root_mtimes.get(low) if low in roots_low else dir_mtimes.get(low)
            if ref is None:
                dirty = True
                break
            try:
                if int(os.stat(folder).st_mtime) != ref:
                    dirty = True
                    break
            except OSError:
                dirty = True
                break
            stack.extend(child_dirs.get(low, ()))
        child_dirs.clear()
        dir_mtimes.clear()

        if not dirty:
            # nothing changed since the last build: keep the index untouched
            return (old_count, 0, 0, time.time() - started)

        # ---- previous index, grouped by parent folder ----
        children = {}
        dir_mtimes = {}
        try:
            con = sqlite3.connect(self.db_path)
            con.execute("PRAGMA query_only=ON")
            cur = con.execute(
                "SELECT path, name, lname, ext, size, mtime, isdir, hidden FROM files")
            for path, name, lname, ext, size, mtime, isdir, hidden in cur:
                parent = path.rsplit("\\", 1)[0].lower()
                children.setdefault(parent, []).append(
                    (path, name, lname, ext, size, mtime, isdir, hidden))
                if isdir:
                    dir_mtimes[path.lower()] = mtime
        except sqlite3.Error:
            con.close()
            return None
        con.close()

        # ---- walk the tree, reusing rows under untouched folders ----
        tmp_db = self.db_path + ".syncing"
        for suffix in ("", "-wal", "-shm"):
            try:
                os.remove(tmp_db + suffix)
            except OSError:
                pass

        con = sqlite3.connect(tmp_db)
        con.execute("PRAGMA journal_mode=OFF")
        con.execute("PRAGMA synchronous=OFF")
        con.execute("PRAGMA temp_store=MEMORY")
        con.execute(
            "CREATE TABLE files(path TEXT, name TEXT, lname TEXT, ext TEXT,"
            " size INTEGER, mtime INTEGER, isdir INTEGER, hidden INTEGER)"
        )

        buf = []
        total = 0
        added = 0
        removed = 0
        last_report = 0

        def flush():
            nonlocal buf
            if buf:
                con.executemany("INSERT INTO files VALUES (?,?,?,?,?,?,?,?)", buf)
                buf = []
                con.commit()

        def abort():
            try:
                con.close()
            except sqlite3.Error:
                pass
            try:
                os.remove(tmp_db)
            except OSError:
                pass

        stack = [os.path.normpath(r) for r in roots if os.path.isdir(r)]
        try:
            while stack:
                if cancel_event is not None and cancel_event.is_set():
                    abort()
                    return None
                folder = stack.pop()
                low = folder.lower()
                try:
                    folder_mtime = int(os.stat(folder).st_mtime)
                except OSError:
                    continue
                kids = children.get(low)
                if kids is not None and dir_mtimes.get(low) == folder_mtime:
                    for row in kids:
                        buf.append(row)
                        total += 1
                        if row[6]:
                            stack.append(row[0])
                        if len(buf) >= SCAN_BATCH:
                            flush()
                else:
                    rows = scan_folder(folder, excludes_low)
                    old_n = len(kids) if kids is not None else 0
                    if len(rows) > old_n:
                        added += len(rows) - old_n
                    elif old_n > len(rows):
                        removed += old_n - len(rows)
                    for row in rows:
                        buf.append(row)
                        total += 1
                        if row[6]:
                            stack.append(row[0])
                        if len(buf) >= SCAN_BATCH:
                            flush()
                if on_progress is not None and total - last_report >= 4000:
                    last_report = total
                    on_progress(total, folder, total)
        except Exception:
            traceback.print_exc()
            abort()
            return None

        flush()
        children.clear()
        dir_mtimes.clear()

        # A sudden collapse of the row count means the scan went wrong (drive offline,
        # permission denied); rebuild from scratch instead of publishing a broken index.
        if total < old_count * 0.5:
            abort()
            return None

        meta_out = {
            "built_at": str(int(time.time())),
            "count": str(total),
            "roots": json.dumps(list(roots), ensure_ascii=False),
            "root_mtimes": json.dumps(root_mtime_map(roots)),
            "excludes": json.dumps(excludes_low),
            "schema": SCHEMA_VERSION,
            "scan_seconds": "%.1f" % (time.time() - started),
        }
        try:
            con.execute("CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT)")
            con.executemany("INSERT INTO meta VALUES (?,?)", list(meta_out.items()))
            con.commit()
            con.close()
        except sqlite3.Error:
            abort()
            return None

        try:
            os.replace(tmp_db, self.db_path)
        except OSError:
            abort()
            return None
        try:
            os.remove(self.pkl_path)
        except OSError:
            pass
        return (total, added, removed, time.time() - started)

    # ---------------- load ----------------
    def _read_meta(self, con):
        try:
            rows = dict(con.execute("SELECT k, v FROM meta").fetchall())
        except sqlite3.Error:
            rows = {}
        self.built_at = int(rows.get("built_at") or 0)
        try:
            self.roots = json.loads(rows.get("roots") or "[]")
        except ValueError:
            self.roots = []

    def load(self, use_cache=True, on_progress=None):
        """Load the index into memory and return the row count."""
        if not os.path.exists(self.db_path):
            self.loaded = True
            return 0

        if use_cache and os.path.exists(self.pkl_path):
            try:
                with gzip.open(self.pkl_path, "rb") as f:
                    data = pickle.load(f)
                (self.paths, self.names, self.lnames, self.exts,
                 self.sizes, self.mtimes, self.isdirs, self.hiddens,
                 self.built_at, self.roots) = data
                self.count = len(self.paths)
                self.loaded = True
                return self.count
            except Exception:
                pass

        con = sqlite3.connect(self.db_path)
        self._read_meta(con)
        cur = con.execute(
            "SELECT path, name, lname, ext, size, mtime, isdir, hidden FROM files"
        )
        paths, names, lnames, exts = [], [], [], []
        sizes, mtimes, isdirs, hiddens = [], [], [], []
        n = 0
        for path, name, lname, ext, size, mtime, isdir, hidden in cur:
            paths.append(path)
            names.append(name)
            lnames.append(lname)
            exts.append(ext)
            sizes.append(size)
            mtimes.append(mtime)
            isdirs.append(isdir)
            hiddens.append(hidden)
            n += 1
            if n % 50000 == 0 and on_progress is not None:
                on_progress(n)
        con.close()
        self.paths, self.names, self.lnames, self.exts = paths, names, lnames, exts
        self.sizes, self.mtimes, self.isdirs, self.hiddens = sizes, mtimes, isdirs, hiddens
        self.count = n
        self.loaded = True
        return n

    def save_cache(self):
        """Write the in-memory index to a gzip pickle so the next launch can skip SQLite (much faster)"""
        if not self.count:
            return
        try:
            tmp = self.pkl_path + ".tmp"
            with gzip.open(tmp, "wb", compresslevel=1) as f:
                pickle.dump(
                    (self.paths, self.names, self.lnames, self.exts,
                     self.sizes, self.mtimes, self.isdirs, self.hiddens,
                     self.built_at, self.roots),
                    f, protocol=pickle.HIGHEST_PROTOCOL,
                )
            os.replace(tmp, self.pkl_path)
        except Exception:
            pass

    # ---------------- search ----------------
    def search(self, query, match_case=False, whole_word=False, use_regex=False,
               match_path=False, type_filter="all", include_hidden=False,
               sort_key="name", sort_desc=False, limit=MATCH_LIMIT):
        """Returns (matched row ids, total matches, elapsed seconds, truncated flag)"""
        t0 = time.perf_counter()
        name_terms, path_terms, exts = [], [], []
        size_min = size_max = None
        type_need = None

        for raw in (query or "").split():
            low = raw.lower()
            if low.startswith(("ext:", "type:")):
                val = raw.split(":", 1)[1]
                exts.extend([v.strip().lstrip(".").lower() for v in val.split(";") if v.strip()])
            elif low.startswith("path:"):
                path_terms.append(raw.split(":", 1)[1])
            elif low.startswith("size:"):
                val = raw.split(":", 1)[1]
                if val.startswith(">="):
                    size_min = parse_size(val[2:])
                elif val.startswith(">"):
                    size_min = (parse_size(val[1:]) or 0) + 1
                elif val.startswith("<="):
                    size_max = parse_size(val[2:])
                elif val.startswith("<"):
                    size_max = max((parse_size(val[1:]) or 0) - 1, 0)
                elif ".." in val:
                    a, b = val.split("..", 1)
                    size_min, size_max = parse_size(a), parse_size(b)
                else:
                    size_min = parse_size(val)
            elif low in ("folder:", "dir:"):
                type_need = "folder"
            elif low == "file:":
                type_need = "file"
            else:
                name_terms.append(raw)

        if type_filter in ("file", "folder"):
            type_need = type_filter

        # compile the matchers
        use_wildcard = (not use_regex) and any("*" in t or "?" in t for t in name_terms + path_terms)
        flags = 0 if match_case else re.IGNORECASE

        def compile_term(term):
            if use_regex:
                return re.compile(term, flags)
            if use_wildcard and ("*" in term or "?" in term):
                import fnmatch
                return re.compile(fnmatch.translate(term), flags)
            if whole_word:
                return re.compile(r"(?<![0-9A-Za-z_])" + re.escape(term) + r"(?![0-9A-Za-z_])", flags)
            return None

        compiled = [compile_term(t) for t in name_terms]
        plain = [(t if match_case else t.lower()) for t, c in zip(name_terms, compiled) if c is None]
        path_compiled = [compile_term(t) for t in path_terms]
        path_plain = [(t if match_case else t.lower())
                      for t, c in zip(path_terms, path_compiled) if c is None]

        names = self.names if match_case else self.lnames
        paths = self.paths
        isdirs, hiddens, sizes = self.isdirs, self.hiddens, self.sizes
        exts_l, mtimes = self.exts, self.mtimes

        cands = range(self.count)

        # 1) name condition (narrow the candidate list with list comprehensions)
        low_paths = None
        if match_path:
            low_paths = paths if match_case else [p.lower() for p in paths]
        for term, rx in zip(name_terms, compiled):
            if rx is not None:
                if low_paths is not None:
                    cands = [i for i in cands if rx.search(names[i]) or rx.search(low_paths[i])]
                else:
                    cands = [i for i in cands if rx.search(names[i])]
            else:
                needle = term if match_case else term.lower()
                if low_paths is not None:
                    cands = [i for i in cands if needle in names[i] or needle in low_paths[i]]
                else:
                    cands = [i for i in cands if needle in names[i]]

        # 2) path condition
        for term, rx in zip(path_terms, path_compiled):
            if rx is not None:
                cands = [i for i in cands if rx.search(paths[i])]
            else:
                needle = term if match_case else term.lower()
                if match_case:
                    cands = [i for i in cands if needle in paths[i]]
                else:
                    cands = [i for i in cands if needle in paths[i].lower()]

        # 3) size / type / extension / hidden
        if size_min is not None:
            cands = [i for i in cands if sizes[i] >= size_min]
        if size_max is not None:
            cands = [i for i in cands if sizes[i] <= size_max]
        if type_need == "folder":
            cands = [i for i in cands if isdirs[i]]
        elif type_need == "file":
            cands = [i for i in cands if not isdirs[i]]
        if exts:
            extset = set(exts)
            cands = [i for i in cands if exts_l[i] in extset]
        if not include_hidden:
            cands = [i for i in cands if not hiddens[i]]

        total = len(cands)
        truncated = False
        if limit and total > limit:
            cands = cands[:limit]
            truncated = True

        # 4) sorting
        if sort_key == "name":
            cands.sort(key=lambda i: names[i] if match_case else names[i], reverse=sort_desc)
        elif sort_key == "path":
            cands.sort(key=lambda i: paths[i].lower(), reverse=sort_desc)
        elif sort_key == "size":
            cands.sort(key=lambda i: sizes[i], reverse=sort_desc)
        elif sort_key == "mtime":
            cands.sort(key=lambda i: mtimes[i], reverse=sort_desc)
        elif sort_key == "type":
            cands.sort(key=lambda i: (isdirs[i], exts_l[i], names[i]), reverse=sort_desc)

        elapsed = time.perf_counter() - t0
        return cands, total, elapsed, truncated


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #
DEFAULT_CONFIG = {
    "roots": [],
    "excludes": [os.path.join(os.environ.get("WINDIR", r"C:\Windows")),
                 "\\AppData\\Local\\Temp\\",
                 "\\$Recycle.Bin"],
    "include_hidden": False,
    "match_case": False,
    "whole_word": False,
    "regex": False,
    "match_path": False,
    "type_filter": "all",
    "window": "1180x720",
}


def default_roots():
    """Default scope on first run: the user's home folder (fast, covers most everyday searches)"""
    roots = []
    home = os.path.expanduser("~")
    if os.path.isdir(home):
        roots.append(home)
    return roots


class Config:
    def __init__(self, path=CFG_PATH):
        self.path = path
        self.data = dict(DEFAULT_CONFIG)
        self.load()

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                got = json.load(f)
            if isinstance(got, dict):
                self.data.update(got)
        except (OSError, ValueError):
            pass
        if not self.data.get("roots"):
            self.data["roots"] = default_roots()

    def save(self):
        ensure_app_dir()
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.data, f, ensure_ascii=False, indent=2)
        except OSError:
            pass

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value):
        self.data[key] = value


# --------------------------------------------------------------------------- #
# self-test (headless)
# --------------------------------------------------------------------------- #
def selftest():
    import tempfile

    ok = True

    def check(label, cond, extra=""):
        nonlocal ok
        print(("  PASS  " if cond else "  FAIL  ") + label + (("  -> " + str(extra)) if extra else ""))
        ok = ok and bool(cond)

    tmp = tempfile.mkdtemp(prefix="qf_test_")
    dbhome = tempfile.mkdtemp(prefix="qf_db_")
    os.makedirs(os.path.join(tmp, "docs", "deep"), exist_ok=True)
    os.makedirs(os.path.join(tmp, "pics"), exist_ok=True)
    files = [
        os.path.join(tmp, "readme.txt"),
        os.path.join(tmp, "docs", "annual report 2026.pdf"),
        os.path.join(tmp, "docs", "deep", "notes.md"),
        os.path.join(tmp, "pics", "cat.jpg"),
        os.path.join(tmp, "pics", "dog.JPG"),
        os.path.join(tmp, "Big Data dataset.csv"),
    ]
    for i, p in enumerate(files):
        with open(p, "wb") as f:
            f.write(b"x" * (10 * (i + 1) * 1024))

    idx = FileIndex(db_path=os.path.join(dbhome, "t.db"), pkl_path=os.path.join(dbhome, "t.pkl.gz"))
    n = idx.build([tmp], excludes=[], on_progress=None)
    check("indexed 6 files + 3 folders", n == 9, n)

    m = idx.load(use_cache=False)
    check("load into memory", m == 9, m)
    idx.save_cache()

    idx2 = FileIndex(db_path=os.path.join(dbhome, "t.db"), pkl_path=os.path.join(dbhome, "t.pkl.gz"))
    check("load from pickle cache", idx2.load(use_cache=True) == 9)

    def q(query, **kw):
        res, total, el, _ = idx.search(query, **kw)
        return [idx.names[i] for i in res], total

    r, t = q("")
    check("empty query returns everything", t == 9, t)

    r, t = q("report")
    check("substring: report", r == ["annual report 2026.pdf"], r)

    r, t = q("REPORT")
    check("case-insensitive by default", t == 1, r)

    r, t = q("REPORT", match_case=True)
    check("match case: no hit", t == 0, r)

    r, t = q("cat dog")
    check("space separated terms are ANDed", t == 0, r)

    r, t = q("pics jpg", match_path=True)
    check("multi word + search path mode", sorted(r) == ["cat.jpg", "dog.JPG"], r)

    r, t = q("dog jpg")
    check("multi word AND hits one file", r == ["dog.JPG"], r)

    r, t = q("ext:pdf")
    check("ext:pdf", r == ["annual report 2026.pdf"], r)

    r, t = q("ext:jpg")
    check("ext filter is case-insensitive", sorted(r) == ["cat.jpg", "dog.JPG"], r)

    r, t = q("size:>20kb")
    check("size:>20kb", sorted(r) == ["Big Data dataset.csv", "cat.jpg", "dog.JPG", "notes.md"], r)

    r, t = q("folder:")
    check("folder: returns folders only", t == 3, t)

    r, t = q("file:")
    check("file: returns files only", t == 6, t)

    r, t = q("path:docs")
    check("path: filters by folder", sorted(r) == ["annual report 2026.pdf", "deep", "docs", "notes.md"], r)

    r, t = q("*.jp?")
    check("wildcard *.jp?", sorted(r) == ["cat.jpg", "dog.JPG"], r)

    r, t = q(r"^dog\.jpg$", use_regex=True)
    check("regex match", r == ["dog.JPG"], r)

    r, t = q("cat", whole_word=True)
    check("whole word: cat", r == ["cat.jpg"], r)

    res, total, el, _ = idx.search("", sort_key="size", sort_desc=True)
    check("sort by size, descending", idx.names[res[0]] == "Big Data dataset.csv", idx.names[res[0]])

    res, total, el, _ = idx.search("a", limit=2)
    check("result truncation flag", total >= 2 and len(res) == 2)

    check("finishes within 1 second", el < 1.0, "%.4fs" % el)

    # ---- incremental sync ----
    sync_root = tempfile.mkdtemp(prefix="qf_sync_")
    os.makedirs(os.path.join(sync_root, "old", "deep"), exist_ok=True)
    with open(os.path.join(sync_root, "old", "deep", "a.txt"), "wb") as f:
        f.write(b"a")
    with open(os.path.join(sync_root, "keep.txt"), "wb") as f:
        f.write(b"k")

    sidx = FileIndex(db_path=os.path.join(dbhome, "s.db"), pkl_path=os.path.join(dbhome, "s.pkl.gz"))
    check("sync: baseline built", sidx.build([sync_root], excludes=[]) == 4)

    time.sleep(1.2)  # folder mtime is stored at second resolution
    os.makedirs(os.path.join(sync_root, "brand new"), exist_ok=True)
    with open(os.path.join(sync_root, "brand new", "fresh.pdf"), "wb") as f:
        f.write(b"p")
    res = sidx.sync([sync_root], excludes=[])
    check("sync: returns stats", res is not None and res[0] == 6, res)
    if res is not None:
        check("sync: additions reported", res[1] >= 2, res[1])
        check("sync: nothing reported removed", res[2] == 0, res[2])
    sidx.load(use_cache=False)
    check("sync: new folder searchable", "brand new" in sidx.names)
    check("sync: new file searchable", "fresh.pdf" in sidx.names)
    check("sync: untouched rows kept", sidx.count == 6, sidx.count)

    res = sidx.sync([sync_root], excludes=[])
    check("sync: quiet tree reports no change", res is not None and res[1] == 0 and res[2] == 0, res)

    time.sleep(1.2)
    os.remove(os.path.join(sync_root, "keep.txt"))
    res = sidx.sync([sync_root], excludes=[])
    check("sync: deletion detected", res is not None and res[0] == 5, res)

    check("sync: refuses a different scope", sidx.sync([tmp], excludes=[]) is None)
    check("sync: no index means full rebuild",
          FileIndex(db_path=os.path.join(dbhome, "none.db"),
                    pkl_path=os.path.join(dbhome, "none.pkl.gz")).sync([sync_root], excludes=[]) is None)

    print("\nResult: %s" % ("all checks passed" if ok else "some checks failed"))
    return 0 if ok else 1


# --------------------------------------------------------------------------- #
# GUI
# --------------------------------------------------------------------------- #
class QuickFindApp:
    def __init__(self, root, initial_query=""):
        import tkinter as tk
        from tkinter import ttk, messagebox, filedialog

        self.tk = tk
        self.ttk = ttk
        self.messagebox = messagebox
        self.filedialog = filedialog

        self.cfg = Config()
        self.index = FileIndex()
        self.scan_thread = None
        self.scan_cancel = threading.Event()
        self.scanning = False
        self.sync_thread = None
        self.syncing = False
        self.results = []
        self.sort_key = "name"
        self.sort_desc = False
        self._search_after_id = None
        self._search_token = 0
        self._search_req = None
        self._search_out = None
        self._last_query = None

        self.root = root
        root.title(APP_TITLE)
        root.geometry(self._fit_geometry(self.cfg.get("window") or "1180x720"))
        root.minsize(900, 520)
        root.configure(bg="#ffffff")

        self._init_style()
        self._build_ui()
        self._bind_keys()
        root.protocol("WM_DELETE_WINDOW", self.on_close)

        self._start_search_worker()
        self._load_index_async()

        if initial_query:
            self.search_var.set(initial_query)
            self._sync_placeholder()
        self.entry.focus_set()

    # ---------------- styling ----------------
    def _fit_geometry(self, spec):
        """Clamp the saved window size to the usable screen and center it"""
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        m = re.match(r"^(\d+)x(\d+)", str(spec))
        w, h = (int(m.group(1)), int(m.group(2))) if m else (1180, 720)
        w = max(900, min(w, int(sw * 0.94)))
        h = max(520, min(h, int(sh * 0.88)))
        x = max((sw - w) // 2, 0)
        y = max((sh - h) // 2 - 24, 0)
        return "%dx%d+%d+%d" % (w, h, x, y)

    def _init_style(self):
        tk, ttk = self.tk, self.ttk
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        self.ui_font = ("Segoe UI", 10)
        self.small_font = ("Segoe UI", 9)
        self.mono_font = ("Consolas", 9)

        style.configure("TFrame", background="#ffffff")
        style.configure("Header.TFrame", background="#f7f8fa")
        style.configure("TLabel", background="#ffffff", foreground="#111827", font=self.ui_font)
        style.configure("Header.TLabel", background="#f7f8fa", foreground="#111827", font=self.ui_font)
        style.configure("Title.TLabel", background="#f7f8fa", foreground="#111827",
                        font=("Segoe UI", 13, "bold"))
        style.configure("Muted.TLabel", background="#ffffff", foreground="#6b7280", font=self.small_font)
        style.configure("HeaderMuted.TLabel", background="#f7f8fa", foreground="#6b7280", font=self.small_font)

        style.configure("Treeview", background="#ffffff", fieldbackground="#ffffff",
                        foreground="#111827", rowheight=28, borderwidth=0, font=self.ui_font)
        style.configure("Treeview.Heading", background="#eef1f5", foreground="#374151",
                        font=("Segoe UI", 9, "bold"), relief="flat", padding=(6, 5))
        style.map("Treeview.Heading", background=[("active", "#e2e7ee")])
        style.map("Treeview", background=[("selected", "#dbeafe")],
                  foreground=[("selected", "#111827")])

        style.configure("Accent.TButton", background="#2563eb", foreground="#ffffff",
                        borderwidth=0, focuscolor="#2563eb", font=self.ui_font, padding=(12, 5))
        style.map("Accent.TButton", background=[("active", "#1d4ed8"), ("disabled", "#93b4f5")])

        style.configure("Flat.TButton", background="#ffffff", foreground="#374151",
                        borderwidth=0, font=self.ui_font, padding=(8, 4))
        style.map("Flat.TButton", background=[("active", "#eef2f7")])

        style.configure("TProgressbar", background="#2563eb", troughcolor="#e5e7eb",
                        borderwidth=0, thickness=3)

    def _make_toggle(self, parent, text, var, command=None):
        """Flat pill toggle (instead of a classic checkbox, closer to a modern search bar)"""
        btn = self.tk.Checkbutton(
            parent, text=text, variable=var, command=command,
            indicatoron=False, relief="flat", bd=0,
            font=self.small_font, padx=9, pady=3, cursor="hand2",
            selectcolor="#2563eb", bg="#eef1f5", fg="#374151",
            activebackground="#e2e7ee", activeforeground="#111827",
            offrelief="flat", highlightthickness=0,
        )

        def refresh(*_):
            on = bool(var.get())
            btn.configure(bg="#2563eb" if on else "#eef1f5",
                          fg="#ffffff" if on else "#374151",
                          activebackground="#1d4ed8" if on else "#e2e7ee",
                          activeforeground="#ffffff" if on else "#111827")

        var.trace_add("write", refresh)
        refresh()
        return btn

    # ---------------- layout ----------------
    def _build_ui(self):
        tk, ttk = self.tk, self.ttk

        header = ttk.Frame(self.root, style="Header.TFrame")
        header.pack(side="top", fill="x")
        inner = ttk.Frame(header, style="Header.TFrame")
        inner.pack(fill="x", padx=16, pady=(12, 10))

        left = ttk.Frame(inner, style="Header.TFrame")
        left.pack(side="left", fill="x", expand=True)
        ttk.Label(left, text="QuickFind", style="Title.TLabel").pack(side="left")
        ttk.Label(left, text="  instant file search · Everything-style", style="HeaderMuted.TLabel").pack(side="left", pady=(4, 0))

        # search box container (border turns blue on focus)
        box = tk.Frame(inner, bg="#e5e7eb", bd=0)
        box.pack(side="left", fill="x", expand=True, padx=(18, 12))
        self.search_border = tk.Frame(box, bg="#ffffff", bd=0)
        self.search_border.pack(fill="both", expand=True, padx=1, pady=1)
        self.search_var = tk.StringVar()
        self.entry = tk.Entry(
            self.search_border, textvariable=self.search_var, relief="flat", bd=0,
            font=("Segoe UI", 12), bg="#ffffff", fg="#111827",
            insertbackground="#2563eb", highlightthickness=0,
        )
        self.entry.pack(fill="x", padx=10, pady=7)
        self.entry.bind("<FocusIn>", lambda e: box.configure(bg="#2563eb"))
        self.entry.bind("<FocusOut>", lambda e: box.configure(bg="#e5e7eb"))
        self.entry.bind("<KeyRelease>", self._on_search_key)
        self.entry.bind("<Return>", lambda e: self.open_selected())
        self.entry.bind("<Down>", lambda e: self._focus_results())

        self.placeholder = tk.Label(
            self.search_border, text="Search file names, or try  ext:pdf   size:>10mb",
            bg="#ffffff", fg="#9ca3af", font=("Segoe UI", 11), anchor="w",
        )
        self.placeholder.place(x=11, rely=0.5, anchor="w")
        self.placeholder.bind("<Button-1>", lambda e: self.entry.focus_set())

        btn_reindex = ttk.Button(inner, text="Rebuild index", style="Accent.TButton",
                                 command=self.on_reindex_click)
        btn_reindex.pack(side="right")

        # toolbar
        toolbar = tk.Frame(self.root, bg="#ffffff", bd=0)
        toolbar.pack(fill="x", padx=14, pady=(0, 6))

        self.var_case = tk.BooleanVar(value=bool(self.cfg.get("match_case")))
        self.var_word = tk.BooleanVar(value=bool(self.cfg.get("whole_word")))
        self.var_regex = tk.BooleanVar(value=bool(self.cfg.get("regex")))
        self.var_path = tk.BooleanVar(value=bool(self.cfg.get("match_path")))
        self.var_hidden = tk.BooleanVar(value=bool(self.cfg.get("include_hidden")))

        for text, var in (("Match case", self.var_case), ("Whole word", self.var_word),
                          ("Regex", self.var_regex), ("Search path", self.var_path),
                          ("Hidden files", self.var_hidden)):
            self._make_toggle(toolbar, text, var, self._on_option_change).pack(side="left", padx=(0, 6))

        tk.Frame(toolbar, bg="#e5e7eb", width=1, height=20).pack(side="left", padx=8)

        ttk.Label(toolbar, text="Type", style="TLabel").pack(side="left", padx=(2, 4))
        self.type_var = tk.StringVar(value={"all": "All", "file": "Files only", "folder": "Folders only"}
                                    .get(self.cfg.get("type_filter"), "All"))
        type_box = ttk.Combobox(toolbar, textvariable=self.type_var, width=12, state="readonly",
                                values=["All", "Files only", "Folders only"], font=self.small_font)
        type_box.pack(side="left")
        type_box.bind("<<ComboboxSelected>>", lambda e: self._on_option_change())

        self.toolbar_right = tk.Frame(toolbar, bg="#ffffff")
        self.toolbar_right.pack(side="right")
        ttk.Button(self.toolbar_right, text="Index scope", style="Flat.TButton",
                   command=self.open_settings).pack(side="right")
        ttk.Button(self.toolbar_right, text="Export results", style="Flat.TButton",
                   command=self.export_csv).pack(side="right")

        # results table
        table_wrap = tk.Frame(self.root, bg="#ffffff")
        table_wrap.pack(fill="both", expand=True, padx=14, pady=(0, 0))

        columns = ("name", "path", "size", "mtime", "type")
        self.tree = ttk.Treeview(table_wrap, columns=columns, show="headings",
                                 selectmode="extended")
        headings = {"name": "Name ▲", "path": "Path", "size": "Size", "mtime": "Modified", "type": "Type"}
        widths = {"name": 340, "path": 460, "size": 92, "mtime": 152, "type": 96}
        anchor = {"name": "w", "path": "w", "size": "e", "mtime": "w", "type": "w"}
        for c in columns:
            self.tree.heading(c, text=headings[c],
                              command=lambda col=c: self.on_heading_click(col))
            self.tree.column(c, width=widths[c], anchor=anchor[c],
                             stretch=(c in ("name", "path")))
        self.tree.tag_configure("odd", background="#fafbfc")
        self.tree.tag_configure("dir", foreground="#1f2937")
        self.tree.tag_configure("empty", foreground="#9ca3af")

        vsb = ttk.Scrollbar(table_wrap, orient="vertical", command=self.tree.yview)
        hsb = ttk.Scrollbar(table_wrap, orient="horizontal", command=self.tree.xview)
        self.tree.configure(yscrollcommand=vsb.set, xscrollcommand=hsb.set)
        self.tree.grid(row=0, column=0, sticky="nsew")
        vsb.grid(row=0, column=1, sticky="ns")
        hsb.grid(row=1, column=0, sticky="ew")
        table_wrap.rowconfigure(0, weight=1)
        table_wrap.columnconfigure(0, weight=1)

        self.tree.bind("<Double-1>", self._on_double_click)
        self.tree.bind("<Return>", lambda e: self.open_selected())
        self.tree.bind("<Button-3>", self._on_right_click)

        # status bar
        status = tk.Frame(self.root, bg="#f7f8fa", height=28)
        status.pack(fill="x", side="bottom")
        self.lbl_index = tk.Label(status, text="Index: not built", bg="#f7f8fa", fg="#6b7280",
                                  font=self.small_font, anchor="w")
        self.lbl_index.pack(side="left", padx=12)
        self.lbl_result = tk.Label(status, text="", bg="#f7f8fa", fg="#374151",
                                   font=self.small_font, anchor="e")
        self.lbl_result.pack(side="right", padx=12)
        self.progress = ttk.Progressbar(status, mode="determinate", length=180)

        self._build_context_menu()

    def _build_context_menu(self):
        tk = self.tk
        self.menu = tk.Menu(self.root, tearoff=0, font=self.ui_font, bd=0,
                            activebackground="#eef2f7", activeforeground="#111827")
        self.menu.add_command(label="Open", command=self.open_selected)
        self.menu.add_command(label="Open containing folder", command=self.reveal_selected)
        self.menu.add_separator()
        self.menu.add_command(label="Copy full path", command=lambda: self.copy_path(False))
        self.menu.add_command(label="Copy file name", command=lambda: self.copy_path(True))
        self.menu.add_separator()
        self.menu.add_command(label="Delete to Recycle Bin", command=self.delete_selected)
        self.menu.add_command(label="Properties", command=self.show_properties)
        self.menu.add_separator()
        self.menu.add_command(label="Export current results…", command=self.export_csv)

    def _bind_keys(self):
        r = self.root
        r.bind("<Control-f>", lambda e: self.entry.focus_set())
        r.bind("<Control-F>", lambda e: self.entry.focus_set())
        r.bind("<F5>", lambda e: self.on_reindex_click())
        r.bind("<Escape>", lambda e: self.clear_search())
        r.bind("<Control-c>", lambda e: self.copy_path(False))
        r.bind("<Control-a>", self._select_all)
        self.tree.bind("<Control-a>", self._select_all)

    def _select_all(self, event=None):
        self.tree.selection_set(self.tree.get_children())
        return "break"

    def _focus_results(self, event=None):
        kids = self.tree.get_children()
        if kids:
            self.tree.focus_set()
            self.tree.selection_set(kids[0])
            self.tree.focus(kids[0])
        return "break"

    # ---------------- index loading and building ----------------
    def _load_index_async(self):
        def work():
            n = self.index.load(use_cache=True)
            self.root.after(0, lambda: self._after_load(n))

        threading.Thread(target=work, daemon=True).start()

    def _after_load(self, n):
        if n:
            self._update_index_label()
            self._run_search_now()
            self.root.after(80, self._auto_sync)
        else:
            self.lbl_index.configure(text="Index: not built")
            self._show_empty_hint("No index yet. Click Rebuild index at the top right, or set the index scope first.")
            self.root.after(400, self.open_settings)

    # ---------------- background sync ----------------
    def _auto_sync(self):
        """Refresh the index quietly: only folders whose mtime changed are rescanned"""
        if self.scanning or self.syncing or not self.index.count:
            return
        if not self.cfg.get("auto_sync", True):
            return
        built_at = self.index.built_at or 0
        if built_at and (time.time() - built_at) < SYNC_MIN_SECONDS:
            return
        roots = self.cfg.get("roots") or self.index.roots
        if not roots:
            return
        excludes = self.cfg.get("excludes") or []
        self.syncing = True
        self.lbl_index.configure(text="Index: checking for new files…")

        def work():
            try:
                res = self.index.sync(roots, excludes)
            except Exception:
                traceback.print_exc()
                res = None
            if res is None:
                self.root.after(0, self._after_sync_skip)
                return
            total, added, removed, elapsed = res
            if added or removed:
                try:
                    self.index.load(use_cache=False)
                    self.index.save_cache()
                except Exception:
                    traceback.print_exc()
            self.root.after(0, lambda: self._after_sync(total, added, removed, elapsed))

        self.sync_thread = threading.Thread(target=work, daemon=True)
        self.sync_thread.start()

    def _after_sync_skip(self):
        self.syncing = False
        self._update_index_label()

    def _after_sync(self, total, added, removed, elapsed):
        self.syncing = False
        if self.scanning:
            return
        self._update_index_label()
        if added or removed:
            self.lbl_index.configure(
                text="Index: %s items · synced +%s / -%s in %.1fs" % (
                    "{:,}".format(total), "{:,}".format(added), "{:,}".format(removed), elapsed))
            self.root.after(9000, self._update_index_label)
            self._run_search_now()

    def _show_empty_hint(self, text):
        self.tree.delete(*self.tree.get_children())
        self.tree.insert("", "end", values=(text, "", "", "", ""), tags=("empty",))
        self.tree.tag_configure("empty", foreground="#9ca3af")

    def _update_index_label(self):
        built = fmt_time(self.index.built_at)
        self.lbl_index.configure(
            text="Index: %s items · updated %s · scope %s" % (
                "{:,}".format(self.index.count), built or "-",
                ", ".join(os.path.basename(r.rstrip("\\/")) or r for r in self.index.roots[:3]) or "-")
        )

    def on_reindex_click(self):
        if self.scanning:
            self.scan_cancel.set()
            return
        if not self.index.roots and not self.cfg.get("roots"):
            self.open_settings()
            return
        roots = self.cfg.get("roots") or self.index.roots
        self.start_scan(roots, self.cfg.get("excludes") or [])

    def start_scan(self, roots, excludes):
        if self.scanning:
            return
        roots = [r for r in roots if r and os.path.isdir(r)]
        if not roots:
            self.messagebox.showwarning(APP_NAME, "The index scope is empty. Pick at least one drive or folder first.")
            return
        self.scanning = True
        self.scan_cancel.clear()
        self.lbl_index.configure(text="Scanning: 0 items…")
        self.progress.configure(value=0)
        self.progress.pack(side="right", padx=(0, 10))
        self.tree.delete(*self.tree.get_children())
        self.lbl_result.configure(text="Building the index, you can keep working")

        def on_progress(total, folder, scanned):
            self.root.after(0, lambda: self.lbl_index.configure(
                text="Scanning: %s items · %s" % ("{:,}".format(total), self._short(folder))))

        def on_batch(total):
            self.root.after(0, lambda: self.lbl_index.configure(
                text="Scanning: %s items…" % "{:,}".format(total)))

        def work():
            try:
                n = self.index.build(roots, excludes, on_progress, self.scan_cancel, on_batch)
            except Exception:
                n = -1
                traceback.print_exc()
            self.root.after(0, lambda: self._after_scan(n))

        self.scan_thread = threading.Thread(target=work, daemon=True)
        self.scan_thread.start()

    @staticmethod
    def _short(path, limit=58):
        if len(path) <= limit:
            return path
        return "…" + path[-(limit - 1):]

    def _after_scan(self, n):
        self.scanning = False
        self.progress.pack_forget()
        if n < 0:
            self.lbl_index.configure(text="Index: failed")
            self.messagebox.showerror(APP_NAME, "Indexing failed. Check folder permissions.")
            return
        if n == 0:
            self.lbl_index.configure(text="Index: cancelled / nothing to index")
            return
        self.lbl_index.configure(text="Index built, loading into memory… (%s items)" % "{:,}".format(n))

        def work():
            try:
                self.index.load(use_cache=False)
                self.index.save_cache()
            except Exception:
                traceback.print_exc()
            self.root.after(0, self._after_reload)

        threading.Thread(target=work, daemon=True).start()

    def _after_reload(self):
        self._update_index_label()
        self._run_search_now()
        self.lbl_result.configure(
            text="Index built · %s items · %s" % (
                "{:,}".format(self.index.count), fmt_time(self.index.built_at)[-5:]))

    # ---------------- search ----------------
    def _start_search_worker(self):
        import queue
        self._req_q = queue.Queue()
        self._res_q = queue.Queue()

        def work():
            while True:
                job = self._req_q.get()
                if job is None:
                    break
                token, args = job
                try:
                    res = self.index.search(**args)
                except re.error as e:
                    res = ("regex-error", str(e))
                except Exception:
                    traceback.print_exc()
                    continue
                self._res_q.put((token, res))

        threading.Thread(target=work, daemon=True).start()
        self.root.after(30, self._poll_results)

    def _poll_results(self):
        import queue
        try:
            while True:
                token, res = self._res_q.get_nowait()
                if token != self._search_token:
                    continue
                if isinstance(res, tuple) and res and res[0] == "regex-error":
                    self.lbl_result.configure(text="Regex error: %s" % res[1])
                    continue
                self._render(res)
        except queue.Empty:
            pass
        self.root.after(30, self._poll_results)

    def _current_options(self):
        return {
            "match_case": self.var_case.get(),
            "whole_word": self.var_word.get(),
            "use_regex": self.var_regex.get(),
            "match_path": self.var_path.get(),
            "type_filter": {"All": "all", "Files only": "file", "Folders only": "folder"}.get(
                self.type_var.get(), "all"),
            "include_hidden": self.var_hidden.get(),
            "sort_key": self.sort_key,
            "sort_desc": self.sort_desc,
        }

    def _on_search_key(self, event=None):
        self._sync_placeholder()
        if event is not None and event.keysym in ("Up", "Down", "Return", "Escape"):
            return
        if self._search_after_id:
            self.root.after_cancel(self._search_after_id)
        self._search_after_id = self.root.after(110, self._run_search_now)
        return None

    def _sync_placeholder(self):
        if self.search_var.get():
            self.placeholder.place_forget()
        else:
            self.placeholder.place(x=11, rely=0.5, anchor="w")

    def _on_option_change(self):
        self.cfg.set("match_case", self.var_case.get())
        self.cfg.set("whole_word", self.var_word.get())
        self.cfg.set("regex", self.var_regex.get())
        self.cfg.set("match_path", self.var_path.get())
        self.cfg.set("include_hidden", self.var_hidden.get())
        self.cfg.set("type_filter", self._current_options()["type_filter"])
        self.cfg.save()
        self._run_search_now()

    def _run_search_now(self):
        self._search_after_id = None
        if not self.index.loaded:
            return
        query = self.search_var.get()
        self._last_query = query
        self._search_token += 1
        opts = self._current_options()
        opts["query"] = query
        opts["limit"] = MATCH_LIMIT
        self._req_q.put((self._search_token, opts))

    def _render(self, res):
        cands, total, elapsed, truncated = res
        self.results = cands
        tree = self.tree
        tree.delete(*tree.get_children())
        idx = self.index
        if not cands:
            tree.insert("", "end", values=("No matching files", "Try another keyword, or check the Match case / Regex toggles", "", "", ""),
                        tags=("empty",))
            self.lbl_result.configure(text="Found 0 items · %.0f ms" % (elapsed * 1000.0))
            return
        show = cands[:SHOW_LIMIT]
        for n, i in enumerate(show):
            name = idx.names[i]
            tags = ["dir"] if idx.isdirs[i] else (["odd"] if n % 2 else [])
            tree.insert("", "end", iid=str(i), values=(
                name,
                idx.paths[i],
                "" if idx.isdirs[i] else fmt_size(idx.sizes[i]),
                fmt_time(idx.mtimes[i]),
                "Folder" if idx.isdirs[i] else (idx.exts[i].upper() or "File"),
            ), tags=tuple(tags))
        ms = elapsed * 1000.0
        extra = ""
        if total > len(show):
            extra = " · showing first %s rows, add another filter" % "{:,}".format(len(show))
        self.lbl_result.configure(
            text="Found %s items · %.0f ms%s" % ("{:,}".format(total), ms, extra))

    def clear_search(self):
        self.search_var.set("")
        self._sync_placeholder()
        self.entry.focus_set()
        self._run_search_now()

    # ---------------- result actions ----------------
    def _selected_paths(self):
        paths = []
        for iid in self.tree.selection():
            try:
                paths.append(self.index.paths[int(iid)])
            except (ValueError, IndexError):
                pass
        return paths

    def _on_double_click(self, event):
        if self.tree.identify_region(event.x, event.y) != "cell":
            return
        self.open_selected()

    def _on_right_click(self, event):
        row = self.tree.identify_row(event.y)
        if row and row not in self.tree.selection():
            self.tree.selection_set(row)
        if self.tree.selection():
            try:
                self.menu.tk_popup(event.x_root, event.y_root)
            finally:
                self.menu.grab_release()

    def open_selected(self):
        paths = self._selected_paths()
        for p in paths[:8]:
            if not os.path.exists(p):
                self.messagebox.showwarning(APP_NAME, "This path no longer exists:\n%s" % p)
                continue
            if not open_path(p):
                self.messagebox.showerror(APP_NAME, "Cannot open:\n%s" % p)
        return "break"

    def reveal_selected(self):
        for p in self._selected_paths()[:5]:
            reveal_in_explorer(p)

    def copy_path(self, name_only):
        paths = self._selected_paths()
        if not paths:
            return "break"
        text = "\n".join(os.path.basename(p) if name_only else p for p in paths)
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.lbl_result.configure(text="Copied %d item(s)" % len(paths))
        return "break"

    def delete_selected(self):
        paths = self._selected_paths()
        if not paths:
            return "break"
        ask = "Move these %d item(s) to the Recycle Bin?\n\n%s" % (
            len(paths), "\n".join(os.path.basename(p) for p in paths[:8]))
        if not self.messagebox.askyesno(APP_NAME, ask):
            return "break"
        okay = sum(1 for p in paths if os.path.exists(p) and recycle(p))
        self.lbl_result.configure(text="Moved %d item(s) to the Recycle Bin. Press F5 to rebuild the index." % okay)

    def show_properties(self):
        paths = self._selected_paths()
        if not paths:
            return
        p = paths[0]
        if not os.path.exists(p):
            self.messagebox.showwarning(APP_NAME, "Path does not exist")
            return
        try:
            st = os.stat(p)
            info_txt = (
                "Name: %s\n\nPath: %s\n\nSize: %s\nModified: %s\nCreated: %s"
                % (os.path.basename(p), p, fmt_size(st.st_size),
                   fmt_time(st.st_mtime), fmt_time(st.st_ctime))
            )
        except OSError:
            info_txt = p
        self.messagebox.showinfo("Properties", info_txt)

    def export_csv(self):
        if not self.results:
            self.messagebox.showinfo(APP_NAME, "There are no results to export.")
            return
        path = self.filedialog.asksaveasfilename(
            title="Export search results", defaultextension=".csv",
            initialfile="QuickFind results.csv",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")])
        if not path:
            return
        idx = self.index
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f)
                w.writerow(["Name", "Path", "Size (bytes)", "Modified", "Type"])
                for i in self.results:
                    w.writerow([idx.names[i], idx.paths[i], idx.sizes[i],
                                fmt_time(idx.mtimes[i]),
                                "Folder" if idx.isdirs[i] else idx.exts[i]])
            self.lbl_result.configure(text="Exported %d rows to %s" % (len(self.results), os.path.basename(path)))
        except OSError as e:
            self.messagebox.showerror(APP_NAME, "Export failed: %s" % e)

    # ---------------- sorting ----------------
    def on_heading_click(self, col):
        if self.sort_key == col:
            self.sort_desc = not self.sort_desc
        else:
            self.sort_key = col
            self.sort_desc = False
        for c, label in (("name", "Name"), ("path", "Path"), ("size", "Size"),
                         ("mtime", "Modified"), ("type", "Type")):
            mark = ""
            if c == self.sort_key:
                mark = " ▼" if self.sort_desc else " ▲"
            self.tree.heading(c, text=label + mark)
        self._run_search_now()

    # ---------------- settings window ----------------
    def open_settings(self):
        tk, ttk = self.tk, self.ttk
        win = tk.Toplevel(self.root)
        win.title("Index scope")
        win.configure(bg="#ffffff")
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w = min(720, int(sw * 0.44))
        h = min(700, int(sh * 0.72))
        x = self.root.winfo_rootx() + (self.root.winfo_width() - w) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - h) // 3
        win.geometry("%dx%d+%d+%d" % (w, h, max(x, 20), max(y, 20)))
        win.minsize(560, 480)
        win.transient(self.root)
        win.grab_set()

        pad = tk.Frame(win, bg="#ffffff")
        pad.pack(fill="both", expand=True, padx=18, pady=14)

        # pack the buttons first so they never get clipped
        btns = tk.Frame(pad, bg="#ffffff")
        btns.pack(side="bottom", fill="x", pady=(12, 0))

        tk.Label(pad, text="Choose the drives or folders to index", bg="#ffffff", fg="#111827",
                 font=("Segoe UI", 11, "bold")).pack(anchor="w")
        tk.Label(pad, text="A wider scope is a more complete index, but the first scan takes longer.\nIndexing just your home folder covers most everyday searches.",
                 bg="#ffffff", fg="#6b7280", font=self.small_font, justify="left").pack(anchor="w", pady=(2, 6))

        stat = tk.Label(pad, text="", bg="#ffffff", fg="#6b7280", font=self.small_font)
        stat.pack(anchor="w", pady=(0, 8))
        if self.index.count:
            stat.configure(text="Current index: %s items · %s" % ("{:,}".format(self.index.count),
                                                     fmt_time(self.index.built_at)))
        else:
            stat.configure(text="No index yet. Pick a scope, then click Save and rebuild index.")

        list_wrap = tk.Frame(pad, bg="#e5e7eb")
        list_wrap.pack(fill="both", expand=True)
        inner = tk.Frame(list_wrap, bg="#ffffff")
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        lb = tk.Listbox(inner, font=self.ui_font, bd=0, highlightthickness=0,
                        selectmode="extended", activestyle="none", bg="#ffffff")
        sb = ttk.Scrollbar(inner, orient="vertical", command=lb.yview)
        lb.configure(yscrollcommand=sb.set)
        lb.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        roots = list(self.cfg.get("roots") or [])
        for r in roots:
            lb.insert("end", r)

        row = tk.Frame(pad, bg="#ffffff")
        row.pack(fill="x", pady=(10, 6))

        def add_folder():
            d = self.filedialog.askdirectory(title="Pick a folder to index")
            if d:
                d = os.path.normpath(d)
                if d not in roots:
                    roots.append(d)
                    lb.insert("end", d)

        def add_drive():
            drives = [d + ":\\" for d in "CDEFGHIJKLMNOPQRSTUVWXYZ" if os.path.isdir(d + ":\\")]
            menu = tk.Menu(win, tearoff=0)
            for d in drives:
                menu.add_command(label=d, command=lambda dd=d: _add(dd))
            menu.add_separator()
            menu.add_command(label="All fixed drives", command=lambda: [_add(d) for d in drives])
            menu.tk_popup(win.winfo_pointerx(), win.winfo_pointery())

        def _add(d):
            d = os.path.normpath(d)
            if d not in roots:
                roots.append(d)
                lb.insert("end", d)

        def remove_sel():
            for i in reversed(lb.curselection()):
                lb.delete(i)
                del roots[i]

        ttk.Button(row, text="Add folder", style="Flat.TButton", command=add_folder).pack(side="left")
        ttk.Button(row, text="Add drive", style="Flat.TButton", command=add_drive).pack(side="left", padx=4)
        def only_home():
            home = os.path.normpath(os.path.expanduser("~"))
            lb.delete(0, "end")
            roots.clear()
            roots.append(home)
            lb.insert("end", home)

        ttk.Button(row, text="Remove selected", style="Flat.TButton", command=remove_sel).pack(side="left")
        ttk.Button(row, text="Home folder only", style="Flat.TButton", command=only_home).pack(side="left", padx=4)

        opt = tk.Frame(pad, bg="#ffffff")
        opt.pack(fill="x", pady=(4, 6))
        var_hidden = tk.BooleanVar(value=bool(self.cfg.get("include_hidden")))
        self._make_toggle(opt, "Include hidden/system files", var_hidden).pack(side="left")
        var_sync = tk.BooleanVar(value=bool(self.cfg.get("auto_sync", True)))
        self._make_toggle(opt, "Sync index on launch", var_sync).pack(side="left", padx=(14, 0))

        tk.Label(pad, text="Exclude path keywords (comma separated, any match is skipped)", bg="#ffffff",
                 fg="#6b7280", font=self.small_font).pack(anchor="w", pady=(6, 2))
        excl_var = tk.StringVar(value=", ".join(self.cfg.get("excludes") or []))
        excl_entry = tk.Entry(pad, textvariable=excl_var, font=self.small_font, relief="flat",
                              bg="#f3f4f6", fg="#111827")
        excl_entry.pack(fill="x", ipady=4)

        def save_only():
            self.cfg.set("roots", roots)
            self.cfg.set("include_hidden", bool(var_hidden.get()))
            self.cfg.set("auto_sync", bool(var_sync.get()))
            self.cfg.set("excludes", [x.strip() for x in excl_var.get().split(",") if x.strip()])
            self.cfg.save()
            win.destroy()
            if not self.index.count:
                self.lbl_index.configure(text="Index: not built (settings saved)")

        def save_and_scan():
            save_only()
            self.start_scan(roots, [x.strip() for x in excl_var.get().split(",") if x.strip()])

        ttk.Button(btns, text="Cancel", style="Flat.TButton", command=win.destroy).pack(side="right")
        ttk.Button(btns, text="Save", style="Flat.TButton", command=save_only).pack(side="right", padx=6)
        ttk.Button(btns, text="Save and rebuild index", style="Accent.TButton",
                   command=save_and_scan).pack(side="right")

        # measure again from the real content, so the buttons can never be pushed out of the window
        win.update_idletasks()
        req_w = max(min(win.winfo_reqwidth(), int(sw * 0.5)), 560)
        req_h = max(min(win.winfo_reqheight(), int(sh * 0.86)), 420)
        win.geometry("%dx%d+%d+%d" % (req_w, req_h, max(x, 20), max(y, 20)))

    # ---------------- shutdown ----------------
    def on_close(self):
        try:
            self.cfg.set("window", self.root.geometry())
            self.cfg.save()
        except Exception:
            pass
        try:
            self._req_q.put(None)
        except Exception:
            pass
        self.root.destroy()


def main():
    if "--selftest" in sys.argv:
        sys.exit(selftest())
    if "--build" in sys.argv:
        # headless index rebuild (handy for a scheduled task)
        ensure_app_dir()
        cfg = Config()
        idx = FileIndex()
        t0 = time.time()

        def prog(total, folder, scanned):
            sys.stdout.write("\rScanning: %s items  %s" % ("{:,}".format(total), folder[-50:]))
            sys.stdout.flush()

        n = idx.build(cfg.get("roots"), cfg.get("excludes"), prog, None, None)
        idx.load(use_cache=False)
        idx.save_cache()
        sys.stdout.write("\rIndex built: %s items in %.1f s            \n"
                         % ("{:,}".format(n), time.time() - t0))
        return
    if "--sync" in sys.argv:
        # headless incremental refresh; falls back to a full rebuild when it cannot sync
        ensure_app_dir()
        cfg = Config()
        idx = FileIndex()
        t0 = time.time()
        res = idx.sync(cfg.get("roots"), cfg.get("excludes"))
        if res is None:
            sys.stdout.write("Cannot sync this index, doing a full rebuild…\n")
            n = idx.build(cfg.get("roots"), cfg.get("excludes"))
            idx.load(use_cache=False)
            idx.save_cache()
            sys.stdout.write("Index built: %s items in %.1f s\n" % ("{:,}".format(n), time.time() - t0))
        else:
            sys.stdout.write("Synced: %s items (+%s / -%s) in %.1f s\n" % (
                "{:,}".format(res[0]), "{:,}".format(res[1]),
                "{:,}".format(res[2]), res[3]))
            idx.load(use_cache=False)
            idx.save_cache()
        return
    ensure_app_dir()
    try:
        # declare DPI awareness before creating the window, otherwise the UI is stretched or clipped on HiDPI screens
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    import tkinter as tk
    root = tk.Tk()
    initial_query = ""
    if "--query" in sys.argv:
        try:
            initial_query = sys.argv[sys.argv.index("--query") + 1]
        except IndexError:
            initial_query = ""
    QuickFindApp(root, initial_query)
    root.mainloop()


if __name__ == "__main__":
    main()
