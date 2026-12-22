# Media Sorter

Sorts large folders of images and videos by date, source, type and content. Runs entirely on this PC.

Double-click `Start Media Sorter.bat`, then work through the tabs:

1. **Set up**: scan a folder, then run AI tagging. Both can be stopped and continued.
2. **Library**: browse and filter. Click tags in the side list to narrow the results; counts follow the current filters. Select examples of a category, such as Memes, and press Teach. Teach at least
   two categories (for example Memes and Art) with 5 or more examples each, then press Apply to all files.
3. **Duplicates**: find identical files, and the same picture at another size, format or quality. Review them, then
   move the extras to the Recycle Bin. Small edits count as different pictures.
4. **Sort**: adjust the rules, make a preview, then move.
5. **Unreadable**: files that could not be opened, grouped by cause. Find them in Explorer, check them again, or
   move them to the Recycle Bin.
6. **History**: undo any sort, and see which files were removed.

## Good to know

- Nothing moves until you approve a preview. Files are never overwritten, and only
  duplicates and unreadable files you confirm are removed, to the Recycle Bin. Name clashes get ` (2)` added.
- Moves to another drive are copied and checksum-verified before the original is removed.
- Dates come from photo metadata, then the ID in Twitter and 4chan filenames, then video metadata, then the
  file's modified date. Filename dates are when the file was posted.
- `data/` holds the index, move history and thumbnails. Deleting it loses the ability to undo.
- It uses ComfyUI's Python (`../ComfyUI/.venv`) without changing it. If you move either folder, edit `PY` in the
  .bat file. Any Python 3.11+ with torch, timm, safetensors, numpy and Pillow 11.3+ works. ffmpeg must be on PATH.
- The AI is SmilingWolf's wd-eva02-large-tagger-v3 (Apache 2.0). Close ComfyUI while tagging to free graphics memory.

## Tests

    ..\ComfyUI\.venv\Scripts\python.exe -m unittest discover tests
