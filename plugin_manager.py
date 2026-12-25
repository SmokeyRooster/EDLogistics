"""Third-party plugins for EDLogistics (plugin API version 2). See PLUGINS.md.

A plugin is a folder in ``plugins\\`` holding ``plugin.py`` and, optionally, ``plugin.json``.
Its code is only imported once the user has enabled it. The hooks run on one plugin thread, so a
slow plugin delays other plugins but never the app. ``plugin_call`` (from the plugin's own tab)
runs on a thread of its own.
"""

from __future__ import annotations

import importlib.util
import json
import logging
import os
import queue
import re
import sys
import threading
from typing import Any, Callable, Dict, Iterable, List, Optional

API_VERSION = 2
MAX_PENDING = 10000   # journal lines waiting for plugins
MAX_ERRORS = 20       # a plugin that keeps failing is switched off until restart
MAX_TAB_TITLE = 24

logger = logging.getLogger("EDLogisticsWebView2.Plugins")


class PluginContext:
    """What a plugin is given in plugin_start()."""

    def __init__(self, plugin_id: str, app_version: str, plugin_dir: str, data_dir: str,
                 services: Optional[Dict[str, Callable[..., Any]]] = None):
        self._services = services or {}
        self.api_version = API_VERSION
        self.app_version = app_version
        self.plugin_dir = plugin_dir
        self.data_dir = data_dir
        self.logger = logging.getLogger(f"EDLogisticsWebView2.Plugins.{plugin_id}")

    # ---- Raven Colonial -----------------------------------------------------------
    def _service(self, name: str) -> Callable[..., Any]:
        if name not in self._services:
            raise RuntimeError(f"{name} is not available in this version of EDLogistics")
        return self._services[name]

    def raven_commanders(self) -> List[Dict[str, str]]:
        """[{"name": ..., "key": ...}] as entered in Setup."""
        return self._service("raven_commanders")()

    def fetch_ravencolonial_build(self, url_or_id: str, commander: str = "") -> dict:
        return self._service("fetch_ravencolonial_build")(url_or_id, commander)

    def link_ravencolonial_commander(self, url_or_id: str, commander: str, unlink: bool = False) -> dict:
        return self._service("link_ravencolonial_commander")(url_or_id, commander, unlink)


