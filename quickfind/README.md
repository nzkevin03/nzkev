# QuickFind File Search

A Windows desktop app that recreates the [Everything](https://www.voidtools.com/) experience: **build an index once, then results appear as you type**. Written in pure Python standard library (tkinter + sqlite3) — no third-party packages, no installer, no service.

Reference app: Everything 1.4.1.1022 (voidtools). QuickFind keeps the core experience — a resident local index, a live result table, filename-oriented operators and right-click actions — without depending on NTFS driver tricks.

## Screenshots

![QuickFind main window](assets/preview-main.png)

![Index scope dialog](assets/preview-settings.png)

---

## 1. Quick start

1. Double-click `Start QuickFind.bat` (launches through `pythonw`, so no console window flashes up),
   or run `python QuickFind.py`.
2. On first launch the **Index scope** dialog opens with your home folder already filled in.
   Click **Save and rebuild index** (≈1 minute for ~570k items, depending on the disk).
3. Back in the main window, just type. The next launch reads the cached index and is usable in 1–2 seconds.
4. After that, files you create **show up on the next launch without pressing anything**: a short
   background pass rescans only the folders that changed (see section 5). `F5` remains the full rebuild.

> Requires Python 3.9+ with the `tcl/tk` component (the official installer enables it by default).

## 2. Query syntax

| Query | Meaning | Example |
| --- | --- | --- |
| `report` | file name contains the term (case-insensitive by default) | `report` |
| `annual report` | space-separated terms are **ANDed** | `2026 budget` |
| `ext:pdf` / `type:pdf` | filter by extension, `;` for several | `ext:pdf;docx` |
| `size:>10mb` | size filter, supports `>` `<` `>=` `<=` and `..` | `size:1mb..50mb` |
| `path:Downloads` | match against the full path | `path:Downloads ext:zip` |
| `folder:` | folders only | `folder: node_modules` |
| `file:` | files only | `file: log` |
| `*.jp?` | wildcards | `*.png`, `IMG_2026*` |
| `^report.*\.md$` | regex (turn on the **Regex** toggle first) | — |

Toolbar toggles: **Match case / Whole word / Regex / Search path** (terms also match the path) /
**Hidden files**, plus the **Type** dropdown (All / Files only / Folders only).
Click a column header to cycle the sort order (Name, Path, Size, Modified, Type).

## 3. Shortcuts and actions

| Action | Result |
| --- | --- |
| typing | live search (~100 ms for a 570k-item index) |
| double click / `Enter` | open the selected item |
| right click | Open, Open containing folder, Copy full path, Copy file name, Delete to Recycle Bin, Properties, Export |
| `Ctrl+C` | copy the full path of the selection |
| `Ctrl+A` | select all rows |
| `Ctrl+F` | focus the search box |
| `F5` | rebuild the index from scratch (press once more while scanning to cancel) |
| `Esc` | clear the search box |
| **Export results** | write the current result set to CSV (UTF-8 BOM, opens cleanly in Excel) |

## 4. Command line

```bat
python QuickFind.py                        :: open the UI
python QuickFind.py --query "ext:pdf"      :: open the UI with a query already filled in
python QuickFind.py --sync                 :: incremental refresh (falls back to a rebuild)
python QuickFind.py --build                :: rebuild the index headless (good for a scheduled task)
python QuickFind.py --selftest             :: run the engine self-test (33 assertions, no UI)
```

## 5. How the index stays fresh

Every launch runs a short background pass, so a folder you created yesterday is searchable today
without remembering `F5`:

1. **Probe.** For each folder in the index, compare the stored mtime with the one on disk. A folder's
   mtime changes when an entry inside it is added, removed or renamed — and only then. Walking the
   folder tree without opening it takes a couple of seconds for ~70k folders.
2. **Nothing changed → stop.** The index is left untouched, no writes, no rebuild.
3. **Something changed → refresh.** The tree is rescanned with the same rules as a full build, reusing
   the rows of untouched subtrees, and the index is swapped atomically (`index.db.syncing` → `index.db`).
   Recorded root mtimes catch new entries added directly at the top of a root folder.
4. **Safety valve.** If the refreshed index would lose more than half of its rows (drive offline,
   permission denied), the pass is discarded instead of publishing a broken index. A changed index
   scope, a different exclude list or an older index format also skips the pass — press `F5` then.

Measured on a 670k-item index (home folder scope): probe-only pass **2–4 s**; a pass where something
changed **30–35 s** (it rewrites the index so that no row is ever left stale); full rebuild **73 s**.

Trade-off: a file whose *content* changed inside an untouched folder keeps its indexed size and mtime
until the next full rebuild. Names, paths and folder structure are always exact.

Excludes matter more than speed: adding `\.gradle\caches`, `\.git\`, `\build\`, `node_modules` to the
exclude list keeps build caches out of the index and makes every pass shorter.

The scope dialog has **Sync index on launch** to turn the automatic pass off.

## 6. Where data lives

| Content | Path |
| --- | --- |
| Index cache (SQLite) | `%LOCALAPPDATA%\QuickFind\index.db` |
| In-memory snapshot (fast start) | `%LOCALAPPDATA%\QuickFind\index.pkl.gz` |
| Config (scope, toggles, window size) | `%LOCALAPPDATA%\QuickFind\config.json` |

Delete the whole `%LOCALAPPDATA%\QuickFind` folder to remove every trace. The app writes no registry
keys and installs no service.

## 7. Why it is fast

1. **One scan, many queries.** Traversal uses `os.scandir`; on Windows `DirEntry.stat()` reuses the
   attributes returned by the directory enumeration, so no extra syscall per entry. ~570k items in
   roughly 70–90 seconds on first run. Junctions and symlinks are skipped to avoid loops.
2. **Two storage layers.** SQLite for durable, crash-safe writes (`journal_mode=OFF`, batches of 4000);
   then eight parallel in-memory lists (path, name, lower-case name, extension, size, mtime, is-dir,
   is-hidden) so a search never touches the database.
3. **Progressive narrowing with list comprehensions.** Every term is one `in` filter over the previous
   candidate list. Lower-case names are computed at index time, so searching never calls `lower()`.
4. **Search on a worker thread with a generation counter.** A search is dispatched 110 ms after typing
   stops and only the newest result is rendered; stale results are dropped, so the UI never blocks.
5. **Render cap.** A query can match hundreds of thousands of rows, so the table renders the first 5000
   and the status bar says "showing first N rows, add another filter" — scrolling stays smooth.
6. **Startup snapshot.** The in-memory index is pickled into `index.pkl.gz` (gzip level 1); restoring it
   is several times faster than re-reading SQLite.
7. **Refresh proportional to change.** The launch sync stats folders instead of opening them, and only
   entries under changed folders are re-read, so a quiet profile costs seconds and a busy one stays
   bounded by one rebuild (which runs on a worker thread — the window is usable throughout).

## 8. Known limits

- Searches **names and paths only**, not file contents (Everything's default behaviour as well).
- The index still has **no live filesystem listener** (no USN journal / `ReadDirectoryChangesW`): changes
  are picked up at the next launch, not the instant a file is saved. `F5` forces a full rebuild.
- A file edited in place (content only) keeps its indexed size/mtime until that full rebuild.
- No global hotkey, no Everything HTTP/FTP server, no full ET syntax.
- Indexing all of `C:` can reach a million+ rows; prefer scoping to your home folder or work drive.

## 9. Building a standalone exe

```bat
pip install pyinstaller
pyinstaller --noconsole --onefile --name QuickFind QuickFind.py
```

`dist\QuickFind.exe` then runs without Python installed (about 12 MB).
