# Media Manager

A local-first app for browsing, searching, de-duplicating and organizing very large image and video collections. It
tags files with a vision model on your own graphics card, so nothing is uploaded.

![The Library, showing results for the search (mountain or ocean) -building width>=1600](docs/search.png)

- **Search language**: `(cat or dog) -type:video width>=1920 year:2023`, parsed into parameterized SQL.
- **Find similar**: ranks the whole library by what the AI saw in a picture, optionally within a search.
- **Teach by example**: mark a few pictures as a category and the rest are sorted to match.
- **Duplicate finder**: matches the same picture across sizes, formats and quality, but treats small edits as different.
- **Safe file handling**: every move is previewed, journaled and undoable, and interrupted moves are recovered.

## Screenshots

**Find similar** ranks the library by likeness to one picture:

![Pictures ordered by similarity to a sunset over a lake](docs/similar.png)

**The viewer** shows file details and the tags the AI found:

![A night landscape with its details, tags and file actions](docs/view.png)

**Duplicates** are matched across sizes and formats, keeping the best copy:

![The same picture as a large JPEG marked Keep and a small WebP marked Remove](docs/duplicates.png)

The pictures shown are computer-generated samples, tagged by the real model.

## How it works

| Part | Approach |
|---|---|
| `query.py` | Recursive descent parser. User text only ever becomes SQL parameters, and errors point at the character. |
| `similar.py` | Exact cosine search over 1024-number embeddings with NumPy. |
| `tagger.py` | Parallel image decoding feeds batched GPU inference; a small classifier learns categories from embeddings. |
| `dupes.py` | Compact fingerprints find candidates, then a strict local comparison confirms them. |
| `mover.py` | Write-ahead journal, crash recovery and checksum-verified moves between drives. |
| `server.py` | Python standard library HTTP server, bound to this PC, with a per-run token and host checks. |
| `static/index.html` | One page of plain JavaScript, with no build step or dependencies. |

**Why exact similarity search?** An approximate index would be faster, but needs building, tuning and updating. On a
made-up library of 100,000 files with 2.3 million tags, exact search takes about 0.4 seconds, after about 1.2 seconds for the
first one (desktop PC, `python tools/benchmark.py`). That is quick enough to keep the simpler design.

**How is the parser tested?** Besides fixed cases, a test builds 300 random expressions alongside equivalent Python
functions and checks that both select the same files.

## Getting started

Needs Windows, Python 3.11 or later, and [ffmpeg](https://ffmpeg.org) on PATH.

    pip install -r requirements-ai.txt
    python -m media_manager.server

The app opens in your browser. Tagging needs a one-time 1.26 GB model download, offered on the **Set up** tab, and runs
best on an NVIDIA graphics card. To use everything except the AI features, install `requirements.txt` instead.

`Start Media Manager.bat` is a shortcut that borrows the Python environment of a [ComfyUI](https://github.com/comfyanonymous/ComfyUI)
folder next to this one, without changing it. To use a different Python, edit `PY` in that file.

## Using it

1. **Set up**: scan a folder, then run AI tagging. Both can be stopped and continued.
2. **Library**: search, filter, and save the searches you use often.
   - Press `/` to search. **Search tips** lists the syntax, and the tag list narrows results with a click.
   - Click a picture to view it. Right-click it, or select several, to open, copy, rename, move or delete them.
   - Press `F` while viewing to mark a favorite.
   - To sort by your own categories, such as Photos and Artwork, select 5 or more examples of each and press **Teach**.
     Then press **Apply categories to all files**.
3. **Duplicates**: find identical files, and the same picture at another size, format or quality. Review them, then
   move the extras to the Recycle Bin.
4. **Sort**: adjust the rules, make a preview, then move. Or choose **Everything into one folder** to gather files from
   every scanned folder.
5. **Unreadable**: see files that could not be opened, grouped by cause, and check them again or remove them.
6. **History**: undo any sort, and see which files were removed.

## Design notes

- **Nothing moves without approval.** Files are never overwritten, name clashes get ` (2)` added, and deleted files go to
  the Recycle Bin.
- **Moves between drives** are copied and checksum-verified before the original is removed.
- **Dates** come from photo metadata, then timestamps encoded in filenames, then video metadata, then the file's modified
  date. Many websites strip metadata but leave the upload time in the filename.
- **Private data stays local.** `data/` holds the index, move history and thumbnails, and is never committed.
- **Daily backups** of the index go to `data/backups/`, keeping the last 3. To restore one, close the app, delete
  `library.db`, `library.db-wal` and `library.db-shm` from `data/`, then copy the backup there as `library.db`. Backups
  cover tags, categories, favorites and history, not the pictures themselves.
- **The AI model** is [wd-eva02-large-tagger-v3](https://huggingface.co/SmilingWolf/wd-eva02-large-tagger-v3) by SmilingWolf
  (Apache 2.0).

## Tests

    pip install -r requirements.txt
    python -m unittest discover tests

The tests use a stand-in for the AI model, so they need no graphics card or download. GitHub Actions runs them on
Windows with Python 3.11 and 3.13 for every push.
