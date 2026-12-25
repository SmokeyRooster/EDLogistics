"""Example EDLogistics plugin with its own tab: lists your Raven Colonial commanders and keeps a note.

Shows the three things a tab plugin needs: plugin_tab(), plugin_call() and the context.
"""

import json
import os
import threading

edl = None
lock = threading.Lock()  # calls from the tab can run at the same time


def plugin_start(context):
    global edl
    edl = context


def _read(name):
    with open(os.path.join(edl.plugin_dir, "ui", name), encoding="utf-8") as handle:
        return handle.read()


def plugin_tab():
    return {"title": "Launcher Demo", "html": _read("tab.html"), "css": _read("tab.css"), "js": _read("tab.js")}


def plugin_call(action, data):
    note_file = os.path.join(edl.data_dir, "note.json")
    if action == "load":
        # Names only: the page has no need for the keys
        names = [row["name"] for row in edl.raven_commanders()]
        note = ""
        with lock:
            if os.path.isfile(note_file):
                with open(note_file, encoding="utf-8") as handle:
                    note = json.load(handle).get("note", "")
        return {"commanders": names, "note": note}
    if action == "save":
        with lock, open(note_file, "w", encoding="utf-8") as handle:
            json.dump({"note": str(data or "")}, handle)
        return True
    if action == "link":
        edl.link_ravencolonial_commander(data["build"], data["commander"])
        return "Linked " + data["commander"]
    raise ValueError("Unknown action: " + action)
