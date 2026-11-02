"""margent login / logout: a token through the browser (server PLAN §4, "Browser login").

Authorization code with PKCE (RFC 8252). The CLI listens on 127.0.0.1, opens the consent
page, and gets the code on /callback; on SSH or with --no-browser the page shows the code to
paste. Only this process holds the verifier, so the code is useless to anyone else.

Push tokens are saved per server in credentials.json (mode 0600) under $XDG_CONFIG_HOME/margent,
where `margent push` finds them when MARGENT_TOKEN is unset. Agent tokens aren't saved: they go
to the agent (`claude mcp add`, after asking) or are printed as the tokens page shows them.
"""

import base64
import hashlib
import html
import http.server
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

from . import net

LOGIN_TIMEOUT = 300
PUSH, AGENT = "push", "agent"


class LoginError(Exception):
    pass


# --- credentials file -------------------------------------------------------------


def credentials_path(env=os.environ) -> Path:
    base = env.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "margent" / "credentials.json"


def load(env=os.environ) -> dict:
    path = credentials_path(env)
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        raise LoginError(f"Can't read {path}: {exc}") from exc
    servers = data.get("servers") if isinstance(data, dict) else None
    return servers if isinstance(servers, dict) else {}


def _write(servers: dict, env=os.environ) -> Path:
    path = credentials_path(env)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    # Created 0600, never world-readable for a moment; replaced atomically.
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump({"servers": servers}, f, indent=2)
        f.write("\n")
    os.replace(tmp, path)
    return path


def save(server: str, entry: dict, env=os.environ) -> Path:
    servers = load(env)
    servers[server] = entry
    return _write(servers, env)


def forget(server: str, env=os.environ) -> bool:
    servers = load(env)
    if servers.pop(server, None) is None:
        return False
    _write(servers, env)
    return True


def stored_token(server: str, env=os.environ) -> str:
    entry = load(env).get(server)
    token = entry.get("token") if isinstance(entry, dict) else None
    return token if isinstance(token, str) else ""


def only_server(env=os.environ) -> str | None:
    """The one server `margent login` saved a token for, if there is exactly one."""
    servers = load(env)
    return next(iter(servers)) if len(servers) == 1 else None


# --- the flow ---------------------------------------------------------------------


