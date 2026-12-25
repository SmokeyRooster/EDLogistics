# Writing plugins for EDLogistics

Plugin API version 2 (EDLogistics 2.5.5 and later). Plugins are written in Python. Plugins written for
version 1 keep working.

## Folder layout

```
EDLogistics\
  EDLogistics.exe
  plugins\
    jump_counter\
      plugin.py      required
      plugin.json    optional
      data\          created for you: keep your files here
```

Restarting is not needed to find a new plugin: open Setup, scroll to **Plugins** and tick it.
After changing a plugin's code, restart EDLogistics.

## plugin.json

```json
{
  "name": "Jump Counter",
  "version": "1.0",
  "author": "Your name",
  "description": "Counts your jumps.",
  "api_version": 2
}
```

## Hooks

These are optional, as are `plugin_tab` and `plugin_call` below.

```python
def plugin_start(context):
    """Called once when the plugin is switched on."""

def journal_entry(entry, info):
    """Called for every journal line."""

def plugin_stop():
    """Called when the plugin is switched off or the app closes."""
```

`context` has `api_version`, `app_version`, `plugin_dir`, `data_dir` and `logger`
(a standard Python logger; its messages go to the EDLogistics log).

`entry` is the journal line as a dict, as the game wrote it.

`info` has:

| Key | Meaning |
|---|---|
| `commander` | Commander name, or `""` if not known yet |
| `journal_path` | The journal file the line came from |
| `journal_dir` | Its folder (one per account if you run several) |
| `is_live` | `False` for lines read back: at start-up or on a journal rescan |

**Check `is_live`** before doing anything that should happen once, such as playing a sound or
sending something. The same line can arrive again after a restart or a rescan.

## Your own tab

Return one from `plugin_tab()`, which is called once, after `plugin_start`:

```python
def plugin_tab():
    return {"title": "Launcher", "html": "...", "css": "...", "js": "..."}
```

`title` is required (24 characters at most). `html` is the content of the page body.

The tab runs in its own sandboxed frame, so its styles and scripts cannot touch the app or other
plugins. That also means:

- `pywebview.api` is not there. Use `edl.call(action, data)`.
- There is no `localStorage` or cookies: keep data in `context.data_dir` through `plugin_call`.
- Put scripts and styles in `js` and `css`; the frame cannot load files from your folder.
- The app's theme colours are available as CSS variables: `--bg-main`, `--bg-panel`, `--bg-card`,
  `--bg-btn`, `--bg-btn-hover`, `--bg-select`, `--accent`, `--accent-fg` (text on an accent fill),
  `--border`, `--fg-primary`, `--fg-muted`, `--fg-ok`, `--fg-warn`, `--fg-danger`. An open tab is
  updated as soon as the theme changes.

## Calls from your tab

```js
const result = await edl.call("launch", { program: "edmc" });
```

```python
def plugin_call(action, data):
    ...
    return {"started": True}   # anything that can be written as JSON
```

A call reaches only your own plugin. An exception rejects the promise in the page. Each call runs
on a thread of its own, so a slow program launch holds nothing else up, but two calls can run at
the same time: protect shared files and variables with a lock.

## Raven Colonial

On `context`:

| Call | What it does |
|---|---|
| `raven_commanders()` | `[{"name": ..., "key": ...}]` for the commanders and keys entered in Setup |
| `fetch_ravencolonial_build(url_or_id, commander="")` | The build, with the key filled in for you |
| `link_ravencolonial_commander(url_or_id, commander, unlink=False)` | Link or unlink a commander on a build |

Both raise an exception on failure. You do not need to copy or store the keys. Never log them or
send them anywhere but Raven Colonial.

## Rules

- The hooks other than `plugin_call` share one thread. Return quickly; start your own thread for slow work.
- An exception is logged and shown in Setup. After 20 errors the plugin is stopped until restart.
- You can import your own files with relative imports (`from . import helper`).
- The released app is a packaged `.exe`. Only modules packaged with it can be imported, so
  put any other pure-Python library inside your plugin folder. Do not count on `tkinter`,
  `unittest` or `xmlrpc`.
- Only the hooks and fields above are the API. Reaching into the app's own modules may break
  with any release.

## For users

A plugin is a program. It can read your files, including your API keys, and use the network.
Only switch on plugins from people you trust.

## Example

`examples\plugins\jump_counter` reads journal lines. `examples\plugins\launcher_demo` has a tab,
calls and Raven Colonial. Copy a folder into `plugins\`.
