import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def isolate_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    monkeypatch.setenv("HSN_DATOS", str(tmp_path / "data"))
    monkeypatch.setenv("HSN_ESTADO", str(tmp_path / "state"))
    monkeypatch.delenv("HSN_OWNER_CHAT", raising=False)


def test_catalogue_and_bot_regressions(tmp_path):
    result = subprocess.run(
        [sys.executable, ROOT / "pruebas.py"],
        env={**os.environ, "HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "config")},
        cwd=ROOT, timeout=90, capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "TODO OK" in result.stdout


def test_failed_capture_says_why_and_not_only_traceback(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "data/precios.sqlite").write_text("not a database " * 100)
    result = subprocess.run(["bash", ROOT / "avisar.sh"], env={**os.environ, "HSN_PYTHON": sys.executable}, cwd=ROOT, timeout=30, capture_output=True, text=True)
    assert result.returncode and "DatabaseError" in result.stderr and "Traceback" not in result.stderr, result.stderr


def test_settings_are_external_and_environment_wins(monkeypatch, tmp_path):
    import comun

    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    config = tmp_path / "hsn-precios" / "config.toml"
    config.parent.mkdir()
    config.write_text('HSN_OWNER_CHAT = "101"\nHSN_CDP_PORT = "9333"\n')
    monkeypatch.delenv("HSN_OWNER_CHAT", raising=False)
    monkeypatch.setattr(comun, "CONFIG", comun.settings())
    assert comun.setting("HSN_OWNER_CHAT") == "101"
    monkeypatch.setenv("HSN_OWNER_CHAT", "102")
    assert comun.setting("HSN_OWNER_CHAT") == "102"


@pytest.mark.parametrize("configured", [None, 101])
def test_purchase_history_is_private(monkeypatch, configured):
    import bot

    def unexpected_db_access():
        pytest.fail("A non-owner purchase lookup opened the bot database")

    monkeypatch.setattr(bot, "OWNER_CHAT", configured)
    monkeypatch.setattr(bot, "subs_db", unexpected_db_access)
    assert bot.purchases(102, "DEMO") == []
    assert bot.purchases(-101, "DEMO") == []


@pytest.mark.parametrize("script", ["motor.py", "bot.py", "compras.py", "respaldo.py"])
def test_help_needs_neither_database_nor_credentials(script, tmp_path):
    env = {**os.environ, "HOME": str(tmp_path), "XDG_CONFIG_HOME": str(tmp_path / "config"),
           "HSN_DATOS": str(tmp_path / "data"), "HSN_ESTADO": str(tmp_path / "state")}
    env.pop("HSN_BOT_TOKEN", None)
    result = subprocess.run([sys.executable, ROOT / script, "--help"], env=env, timeout=15,
                            check=True, text=True, capture_output=True)
    assert result.stdout.startswith("usage:")
    assert not (tmp_path / "data").exists() and not (tmp_path / "state").exists()


def test_equals_form_remains_a_local_replay(monkeypatch):
    import motor

    calls = []
    monkeypatch.setattr(sys, "argv", ["hsn-precios", "--desde-fichero=example.json", "--fecha=2026-01-01"])
    monkeypatch.setattr(motor, "main", lambda args: calls.append(args) or 0)
    assert motor.cli() == 0
    assert calls == [["--desde-fichero", "example.json", "--fecha", "2026-01-01"]]


def test_purchase_session_check_keeps_one_renewal_path(monkeypatch, capsys):
    import compras

    observed = []

    def history(auto_login):
        observed.append(auto_login)
        return {"temporary-tab"}, {}

    monkeypatch.setattr(sys, "argv", ["hsn-compras", "--check"])
    monkeypatch.setattr(compras, "open_history", history)
    monkeypatch.setattr(compras, "close_tabs", observed.append)
    monkeypatch.setattr(compras, "ab", lambda *args, **kwargs: observed.append(args))
    assert compras.cli() == 0
    assert observed == [True, {"temporary-tab"}, ("close",)]
    assert capsys.readouterr().out == "HSN session ok\n"


def test_default_directories_follow_xdg(tmp_path):
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"), "XDG_DATA_HOME": str(tmp_path / "d"), "XDG_STATE_HOME": str(tmp_path / "s")}
    code = "import comun; print(comun.RAIZ_DATOS, comun.RAIZ_ESTADO)"
    result = subprocess.run([sys.executable, "-c", code], env=env, cwd=ROOT, capture_output=True, text=True)
    assert result.stdout.split() == [str(tmp_path / "d" / "hsn-precios"), str(tmp_path / "s" / "hsn-precios")], result.stderr


def test_a_failed_copy_leaves_its_reason_on_stderr(tmp_path):
    stub = tmp_path / "python"  # the capture works, the copy fails and says why
    stub.write_text('#!/bin/sh\ncase "$*" in *respaldo.py) echo "/mnt/x is not a mounted filesystem" >&2; exit 1;; esac\n')
    stub.chmod(0o755)
    result = subprocess.run(["bash", ROOT / "avisar.sh"], env={**os.environ, "HSN_PYTHON": str(stub)}, cwd=ROOT, timeout=30, capture_output=True, text=True)
    assert result.returncode and "not a mounted filesystem" in result.stderr, result.stderr


def test_cancelling_the_target_menu_says_the_target_stays(monkeypatch):
    import bot

    said = []
    monkeypatch.setattr(bot, "send", lambda token, chat, chat_type, text, *a, **k: said.append(text))
    monkeypatch.setattr(bot, "api", lambda *a, **k: {})
    monkeypatch.setattr(bot, "pace", lambda *a: None)
    with bot.subs_db() as s:
        s.execute("INSERT OR REPLACE INTO objetivos (chat, sku, centimos) VALUES (5, 'ABC', 2000)")
    press = {"id": "1", "data": "x|ABC", "message": {"message_id": 7, "chat": {"id": 5, "type": "private"}}}
    bot.handle_callback("token", press)
    with bot.subs_db() as s:
        assert s.execute("SELECT centimos FROM objetivos WHERE chat=5").fetchone()[0] == 2000
    assert said and "Se queda tu aviso de 20" in said[-1], said
