import os

from cli import main
def test_cli_loads_adjacent_env_without_interpolation(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text("{}")
    (tmp_path / ".env").write_text("GAME_AGENT_TEST_KEY=literal-${OTHER_VALUE}\n")
    monkeypatch.delenv("GAME_AGENT_TEST_KEY", raising=False)
    monkeypatch.setenv("OTHER_VALUE", "expanded")
    def check(_):
        assert os.environ["GAME_AGENT_TEST_KEY"] == "literal-${OTHER_VALUE}"
        return 0
    monkeypatch.setattr(main, "doctor", check)
    assert main.main(["--config", str(config), "doctor"]) == 0


def test_existing_environment_takes_precedence(tmp_path, monkeypatch):
    config = tmp_path / "config.yaml"
    config.write_text("{}")
    (tmp_path / ".env").write_text("GAME_AGENT_TEST_KEY=file-value\n")
    monkeypatch.setenv("GAME_AGENT_TEST_KEY", "process-value")
    def check(_):
        assert os.environ["GAME_AGENT_TEST_KEY"] == "process-value"
        return 0
    monkeypatch.setattr(main, "doctor", check)
    assert main.main(["--config", str(config), "doctor"]) == 0
