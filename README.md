# Media Manager

Browse, search, sort and clean up large collections of images and videos. Runs entirely on this PC.

Double-click `Start Media Manager.bat`, then work through the tabs:

1. **Set up**: scan a folder, then run AI tagging. Both can be stopped and continued.
2. **Library**: browse and filter, and save searches you use often. Click a picture to view it; right-click it, or select several, to open, copy,
   rename, move or delete them. Press F while viewing to mark a favorite. Delete sends files to
   the Recycle Bin. Click tags in the side list to narrow the results; counts follow the current filters. Select examples of a category, such as Memes, and press Teach. Teach at least
   two categories (for example Memes and Art) with 5 or more examples each, then press Apply to all files.
3. **Duplicates**: find identical files, and the same picture at another size, format or quality. Review them, then
   move the extras to the Recycle Bin. Small edits count as different pictures.
4. **Sort**: adjust the rules, make a preview, then move. Or choose **Everything into one folder** to gather files from
   every scanned folder into one place.
5. **Unreadable**: files that could not be opened, grouped by cause. Find them in Explorer, check them again, or
   move them to the Recycle Bin.
6. **History**: undo any sort, and see which files were removed.

## Good to know

- Nothing moves until you approve a preview. Files are never overwritten, and only
  files you confirm are removed, to the Recycle Bin. Name clashes get ` (2)` added.
- Moves to another drive are copied and checksum-verified before the original is removed.
- Dates come from photo metadata, then the ID in Twitter and 4chan filenames, then video metadata, then the
  file's modified date. Filename dates are when the file was posted.
- `data/` holds the index, move history and thumbnails. Deleting it loses the ability to undo.
- The index is backed up to `data/backups/` on the first start of each day, keeping the last 3. To restore one, close the
  app, delete `library.db`, `library.db-wal` and `library.db-shm` from `data/`, then copy the backup there as `library.db`.
  Backups cover tags, categories, favorites and history, not the pictures themselves.
- It uses ComfyUI's Python (`../ComfyUI/.venv`) without changing it. If you move either folder, edit `PY` in the
  .bat file. Any Python 3.11+ with torch, timm, safetensors, numpy and Pillow 11.3+ works. ffmpeg must be on PATH.
- The AI is SmilingWolf's wd-eva02-large-tagger-v3 (Apache 2.0). Close ComfyUI while tagging to free graphics memory.

## Tests

    ..\ComfyUI\.venv\Scripts\python.exe -m unittest discover tests
