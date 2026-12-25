"""Example EDLogistics plugin: counts your jumps and writes them to the log."""

log = None
jumps = 0


def plugin_start(context):
    global log
    log = context.logger
    log.info("Jump Counter ready")


def journal_entry(entry, info):
    global jumps
    if not info["is_live"] or entry.get("event") != "FSDJump":
        return
    jumps += 1
    log.info("Jump %d: %s reached %s", jumps, info["commander"] or "CMDR", entry.get("StarSystem"))


def plugin_stop():
    log.info("Jump Counter stopped after %d jump(s)", jumps)
