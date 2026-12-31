"""主页锚点解析（maigret.web.url_anchor）测试。"""

from maigret.web import url_anchor


def test_falls_back_to_bundled_db_when_user_db_missing(tmp_path, monkeypatch):
    """全新部署没有 ~/.maigret/data.json 时，仍要用随包内置库解析。"""
    monkeypatch.setattr(url_anchor, "_cache", {"path": None, "mtime": None, "sites": {}})
    monkeypatch.setattr(url_anchor, "_default_db_path", lambda: url_anchor._BUNDLED_DB_PATH)

    sites = url_anchor.load_sites()

    assert sites, "bundled data.json must be readable"
    assert url_anchor._BUNDLED_DB_PATH.exists()


def test_resolve_github_profile_from_bundled_db(tmp_path, monkeypatch):
    db = tmp_path / "data.json"
    db.write_text(
        '{"sites": {"GitHub": {"url": "https://github.com/{username}",'
        ' "urlMain": "https://github.com/", "regexCheck": "^[A-Za-z0-9-]+$"}}}',
        encoding="utf-8",
    )
    monkeypatch.setattr(url_anchor, "_cache", {"path": None, "mtime": None, "sites": {}})

    assert url_anchor.resolve("https://github.com/soxoj", db_path=db) == ("GitHub", "soxoj")


def test_explicit_db_path_is_used(tmp_path):
    db = tmp_path / "custom.json"
    db.write_text(
        '{"sites": {"Example": {"url": "https://example.cn/u/{username}",'
        ' "urlMain": "https://example.cn/"}}}',
        encoding="utf-8",
    )

    assert url_anchor.resolve("https://example.cn/u/alice", db_path=db) == ("Example", "alice")
