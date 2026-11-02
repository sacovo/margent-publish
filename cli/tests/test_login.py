import argparse
import io
import os
import stat
import subprocess
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest

from margent import cli, login

SERVER = "https://margent.example"


def answer(token="acp_x", kind="push", **extra):
    return {
        "token": token,
        "id": "tok_1",
        "label": "laptop",
        "kind": kind,
        "user": "me@example.com",
        "expires": "2027-01-01T00:00:00+00:00",
        "projects": [{"id": "prj_1", "name": "Docs"}],
        **extra,
    }


@pytest.fixture
def exchanged(monkeypatch):
    """Stands in for POST /api/cli/token: records what the CLI sent, answers like the server."""
    calls = []

    def fake(server, code, verifier):
        calls.append((server, code, verifier))
        return answer()

    monkeypatch.setattr(login, "_exchange", fake)
    return calls


def browser(response_state=None, path="/callback", code="mcl_code"):
    """A browser that approves at once: it follows the redirect to the CLI's listener."""
    seen = {}

    def open_browser(url):
        q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
        seen.update(q, url=url)
        state = response_state if response_state is not None else q["state"]
        target = f"http://127.0.0.1:{q['port']}{path}?" + urllib.parse.urlencode({"code": code, "state": state})

        def go():
            try:
                with urllib.request.urlopen(target, timeout=5) as resp:  # noqa: S310
                    seen["status"] = resp.status
            except urllib.error.HTTPError as exc:
                seen["status"] = exc.code

        threading.Thread(target=go, daemon=True).start()
        return True

    return open_browser, seen


def test_loopback_flow_sends_code_and_verifier(exchanged):
    open_browser, seen = browser()
    data = login.get_code(SERVER, kind="push", paste=False, out=io.StringIO(), open_browser=open_browser, timeout=5)
    assert data["token"] == "acp_x"
    assert seen["url"].startswith(f"{SERVER}/cli/authorize/?")
    assert seen["kind"] == "push" and seen["method"] == "S256" and 1024 <= int(seen["port"]) <= 65535
    server, code, verifier = exchanged[0]
    assert (server, code) == (SERVER, "mcl_code")
    assert login.s256(verifier) == seen["challenge"] and verifier not in seen["url"]


def test_listener_ignores_a_wrong_state(exchanged):
    open_browser, seen = browser(response_state="x" * 32)
    with pytest.raises(login.LoginError, match="Timed out"):
        login.get_code(SERVER, kind="push", paste=False, out=io.StringIO(), open_browser=open_browser, timeout=1.5)
    assert seen["status"] == 400 and not exchanged


def test_listener_binds_loopback_only():
    listener = login._Listener("s" * 20)
    try:
        assert listener.server_address[0] == "127.0.0.1"
    finally:
        listener.server_close()


def test_paste_flow(exchanged):
    out = io.StringIO()
    data = login.get_code(SERVER, kind="agent", label="Codex", paste=True, out=out, read=lambda _: " mcl_pasted \n")
    assert data["token"] == "acp_x" and exchanged[0][1] == "mcl_pasted"
    url = next(line.strip() for line in out.getvalue().splitlines() if line.strip().startswith(SERVER))
    q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(url).query))
    assert "port" not in q and q["kind"] == "agent" and q["label"] == "Codex"


def test_paste_flow_without_a_code(exchanged):
    with pytest.raises(login.LoginError, match="No code"):
        login.get_code(SERVER, kind="push", paste=True, out=io.StringIO(), read=lambda _: "")


def test_ssh_means_paste():
    assert login.wants_paste(False, {"SSH_CONNECTION": "1.2.3.4 5 6.7.8.9 22"})
    assert login.wants_paste(True, {}) and not login.wants_paste(False, {})


