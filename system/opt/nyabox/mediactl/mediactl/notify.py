"""Push notifications for something that can now run for hours unattended (the dedup scan, the
whole encode queue finishing) - a plain-text POST (message as the raw body, an optional Title
header) to a user-configured webhook URL. That's exactly ntfy's own simple publish format
(`curl -H "Title: ..." -d "message" ntfy.sh/mytopic`), and plain enough for most other simple
webhook/automation receivers too.
"""
from __future__ import annotations

import logging
import urllib.error
import urllib.request

log = logging.getLogger("mediactl.notify")


class NotifyError(Exception):
    pass


def _post(url: str, title: str, message: str) -> None:
    req = urllib.request.Request(url, data=message.encode(), method="POST",
                                 headers={"Title": title, "Content-Type": "text/plain; charset=utf-8"})
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except (urllib.error.URLError, OSError) as e:
        raise NotifyError(str(e)) from e


def send(url: str, title: str, message: str) -> None:
    """Best-effort - a notification failing (bad URL, offline relay, ...) must never break or
    delay the actual job it's reporting on. See test() for the dashboard's "send a test
    notification" button, where a failure should actually be reported instead."""
    if not url:
        return
    try:
        _post(url, title, message)
    except NotifyError as e:
        log.warning("notification to %s failed: %s", url, e)


def test(url: str) -> None:
    """Like send(), but raises NotifyError instead of swallowing it - for the Settings page's
    "send a test notification" button, which should actually report whether it worked."""
    _post(url, "NyaBox", "Test notification from the dashboard")
