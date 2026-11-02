import pytest


@pytest.fixture(autouse=True)
def _no_real_credentials(tmp_path, monkeypatch):
    """`margent login` saves under $XDG_CONFIG_HOME (else ~/.config): never the real one in tests."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.delenv("MARGENT_TOKEN", raising=False)
    monkeypatch.delenv("MARGENT_SERVER", raising=False)
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.delenv("SSH_TTY", raising=False)
