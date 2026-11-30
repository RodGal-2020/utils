# imgpicker

Find images for a presentation and pick each one with a single click.

```
cd utils/img
pip install pillow                 # required
python pick_images.py              # opens the GUI; images go to ./downloads/
```

## What it does

1. Reads `images.csv` (`file,query,kind,commons_title`).
2. For every row, in parallel and in the background, it queries:
   - **Wikidata**: canonical image of the matching entity (P18), plus grave,
     signature and other images, which are labelled as such.
   - **Wikimedia Commons**: full-text search, with and without the kind
     suffix (e.g. "portrait").
   - **Openverse**: openly licensed images from Flickr, museums, etc.
   - **Pixabay**: only if `PIXABAY_API_KEY` (or `--pixabay-key`) is set.
3. It labels each candidate (portrait, photo, gravestone, statue, signature,
   document, diagram, building, object) and ranks it by the row's `kind`:
   - **Metadata**: keywords in titles, categories and tags. Always on.
   - **CLIP**: looks at the image itself. Used automatically if
     `pip install open_clip_torch` is installed (~1-2 GB with torch; the
     model downloads once).
4. The GUI shows thumbnails straight from the sources. Only the image you
   click is downloaded at full size, saved as `downloads/<file>.png` (longer
   side ≤ 800 px) and recorded in `downloads/credits.csv`.

## GUI keys

| Key | Action |
|---|---|
| `↑` `↓` / `k` `j` | previous / next row |
| `1` … `9`, `0` | pick candidate 1-10 (or click it) |
| `m` | more results (next page from every source) |
| `s` | skip row / un-skip |
| `h` | hide candidates whose label the row's kind avoids |
| `r` | re-sort by score (e.g. after CLIP finishes) |
| `/` | edit the query (Enter searches again and saves it to the CSV) |

Clicking a label chip hides or shows that label. After a pick, the GUI jumps
to the next pending row.

## Options

```
python pick_images.py --auto                      # no GUI: best-ranked candidate per row
python pick_images.py --only laplace gauss        # some rows only
python pick_images.py --sources commons,wikidata  # choose sources
python pick_images.py --per-source 20             # more candidates per page
python pick_images.py --dest ../../img            # save straight into the presentation
python pick_images.py --config my_labels.toml     # your own labels and kinds
python pick_images.py --no-clip                   # never use CLIP
```

## CSV

| column | meaning |
|---|---|
| `file` | output name without extension (`laplace` → `laplace.png`) |
| `query` | search text (editable from the GUI) |
| `kind` | `person`, `document`, `diagram`, `artwork`, `place` or `any` (see `imgpicker/labels.toml`) |
| `commons_title` | optional: an exact Commons file, pinned as the first candidate |

Other columns are preserved.

## Adapting it

`imgpicker/labels.toml` defines the labels (keywords and CLIP prompt) and the
kinds (which labels to prefer and which to avoid). To add a new case, for
example maps, add a `[labels.map]` and a `[kinds.place]` that prefers it.

## Files

- `downloads/<file>.png`, `downloads/credits.csv`: results.
- `downloads/.imgpicker-cache.sqlite`: API cache for 14 days. Delete it to
  force fresh searches.
- `downloads/.skipped.json`: skipped rows.