class PluginManager:
    def __init__(self, app_version: str, plugins_dir: str, enabled: Iterable[str] = (),
                 services: Optional[Dict[str, Callable[..., Any]]] = None):
        self.services = dict(services or {})
        self._tabs: Dict[str, Dict[str, str]] = {}
        self.app_version = app_version
        self.plugins_dir = plugins_dir
        self.enabled = {str(x) for x in enabled or ()}
        self._loaded: Dict[str, Any] = {}     # id -> module
        self._errors: Dict[str, str] = {}     # id -> last error
        self._failures: Dict[str, int] = {}
        self._queue: "queue.Queue[Callable[[], None]]" = queue.Queue(maxsize=MAX_PENDING)
        self._dropped = 0
        self._thread: Optional[threading.Thread] = None

    # ---- called by the app (any thread) ------------------------------------------
    def start(self) -> None:
        try:
            os.makedirs(self.plugins_dir, exist_ok=True)
        except OSError as exc:
            logger.warning("Could not create the plugins folder: %s", exc)
        self._thread = threading.Thread(target=self._run, name="plugins", daemon=True)
        self._thread.start()
        for plugin_id in sorted(self.enabled):
            self._post(lambda p=plugin_id: self._load(p))

    def journal_entry(self, entry: Dict[str, Any], info: Dict[str, Any]) -> None:
        if not self.enabled:
            return
        self._post(lambda: self._deliver(entry, info))

    def set_enabled(self, plugin_id: str, on: bool) -> None:
        if on:
            if plugin_id not in self.discover():
                return
            self.enabled.add(plugin_id)
            self._errors.pop(plugin_id, None)
            self._failures.pop(plugin_id, None)
            self._post(lambda: self._load(plugin_id))
        else:
            self.enabled.discard(plugin_id)
            self._post(lambda: self._unload(plugin_id))

    def tabs(self) -> List[Dict[str, str]]:
        return [dict(tab, id=plugin_id) for plugin_id, tab in sorted(self._tabs.items())]

    def call(self, plugin_id: str, action: str, data: Any = None) -> Dict[str, Any]:
        """A plugin's tab calling its own plugin. Runs on the caller's thread, not the plugin thread."""
        module = self._loaded.get(plugin_id)
        hook = getattr(module, "plugin_call", None)
        if hook is None:
            return {"ok": False, "error": "This plugin is not running or takes no calls."}
        try:
            result = hook(str(action), data)
            json.dumps(result)  # must be able to reach the page
            return {"ok": True, "result": result}
        except BaseException as exc:
            logger.warning("Plugin %s failed on call %r", plugin_id, action, exc_info=True)
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    def _read_tab(self, plugin_id: str, module: Any) -> None:
        hook = getattr(module, "plugin_tab", None)
        if hook is None:
            return
        try:
            tab = hook()
            title = str(tab.get("title") or "").strip()[:MAX_TAB_TITLE]
            if not title:
                raise ValueError("plugin_tab() needs a title")
            self._tabs[plugin_id] = {"title": title, **{k: str(tab.get(k) or "") for k in ("html", "css", "js")}}
            logger.info("Plugin %s added the tab %s", plugin_id, title)
        except BaseException as exc:
            self._errors[plugin_id] = f"Tab failed: {type(exc).__name__}: {exc}"
            logger.warning("Plugin %s could not add its tab", plugin_id, exc_info=True)

    def list_plugins(self) -> List[Dict[str, Any]]:
        out = []
        for plugin_id, meta in sorted(self.discover().items()):
            out.append({
                "id": plugin_id,
                "name": str(meta.get("name") or plugin_id),
                "version": str(meta.get("version") or ""),
                "author": str(meta.get("author") or ""),
                "description": str(meta.get("description") or ""),
                "enabled": plugin_id in self.enabled,
                "error": self._errors.get(plugin_id, ""),
            })
        return out

    def stop(self) -> None:
        if not self._thread:
            return
        for plugin_id in list(self._loaded):
            self._post(lambda p=plugin_id: self._unload(p))
        self._post(None)
        self._thread.join(timeout=3.0)
        self._thread = None

    def wait_idle(self) -> None:
        """Block until everything queued so far has run (used by tests)."""
        self._queue.join()

    def discover(self) -> Dict[str, Dict[str, Any]]:
        found: Dict[str, Dict[str, Any]] = {}
        try:
            names = os.listdir(self.plugins_dir)
        except OSError:
            return found
        for name in names:
            folder = os.path.join(self.plugins_dir, name)
            if name.startswith((".", "_")) or not os.path.isfile(os.path.join(folder, "plugin.py")):
                continue
            meta: Dict[str, Any] = {}
            try:
                with open(os.path.join(folder, "plugin.json"), "r", encoding="utf-8-sig") as handle:
                    loaded = json.load(handle)
                if isinstance(loaded, dict):
                    meta = loaded
            except FileNotFoundError:
                pass
            except (OSError, ValueError) as exc:
                logger.warning("Plugin %s: plugin.json could not be read: %s", name, exc)
            found[name] = meta
        return found

    # ---- the plugin thread ---------------------------------------------------------
    def _post(self, job: Optional[Callable[[], None]]) -> None:
        try:
            self._queue.put_nowait(job)
        except queue.Full:
            self._dropped += 1
            if self._dropped % 1000 == 1:
                logger.warning("Plugins are too slow: %d journal line(s) not delivered", self._dropped)

    def _run(self) -> None:
        while True:
            job = self._queue.get()
            try:
                if job is None:
                    return
                job()
            except BaseException as exc:  # a plugin must never end this thread
                logger.warning("Plugin job failed: %r", exc)
            finally:
                self._queue.task_done()

    def _load(self, plugin_id: str) -> None:
        if plugin_id in self._loaded or plugin_id not in self.enabled:
            return
        meta = self.discover().get(plugin_id)
        if meta is None:
            logger.debug("Plugin %s is enabled but not installed", plugin_id)
            return
        try:
            if int(meta.get("api_version") or API_VERSION) > API_VERSION:
                self._errors[plugin_id] = "Needs a newer version of EDLogistics."
                logger.warning("Plugin %s needs plugin API %s", plugin_id, meta.get("api_version"))
                return
            folder = os.path.join(self.plugins_dir, plugin_id)
            module_name = "edl_plugin_" + re.sub(r"\W", "_", plugin_id)
            spec = importlib.util.spec_from_file_location(
                module_name, os.path.join(folder, "plugin.py"), submodule_search_locations=[folder])
            module = importlib.util.module_from_spec(spec)
            sys.modules[module_name] = module
            spec.loader.exec_module(module)
            data_dir = os.path.join(folder, "data")
            os.makedirs(data_dir, exist_ok=True)
            if hasattr(module, "plugin_start"):
                module.plugin_start(PluginContext(plugin_id, self.app_version, folder, data_dir, self.services))
            self._loaded[plugin_id] = module
            self._read_tab(plugin_id, module)
            logger.info("Plugin loaded: %s %s", plugin_id, meta.get("version") or "")
        except BaseException as exc:
            self._errors[plugin_id] = f"Failed to start: {type(exc).__name__}: {exc}"
            logger.warning("Plugin %s failed to start", plugin_id, exc_info=True)

    def _unload(self, plugin_id: str) -> None:
        module = self._loaded.pop(plugin_id, None)
        self._tabs.pop(plugin_id, None)
        if module is None:
            return
        try:
            if hasattr(module, "plugin_stop"):
                module.plugin_stop()
            logger.info("Plugin stopped: %s", plugin_id)
        except BaseException:
            logger.warning("Plugin %s failed to stop", plugin_id, exc_info=True)

    def _deliver(self, entry: Dict[str, Any], info: Dict[str, Any]) -> None:
        for plugin_id, module in list(self._loaded.items()):
            hook = getattr(module, "journal_entry", None)
            if hook is None:
                continue
            try:
                hook(dict(entry), dict(info))  # copies, so one plugin cannot change what the next sees
            except BaseException as exc:
                self._failures[plugin_id] = self._failures.get(plugin_id, 0) + 1
                self._errors[plugin_id] = f"{type(exc).__name__}: {exc}"
                logger.warning("Plugin %s failed on %s", plugin_id, entry.get("event"), exc_info=True)
                if self._failures[plugin_id] >= MAX_ERRORS:
                    self._errors[plugin_id] = "Stopped after repeated errors. See the log."
                    self._unload(plugin_id)
