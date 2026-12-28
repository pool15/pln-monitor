# web

The web UI, served by the collector process on `PLC_WEB_PORT`.

- `index.html`: the single page, six tabs switched by URL fragment: **View**
  (`#view`: network map, anchor/peer chooser, the pair's stats, spectrum and
  waterfall, and the daily summary with a date chooser), **Files** (`#files`:
  capture sets and daily analyses, sortable, with download / retire / delete;
  export and import), **Configure** (`#configure`: adapter labels, runtime
  settings, deployment settings), **Status** (`#status`: host, adapters, link
  errors, command health), **About** (`#about`) and **Reference**
  (`#reference`).
- `webui.py`: HTTP routes (see its docstring) and plot rendering.
- `plot_tonemap.py`: the two views, **spectrum** (newest capture over the span's
  typical and full range, annotated; optional plain / compare-with) and
  **waterfall**, using the active regulatory profile's bands. Also a CLI.

Changes (POSTs) need the `X-PLN-Request: 1` header and a same-origin request;
set `PLC_UI_TOKEN` to require an access token for them too, which also turns on
import from the Files tab. Export, import and their checks are in
`collector/bundle.py`. Nothing in the UI writes to an adapter.
