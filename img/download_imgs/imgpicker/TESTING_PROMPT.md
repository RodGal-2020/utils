You are testing a small Python tool called **imgpicker** in this repository,
under `utils/img/` (entry point `utils/img/pick_images.py`, package
`utils/img/imgpicker/`, input `utils/img/images.csv`, docs
`utils/img/README.md`). Read the README and the code first. Then test the tool
on this machine with real network access and report back. Fix only clear bugs,
keeping changes minimal and explaining each one. Do not redesign it.

Work inside `utils/img/` and use a throwaway output folder
(`--dest /tmp/imgpicker-test`) so nothing in the project is overwritten.

## 1. Environment
- Check the Python version (needs ≥ 3.11 for `tomllib`) and that Pillow is
  installed. Install Pillow if it is missing.
- Run `python pick_images.py --help` and check that it starts cleanly.

## 2. Each source, live, through the real code
Write a short throwaway script (not committed) that imports
`imgpicker.sources` and `imgpicker.net.Http` and calls, for the query
"Pierre-Simon Laplace":
- `commons_search(http, q, 10, 0)` and `commons_search(http, q, 10, 1)`
  (page 2 must differ from page 1),
- `wikidata_images(http, q)`: expect his P18 portrait and, if present, the
  grave image with "grave" in its text,
- `openverse_search(http, q, 10, 0)`,
- `commons_full_url(http, <a title from the search>, 800)`.

For each call, print the count and the first 3 items (source, title, license,
thumb URL). Flag any exception, empty result or field that is missing or
`None` (thumb, page_url, license).

If `PIXABAY_API_KEY` is set, also test `pixabay_search`. Otherwise just
confirm that the CLI prints that Pixabay is disabled.

## 3. Headless run
`python pick_images.py --auto --only laplace grundbegriffe nightingale_rosa --dest /tmp/imgpicker-test`
- It must finish without a traceback and produce three PNGs (longer side
  ≤ 800 px) plus `credits.csv` with author, license and URL for each.
- Open the three PNGs (or describe them) and say whether each is plausible:
  laplace = a portrait, grundbegriffe = the book or its title page,
  nightingale_rosa = the rose diagram.
- Run it again: every row must be reported as already chosen and skipped.

## 4. Rate limits and cache
- Run `--auto` on all rows with `--force --dest /tmp/imgpicker-test2`. Note
  any HTTP 429. The tool should back off and retry instead of failing.
- Run the same command a second time and compare the wall-clock time; the
  cached API calls should make it much faster.

## 5. GUI (server side + browser)
- Start `python pick_images.py --no-browser --port 8765 --dest /tmp/imgpicker-test3`
  in the background.
- With curl: `GET /api/rows`, `GET /api/row?file=laplace` (repeat until
  `loading` is false; expect 20 or more candidates with labels),
  `POST /api/more {"file":"laplace"}` (the candidate count should grow),
  `POST /api/choose {"file":"laplace","id":"<first id>"}` (the PNG and
  credits.csv must appear), `POST /api/skip {"file":"pascal","value":true}`,
  and `POST /api/query {"file":"gauss","query":"Carl Friedrich Gauss portrait painting","kind":"person"}`.
  Check that `images.csv` was updated, then restore it with
  `git checkout utils/img/images.csv`.
- If Playwright or a headless browser is available, open `http://127.0.0.1:8765/`,
  take screenshots, press `1` and `m`, and check the console for JS errors.
  Otherwise, ask me to open it and tell you what I see.
- Stop the server.

## 6. CLIP (optional; ask me before installing, it downloads ~1-2 GB)
If I agree: `pip install open_clip_torch`, start the GUI again and check that
the header shows "CLIP on" after loading, that `clip_pending` drops to 0 and
that candidates get `clip` probabilities. Compare the ranking for `laplace`
and `fermat` with and without `--no-clip`.

## Report
Give me a short table: step, result (OK / issue), details. Then list every
change you made to the code, with a one-line reason each, and anything you
think should be improved but did not change.
