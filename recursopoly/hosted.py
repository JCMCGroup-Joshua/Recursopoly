"""Running Recursopoly inside another website, hidden.

Off unless RECURSOPOLY_LINK_KEY(_FILE) is set; ``python app.py`` on its own
works as it always has. When it is on:

* Nobody reaches any page, file or socket here without a pass from the
  website. Everyone else gets the website's own "Not Found".
* A **host** pass is given for a hosting password. The website keeps the
  passwords and says which rule sets each one opens. It is asked again
  whenever that matters, so changing a password shuts the old one out at once.
* A **player** pass opens one game, by its code, and nothing else.

A pass is signed with the key both sites share, works once and lasts a
minute. It is swapped for a signed cookie that ends with the browser.

Settings (environment):
  RECURSOPOLY_LINK_KEY or _FILE   the shared key; turns this on
  RECURSOPOLY_SITE                how this server reaches the website
  RECURSOPOLY_PREFIX              the address it is served under (/table)
  RECURSOPOLY_DATA                a folder for settings, rule sets, saves and scores
  RECURSOPOLY_JOIN_AT             what the lobby tells players to open
  RECURSOPOLY_HTTP=1              only for trying it out without HTTPS
"""

import hmac
import json
import logging
import os
import secrets
import shutil
import threading
import time
import urllib.error
import urllib.request

from flask import request, session
from itsdangerous import BadData, URLSafeTimedSerializer
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.wrappers import Request, Response

log = logging.getLogger("recursopoly.hosted")

PASS_SECONDS = 60
MAX_CODES = 10          # games one browser may hold a place in
AWAY_SECONDS = 120      # a code still works this long after the last player drops out
APPROVAL_SECONDS = 300
KEY_HEADER = "X-Table-Key"
COOKIE = "tb"


def read_secret(name):
    if os.environ.get(name):
        return os.environ[name].strip()
    path = os.environ.get(name + "_FILE")
    if not path:
        return ""
    with open(path, encoding="utf-8") as fh:
        return fh.read().strip()


class Host:
    """Someone who entered a hosting password. ``rulesets`` is the ids it
    opens, or None for every rule set."""

    def __init__(self, rulesets):
        self.rulesets = rulesets

    @property
    def everything(self):
        return self.rulesets is None

    def may_use(self, ruleset):
        # A copy saved from a rule set belongs with it, so a copy of a
        # hidden one is hidden too.
        return ruleset is not None and (self.everything or ruleset.family in self.rulesets)


