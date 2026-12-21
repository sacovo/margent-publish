"""Tests for Milestone 2B CLI: margent template push."""

import base64
import json

from margent import cli


def test_template_push_sends_metadata_and_assets(tmp_path, monkeypatch, capsys):
    tpl = tmp_path / "brand"
    tpl.mkdir()
    (tpl / "template.yml").write_text("slug: brand-deck\nname: Brand Deck\nkind: marp\n")
    (tpl / "theme.css").write_text("/* @theme brand-deck */\nsection { color: #111; }\n")
    (tpl / "starter.md").write_text("---\nmarp: true\ntheme: brand-deck\n---\n# Hi\n")
    (tpl / "GUIDE.md").write_text("Use lead class for title slides.")
    assets = tpl / "assets"
    assets.mkdir()
    (assets / "logo.png").write_bytes(b"pngbytes")

    monkeypatch.setenv("MARGENT_SERVER", "https://margent.example")
    monkeypatch.setenv("MARGENT_TOKEN", "acp_admin")

    sent = {}

    def fake_call(url, token, body=None, headers=None):
        sent["url"] = url
        sent["payload"] = json.loads(body.decode("utf-8"))
        return 201, {
            "slug": "brand-deck",
            "name": "Brand Deck",
            "kind": "marp",
            "created": True,
            "assets": ["logo.png"],
        }

    monkeypatch.setattr(cli, "_call", fake_call)
    code = cli.main(["template", "push", str(tpl), "--org", "acme", "--json"])
    assert code == 0
    assert sent["url"] == "https://margent.example/api/orgs/acme/templates"
    assert sent["payload"]["slug"] == "brand-deck"
    assert sent["payload"]["guide"] == "Use lead class for title slides."
    assert sent["payload"]["assets"] == [
        {"filename": "logo.png", "content_b64": base64.b64encode(b"pngbytes").decode("ascii")}
    ]
    out = json.loads(capsys.readouterr().out)
    assert out["created"] is True


def test_template_push_rejects_symlink_asset(tmp_path, monkeypatch):
    tpl = tmp_path / "bad"
    tpl.mkdir()
    (tpl / "template.yml").write_text("slug: bad\nname: Bad\nkind: marp\n")
    assets = tpl / "assets"
    assets.mkdir()
    (assets / "link.png").symlink_to("/etc/passwd")

    monkeypatch.setenv("MARGENT_SERVER", "https://margent.example")
    monkeypatch.setenv("MARGENT_TOKEN", "acp_admin")
    code = cli.main(["template", "push", str(tpl), "--org", "acme"])
    assert code == 2
