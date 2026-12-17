import importlib


def test_env_files_load_with_precedence(tmp_path, monkeypatch):
    from keel_finance import config

    first, second = tmp_path / "a.env", tmp_path / "b.env"
    first.write_text("FG_TEST_A=from_first\nFG_TEST_B=from_first\n")
    second.write_text("FG_TEST_B=from_second\nFG_TEST_C=from_second\n")
    for k in ("FG_TEST_A", "FG_TEST_B", "FG_TEST_C"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("FG_TEST_A", "from_shell")
    monkeypatch.setattr(config, "ENV_FILES", [first, second, tmp_path / "missing.env"])

    assert config.load_env_files() == [first, second]
    import os
    assert os.environ["FG_TEST_A"] == "from_shell"     # shell beats files
    assert os.environ["FG_TEST_B"] == "from_first"     # earlier file beats later
    assert os.environ["FG_TEST_C"] == "from_second"
    for k in ("FG_TEST_B", "FG_TEST_C"):
        monkeypatch.delenv(k)
