from pathlib import Path

from ledgerlens.config import PROJECT_ROOT, settings


def test_default_raw_dir_is_in_the_project_wherever_we_run(monkeypatch, tmp_path):
    monkeypatch.delenv("RAW_DIR", raising=False)
    monkeypatch.chdir(tmp_path)
    assert settings.raw_dir == PROJECT_ROOT / "data" / "raw"
    assert (PROJECT_ROOT / "pyproject.toml").is_file()


def test_relative_raw_dir_is_relative_to_the_project(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    for value in ("./data/raw", "data/raw"):
        monkeypatch.setenv("RAW_DIR", value)
        assert settings.raw_dir == PROJECT_ROOT / "data" / "raw"
    monkeypatch.setenv("RAW_DIR", "../elsewhere")
    assert settings.raw_dir.resolve() == (PROJECT_ROOT.parent / "elsewhere").resolve()


def test_absolute_raw_dir_is_kept(monkeypatch, tmp_path):
    monkeypatch.setenv("RAW_DIR", str(tmp_path))
    assert settings.raw_dir == Path(tmp_path)