def s256(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


def authorize_url(server: str, *, kind: str, challenge: str, state: str, port: int | None, label: str) -> str:
    q = {"kind": kind, "challenge": challenge, "method": "S256", "state": state, "client": socket.gethostname()}
    if port is not None:
        q["port"] = str(port)
    if label:
        q["label"] = label
    return f"{server}/cli/authorize/?{urllib.parse.urlencode(q)}"


_DONE_PAGE = (
    "<!doctype html><meta charset=utf-8><title>margent login</title>"
    "<body style='font:16px system-ui;margin:3rem auto;max-width:32rem'><p>{}</p>"
)


class _Listener(http.server.HTTPServer):
    def __init__(self, state: str):
        super().__init__(("127.0.0.1", 0), _Callback)
        self.state = state
        self.code: str | None = None
        self.done = threading.Event()


class _Callback(http.server.BaseHTTPRequestHandler):
    server: _Listener

    def do_GET(self):  # noqa: N802 -- http.server's name
        url = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(url.query)
        state, code = (q.get("state") or [""])[0], (q.get("code") or [""])[0]
        # A request without our state is someone else's (a stray tab, a local page): ignore it.
        if url.path != "/callback" or not code or not secrets.compare_digest(state, self.server.state):
            self._reply(400, "This isn’t the sign-in this terminal is waiting for.")
            return
        self.server.code = code
        self._reply(200, "Signed in. You can close this tab and go back to the terminal.")
        self.server.done.set()

    def _reply(self, status: int, text: str):
        body = _DONE_PAGE.format(html.escape(text)).encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # no request log in the terminal
        pass


def _exchange(server: str, code: str, verifier: str) -> dict:
    req = urllib.request.Request(  # noqa: S310 -- scheme checked by check_server
        f"{server}/api/cli/token",
        data=json.dumps({"code": code, "verifier": verifier}).encode(),
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        with net.opener.open(req, timeout=60) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        try:
            error = json.load(exc).get("error")
        except ValueError:
            error = exc.reason
        raise LoginError(f"The server refused the sign-in ({exc.code}): {error}") from exc


def wants_paste(no_browser: bool, env=os.environ) -> bool:
    """Over SSH the browser runs on another machine and can't reach this loopback."""
    return no_browser or bool(env.get("SSH_CONNECTION") or env.get("SSH_TTY"))


def get_code(
    server: str,
    *,
    kind: str,
    label: str = "",
    paste: bool,
    out=None,
    read=input,
    open_browser=webbrowser.open,
    timeout: float = LOGIN_TIMEOUT,
) -> dict:
    """Run the browser flow and return the server's token response."""
    out = out or sys.stdout
    verifier = secrets.token_urlsafe(64)
    state = secrets.token_urlsafe(24)
    challenge = s256(verifier)
    if paste:
        url = authorize_url(server, kind=kind, challenge=challenge, state=state, port=None, label=label)
        print(f"Open this link in a browser where you are signed in:\n\n  {url}\n", file=out)
        code = read("Then paste the code it shows: ").strip()
        if not code:
            raise LoginError("No code entered.")
        return _exchange(server, code, verifier)

    listener = _Listener(state)
    try:
        url = authorize_url(server, kind=kind, challenge=challenge, state=state, port=listener.server_port, label=label)
        thread = threading.Thread(target=listener.serve_forever, kwargs={"poll_interval": 0.2}, daemon=True)
        thread.start()
        print(f"Opening the browser to sign in. If it doesn't open, visit:\n\n  {url}\n", file=out)
        try:
            open_browser(url)
        except webbrowser.Error:
            pass
        print("Waiting for you to allow it in the browser... (on another machine? rerun with --no-browser)", file=out)
        deadline = time.monotonic() + timeout
        while not listener.done.wait(0.5):
            if time.monotonic() >= deadline:
                raise LoginError("Timed out waiting for the browser. Run margent login again.")
    finally:
        listener.shutdown()
        listener.server_close()
    return _exchange(server, listener.code, verifier)


# --- after the exchange -------------------------------------------------------------


def _projects(data: dict) -> str:
    names = [p.get("name", "?") for p in data.get("projects", []) if isinstance(p, dict)]
    return ", ".join(names) or "no projects"


def finish_push(server: str, data: dict, out=None, env=os.environ) -> None:
    out = out or sys.stdout
    entry = {k: data.get(k) for k in ("token", "id", "label", "user", "expires", "projects")}
    path = save(server, entry, env)
    print(f"Signed in as {data.get('user')}: push token “{data.get('label')}” for {_projects(data)}.", file=out)
    print(f"Saved to {path}. margent push uses it when MARGENT_TOKEN is unset.", file=out)
    if env.get("MARGENT_TOKEN"):
        print("Note: MARGENT_TOKEN is set in this shell and takes precedence over the saved token.", file=out)


def finish_agent(data: dict, *, out=None, read=input, interactive=None, run=subprocess.run, which=shutil.which):
    out = out or sys.stdout
    interactive = sys.stdin.isatty() if interactive is None else interactive
    token, mcp_url = data["token"], data.get("mcp_url", "")
    print(f"Signed in as {data.get('user')}: agent token “{data.get('label')}” for {_projects(data)}.", file=out)
    claude = which("claude")
    if claude and interactive and mcp_url.startswith(("https://", "http://127.0.0.1", "http://localhost")):
        answer = read("Add it to Claude Code now with `claude mcp add`? [Y/n] ").strip().lower()
        if answer in ("", "y", "yes"):
            cmd = [claude, "mcp", "add", "--transport", "http", "margent", mcp_url]
            result = run([*cmd, "--header", f"Authorization: Bearer {token}"], check=False)
            if result.returncode == 0:
                print("Added the margent MCP server to Claude Code.", file=out)
                return
            print("claude mcp add failed; set it up by hand:", file=out)
    print("\nThe token is shown only now. Add it to your agent:\n", file=out)
    for c in data.get("configs", []):
        where = "in a terminal" if c.get("where") == "terminal" else c.get("where")
        print(f"# {c.get('client')} ({where})", file=out)
        print(c.get("text", "").rstrip("\n"), file=out)
        if c.get("env"):
            print(f"# and where the agent runs:\n{c['env']}", file=out)
        print(file=out)


def revoke(server: str, token: str) -> bool:
    """Revoke the token on the server; False when it was already unknown, revoked or expired."""
    req = urllib.request.Request(  # noqa: S310 -- scheme checked by check_server
        f"{server}/api/cli/revoke", data=b"", method="POST", headers={"Authorization": f"Bearer {token}"}
    )
    try:
        with net.opener.open(req, timeout=60):
            return True
    except urllib.error.HTTPError as exc:
        if exc.code == 401:
            return False
        raise
