# Writing plugins for EDLogistics

Plugin API version 1. Plugins are written in Python.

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
  "api_version": 1
}
```

## Hooks

All three are optional.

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

## Rules

- All plugins share one thread. Return quickly; start your own thread for network or slow work.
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

See `examples\plugins\jump_counter`. Copy that folder into `plugins\`.