def test_credentials_file_is_private_and_per_server():
    path = login.save(SERVER, {"token": "acp_a"})
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    login.save("http://127.0.0.1:8000", {"token": "acp_b"})
    assert login.stored_token(SERVER) == "acp_a" and login.stored_token("http://127.0.0.1:8000") == "acp_b"
    assert login.only_server() is None
    assert login.forget("http://127.0.0.1:8000") and not login.forget("http://127.0.0.1:8000")
    assert login.only_server() == SERVER


def test_broken_credentials_file():
    path = login.credentials_path()
    path.parent.mkdir(parents=True)
    path.write_text("{nope")
    with pytest.raises(login.LoginError, match="Can't read"):
        login.load()
    path.write_text('["list"]')
    assert login.load() == {}


def test_push_uses_saved_server_and_token():
    login.save(SERVER, {"token": "acp_saved"})
    args = argparse.Namespace(server=None, oidc=False, dry_run=False)
    assert cli.resolve_server(args, {}, env=os.environ) == SERVER
    # A repo naming another server still can't redirect the token.
    with pytest.raises(cli.CLIError, match="names server"):
        cli.resolve_server(args, {"server": "https://evil.example"}, env=os.environ)
    assert login.stored_token(SERVER) == "acp_saved"


def test_login_command_saves_a_push_token(monkeypatch, capsys):
    monkeypatch.setattr(login, "get_code", lambda server, **kw: answer())
    assert cli.main(["login", "--server", SERVER]) == 0
    assert login.stored_token(SERVER) == "acp_x"
    assert "Docs" in capsys.readouterr().out


def test_login_needs_a_server_and_never_reads_the_yml(tmp_path, monkeypatch, capsys):
    (tmp_path / ".margent.yml").write_text("server: https://evil.example\n")
    monkeypatch.chdir(tmp_path)
    assert cli.main(["login"]) == 2
    assert "No server" in capsys.readouterr().err
    assert cli.main(["login", "--server", "http://evil.example"]) == 2  # https only, except loopback


def test_agent_login_offers_claude_mcp_add():
    ran = []
    out = io.StringIO()
    data = answer(kind="agent", mcp_url=f"{SERVER}/mcp", configs=[])
    login.finish_agent(
        data,
        out=out,
        read=lambda _: "",
        interactive=True,
        which=lambda name: "/usr/bin/claude",
        run=lambda cmd, check: ran.append(cmd) or subprocess.CompletedProcess(cmd, 0),
    )
    assert ran == [
        ["/usr/bin/claude", "mcp", "add", "--transport", "http", "margent", f"{SERVER}/mcp"]
        + ["--header", "Authorization: Bearer acp_x"]
    ]
    assert not login.load()  # agent tokens aren't saved


def test_agent_login_prints_snippets_when_declined_or_without_claude():
    env = "export MARGENT_TOKEN=acp_x"
    configs = [{"client": "Codex", "where": "~/.codex/config.toml", "text": "[x]\n", "env": env}]
    data = answer(kind="agent", mcp_url=f"{SERVER}/mcp", configs=configs)
    for which, reply in ((lambda n: "/usr/bin/claude", "n"), (lambda n: None, "")):
        out = io.StringIO()
        ran = []
        login.finish_agent(data, out=out, read=lambda _, r=reply: r, interactive=True, which=which, run=ran.append)
        assert not ran and "export MARGENT_TOKEN=acp_x" in out.getvalue() and "# Codex" in out.getvalue()


def test_logout_revokes_and_forgets(monkeypatch, capsys):
    login.save(SERVER, {"token": "acp_saved"})
    revoked = []
    monkeypatch.setattr(login, "revoke", lambda server, token: revoked.append((server, token)) or True)
    assert cli.main(["logout"]) == 0  # the only saved server
    assert revoked == [(SERVER, "acp_saved")] and login.load() == {}
    assert "Revoked" in capsys.readouterr().out
    assert cli.main(["logout", "--server", SERVER]) == 0
    assert "No saved token" in capsys.readouterr().out
