"""Minimal side-effect guard used by StrategyPlugin conformance tests.

This is a test aid for trusted local Python code, not a security sandbox.
"""

from __future__ import annotations

import builtins
import io
import os
import random
import secrets
import socket
import sqlite3
import subprocess
import time
import uuid
from contextlib import ExitStack, contextmanager
from unittest.mock import patch


def _forbidden(*args, **kwargs):
    raise AssertionError("external effects are forbidden during strategy evaluation")


@contextmanager
def deny_external_effects():
    try:
        import psycopg2
    except ImportError:
        psycopg2 = None
    try:
        import requests
    except ImportError:
        requests = None

    with ExitStack() as stack:
        stack.enter_context(patch.object(builtins, "open", side_effect=_forbidden))
        stack.enter_context(patch.object(io, "open", side_effect=_forbidden))
        stack.enter_context(patch.object(os, "getenv", side_effect=_forbidden))
        stack.enter_context(patch.object(os, "getpid", side_effect=_forbidden))
        stack.enter_context(patch.object(os, "getppid", side_effect=_forbidden))
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        stack.enter_context(patch.object(random, "random", side_effect=_forbidden))
        stack.enter_context(patch.object(random, "randint", side_effect=_forbidden))
        stack.enter_context(patch.object(random, "choice", side_effect=_forbidden))
        stack.enter_context(patch.object(secrets, "choice", side_effect=_forbidden))
        stack.enter_context(patch.object(secrets, "token_bytes", side_effect=_forbidden))
        stack.enter_context(patch.object(secrets, "token_hex", side_effect=_forbidden))
        stack.enter_context(patch.object(secrets, "token_urlsafe", side_effect=_forbidden))
        stack.enter_context(patch.object(socket, "socket", side_effect=_forbidden))
        stack.enter_context(patch.object(socket, "create_connection", side_effect=_forbidden))
        stack.enter_context(patch.object(sqlite3, "connect", side_effect=_forbidden))
        stack.enter_context(patch.object(subprocess, "Popen", side_effect=_forbidden))
        stack.enter_context(patch.object(subprocess, "run", side_effect=_forbidden))
        stack.enter_context(patch.object(time, "sleep", side_effect=_forbidden))
        stack.enter_context(patch.object(time, "time", side_effect=_forbidden))
        stack.enter_context(patch.object(time, "monotonic", side_effect=_forbidden))
        stack.enter_context(patch.object(time, "perf_counter", side_effect=_forbidden))
        stack.enter_context(patch.object(uuid, "uuid4", side_effect=_forbidden))

        if psycopg2 is not None:
            stack.enter_context(patch.object(psycopg2, "connect", side_effect=_forbidden))

        if requests is not None:
            stack.enter_context(
                patch.object(requests.sessions.Session, "request", side_effect=_forbidden)
            )
        yield

