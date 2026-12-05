"""Provide safe text streams when Windows pythonw starts without a console."""
import os
import sys


def ensure_standard_streams():
    """Keep SDK/HTTP logging functional without saving OAuth callback URLs.

    pythonw sets stdout/stderr to None. Python's HTTP request logger still calls
    stderr.write(), so receiving a login redirect can fail before its code is
    handed to the SDK. Discard output only when a stream is missing; leave real
    console streams untouched. Never redirect callback URLs into a log file.
    """
    for name in ("stdout", "stderr"):
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
