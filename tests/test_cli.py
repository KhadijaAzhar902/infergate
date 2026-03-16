import json
from pathlib import Path

import pytest

from infergate.cli import main
from infergate.config import load_config

EXAMPLE = Path(__file__).resolve().parent.parent / "infergate.example.toml"


def test_example_config_is_valid_and_covers_every_strategy():
    cfg = load_config(EXAMPLE)
    assert {m.strategy for m in cfg.models} == {
        "priority",
        "least_latency",
        "lowest_cost",
        "weighted",
    }


def test_validate_command(capsys, tmp_path):
    assert main(["validate", str(EXAMPLE)]) == 0
    assert "smart: priority" in capsys.readouterr().out
    bad = tmp_path / "bad.toml"
    bad.write_text('[[models]]\nalias="x"\ntargets=[{provider="nope", model="m"}]')
    assert main(["validate", str(bad)]) == 2
    assert "unknown provider" in capsys.readouterr().err
    assert main(["validate", str(tmp_path / "missing.toml")]) == 2


def test_keys_commands(capsys, monkeypatch, tmp_path):
    monkeypatch.setenv("INFERGATE_DATABASE_URL", f"sqlite:///{tmp_path / 'k.db'}")
    assert (
        main(
            ["keys", "create", "--name", "ci", "--rpm", "5", "--budget", "2.5", "--models", "smart"]
        )
        == 0
    )
    out = capsys.readouterr().out
    secret = json.loads(out)["key"]
    assert secret.startswith("ig_")
    assert main(["keys", "list"]) == 0
    listing = capsys.readouterr().out
    assert (
        "ci" in listing and "active" in listing and "ig_" not in listing.replace("ig_", "", 0)[40:]
    )
    assert main(["keys", "revoke", "1"]) == 0
    assert main(["keys", "list"]) == 0 and "revoked" in capsys.readouterr().out
    assert main(["keys", "revoke", "99"]) == 2
    assert main(["keys", "create", "--name", " "]) == 2


@pytest.mark.parametrize("argv", [[], ["keys"], ["bogus"]])
def test_bad_usage_exits(argv):
    with pytest.raises(SystemExit):
        main(argv)