class Hosted:
    def __init__(self, key, site="", prefix="/table", data="", join_at="", https=True):
        if len(key) < 32:
            raise ValueError("RECURSOPOLY_LINK_KEY must be at least 32 characters")
        self.key, self.site = key, site.rstrip("/")
        self.prefix = "/" + prefix.strip("/")
        self.data, self.join_at, self.https = data, join_at, https
        self._signer = URLSafeTimedSerializer(key, salt="table-pass")
        self._lock = threading.Lock()
        self._used = {}  # pass nonce -> when it was used

    @classmethod
    def from_environment(cls):
        key = read_secret("RECURSOPOLY_LINK_KEY")
        if not key:
            return None
        return cls(key, os.environ.get("RECURSOPOLY_SITE", "http://127.0.0.1:8300"),
                   os.environ.get("RECURSOPOLY_PREFIX", "/table"),
                   os.environ.get("RECURSOPOLY_DATA", ""),
                   os.environ.get("RECURSOPOLY_JOIN_AT", ""),
                   os.environ.get("RECURSOPOLY_HTTP") != "1")

    # -- setting up --------------------------------------------------------

    def prepare_data(self, project_dir):
        """Copy the starting settings and rule sets into the data folder.
        Anything already there is left alone."""
        if not self.data:
            raise ValueError("RECURSOPOLY_DATA must name a folder")
        os.makedirs(os.path.join(self.data, "rulesets"), exist_ok=True)
        config = os.path.join(self.data, "config.txt")
        if not os.path.exists(config):
            shutil.copyfile(os.path.join(project_dir, "config.txt"), config)
        source = os.path.join(project_dir, "rulesets")
        for name in os.listdir(source):
            target = os.path.join(self.data, "rulesets", name)
            if name.endswith(".json") and not os.path.exists(target):
                shutil.copyfile(os.path.join(source, name), target)
        return config

    def _secret_key(self):
        """Signs the cookies. Kept, so a restart doesn't throw players out."""
        path = os.path.join(self.data, "cookie.key")
        try:
            with open(path, encoding="utf-8") as fh:
                return fh.read()
        except FileNotFoundError:
            value = secrets.token_urlsafe(48)
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
                fh.write(value)
            return value

    def attach(self, app):
        """Call after SocketIO is set up, so its traffic is guarded too."""
        app.config.update(
            SECRET_KEY=self._secret_key(), SESSION_COOKIE_NAME=COOKIE, SESSION_COOKIE_PATH=self.prefix,
            SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Strict", SESSION_COOKIE_SECURE=self.https,
            MAX_CONTENT_LENGTH=200_000)
        app.after_request(self._headers)
        app.wsgi_app = ProxyFix(self._gate(app, app.wsgi_app), x_for=1, x_proto=1)

    def _gate(self, app, inner):
        def guarded(environ, start_response):
            environ["SCRIPT_NAME"] = self.prefix
            req = Request(environ)
            if req.path == "/enter" or (req.path.startswith("/inside/") and self._key_ok(req)):
                return inner(environ, start_response)
            held = app.session_interface.open_session(app, app.request_class(environ))
            if not req.path.startswith("/inside/") and held and (held.get("host") or held.get("codes")):
                return inner(environ, start_response)
            return self._headers(not_found(), environ)(environ, start_response)
        return guarded

    def _key_ok(self, req):
        return hmac.compare_digest(req.headers.get(KEY_HEADER, "").encode(), self.key.encode())

    def _headers(self, response, environ=None):
        environ = environ or request.environ
        host = environ.get("HTTP_HOST", "")
        # Older Safari doesn't count a WebSocket as 'self'.
        sockets = f" wss://{host} ws://{host}" if all(c.isalnum() or c in ".-:" for c in host) else ""
        found = response.status_code != 404
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; img-src 'self' data:; "
            + (f"connect-src 'self'{sockets}; " if found else "")
            + f"frame-ancestors '{'self' if found else 'none'}'; base-uri 'none'; form-action 'self'")
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "same-origin"
        if environ.get("wsgi.url_scheme") == "https":
            response.headers["Strict-Transport-Security"] = "max-age=31536000"
        return response

    # -- passes and who is asking --------------------------------------------

    def open_pass(self, text):
        """What a pass says, or None. Each one works once."""
        try:
            data = self._signer.loads(text or "", max_age=PASS_SECONDS)
        except BadData:
            return None
        now = time.time()
        with self._lock:
            self._used = {n: t for n, t in self._used.items() if now - t < 2 * PASS_SECONDS}
            if not isinstance(data, dict) or data.get("n") in self._used:
                return None
            self._used[data.get("n")] = now
        return data

    def admit(self, data):
        """Swap an opened pass for this browser's cookie."""
        if data["as"] == "host":
            session["host"] = {"id": data["id"], "stamp": data["stamp"]}
        else:
            codes = [c for c in session.get("codes", []) if c != data["code"]]
            session["codes"] = (codes + [data["code"]])[-MAX_CODES:]

    def host(self):
        """The Host behind this request or socket, or None. Asks the website,
        so don't call it while holding the game lock."""
        held = session.get("host")
        if not held:
            return None
        ask = urllib.request.Request(f"{self.site}/inside/table", json.dumps(held).encode(), {
            "Content-Type": "application/json", KEY_HEADER: self.key})
        try:
            with urllib.request.urlopen(ask, timeout=5) as answer:
                return Host(json.load(answer)["rulesets"])
        except urllib.error.HTTPError as err:
            if err.code != 404:
                log.warning("Recursopoly could not check a host: HTTP %s", err.code)
        except (OSError, ValueError, KeyError) as err:
            log.warning("Recursopoly could not check a host: %s", err)
        return None

    @staticmethod
    def may_open(code):
        """Does this browser hold a place in this game?"""
        return code in session.get("codes", [])


def not_found():
    return Response("Not Found", 404, mimetype="text/plain")


def is_active(game, now=None):
    """Can people still join with this game's code? Only while someone is in
    it, so an unfinished game nobody is playing can't be stumbled into."""
    now = time.time() if now is None else now
    return game.status != "ended" and any(
        p.connected or (p.disconnected_since and now - p.disconnected_since < AWAY_SECONDS)
        for p in game.players if not p.left)


class WaitingRoom:
    """People asking to join games where the host lets each player in.
    Call its methods while holding the game lock."""

    def __init__(self):
        self._asking = {}    # code -> {sid: {"id", "name"}}
        self._approved = {}  # ticket -> (code, name, until)

    def ask(self, code, sid, name):
        self._asking.setdefault(code, {})[sid] = {"id": secrets.token_hex(6), "name": name}

    def forget(self, sid):
        """Returns the code of the game they were waiting for, if any."""
        for code, people in self._asking.items():
            if people.pop(sid, None):
                return code
        return None

    def names(self, code):
        return list(self._asking.get(code, {}).values())

    def answer(self, code, person_id, yes):
        """Returns (their socket, a ticket to come in with or None), or None
        if they have gone."""
        for sid, person in self._asking.get(code, {}).items():
            if person["id"] == person_id:
                del self._asking[code][sid]
                ticket = None
                if yes:
                    ticket = secrets.token_urlsafe(24)
                    self._approved[ticket] = (code, person["name"].lower(), time.time() + APPROVAL_SECONDS)
                return sid, ticket
        return None

    def use_ticket(self, ticket, code, name):
        now = time.time()
        self._approved = {t: a for t, a in self._approved.items() if a[2] > now}
        found = self._approved.get(ticket)
        if not found or found[:2] != (code, name.lower()):
            return False
        del self._approved[ticket]
        return True

    def close(self, code):
        self._asking.pop(code, None)
