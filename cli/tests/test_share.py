"""Tests for Milestone 1D CLI features: git-less push, single-file push, and margent share."""

import io
import json
import tarfile

from margent import cli


def test_gitless_single_file_push_without_yml(tmp_path, monkeypatch, capsys):
    doc = tmp_path / "report.html"
    doc.write_text("<h1>Hello</h1>")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MARGENT_SERVER", "https://margent.example")
    monkeypatch.setenv("MARGENT_TOKEN", "acp_testtoken")

    captured = {}

    def fake_upload(server, token, body, headers):
        captured["server"] = server
        captured["headers"] = headers
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tar:
            captured["names"] = tar.getnames()
            captured["config"] = tar.extractfile(".margent/config.yml").read().decode()
        return 202, {"build": "bld_1", "status": "processing"}

    monkeypatch.setattr(cli, "upload", fake_upload)
    monkeypatch.setattr(cli.limits, "fetch", lambda _s: (cli.limits.DEFAULTS, "default"))
    monkeypatch.setattr(
        cli,
        "wait",
        lambda *_a, **_kw: (200, {"build": "bld_1", "status": "ready", "accepted": 1, "projects": ["prj_1"]}),
    )

    code = cli.main(["push", str(doc), "--project", "prj_1"])
    assert code == 0
    assert captured["server"] == "https://margent.example"
    assert captured["headers"]["X-Margent-Branch"] == "main"
    assert captured["headers"]["X-Margent-Repo"] == ""
    assert captured["headers"]["X-Margent-Dirty"] == "1"
    assert "report.html" in captured["names"]
    assert "prj_1" in captured["config"]


def test_margent_share_creates_project_and_uploads(tmp_path, monkeypatch, capsys):
    doc = tmp_path / "slides.html"
    doc.write_text("<h1>Deck</h1>")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("MARGENT_SERVER", "https://margent.example")
    monkeypatch.setenv("MARGENT_TOKEN", "acp_testtoken")

    calls = []

    def fake_call(url, token, body=None, headers=None):
        calls.append((url, body, headers))
        if url.endswith("/api/orgs/acme/projects"):
            return 201, {
                "project_id": "prj_abc",
                "org_slug": "acme",
                "slug": "slides",
                "name": "slides",
                "url": "https://margent.example/o/acme/p/slides/",
            }
        raise AssertionError(f"Unexpected call: {url}")

    def fake_upload(server, token, body, headers):
        with tarfile.open(fileobj=io.BytesIO(body), mode="r:gz") as tar:
            assert "slides.html" in tar.getnames()
            assert "prj_abc" in tar.extractfile(".margent/config.yml").read().decode()
        return 202, {"build": "bld_9", "status": "processing"}

    monkeypatch.setattr(cli, "_call", fake_call)
    monkeypatch.setattr(cli, "upload", fake_upload)
    monkeypatch.setattr(
        cli,
        "wait",
        lambda *_a, **_kw: (200, {"build": "bld_9", "status": "ready", "accepted": 1, "projects": ["prj_abc"]}),
    )

    code = cli.main(["share", str(doc), "--org", "acme", "--json"])
    assert code == 0
    out = json.loads(capsys.readouterr().out)
    assert out["project_id"] == "prj_abc"
    assert out["url"] == "https://margent.example/o/acme/p/slides/"
    assert json.loads(calls[0][1].decode()) == {"name": "slides"}
