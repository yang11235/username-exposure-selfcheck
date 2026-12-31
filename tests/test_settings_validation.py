"""Settings type-checking tests.

The type table is derived from Settings' annotations and DEFAULT_SETTINGS, so
these tests pin that the check actually fires without any bundled settings
file (the old resources/settings.json was removed from the fork, and reading
it silently disabled the whole check).
"""

import json

import pytest

from maigret.settings import BUNDLED_OPTION_TYPES, DEFAULT_SETTINGS, Settings


def write_settings(tmp_path, data):
    path = tmp_path / "settings.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_type_table_covers_annotated_and_default_options():
    for key in DEFAULT_SETTINGS:
        assert key in BUNDLED_OPTION_TYPES, key

    # Options whose default is null still get a type from the annotation.
    assert BUNDLED_OPTION_TYPES["cookie_jar_file"] == "string"
    assert BUNDLED_OPTION_TYPES["proxy_url"] == "string"
    assert BUNDLED_OPTION_TYPES["timeout"] == "number"
    assert BUNDLED_OPTION_TYPES["recursive_search"] == "boolean"
    assert BUNDLED_OPTION_TYPES["ignore_ids_list"] == "list"
    assert BUNDLED_OPTION_TYPES["cloudflare_bypass"] == "object"
    assert BUNDLED_OPTION_TYPES["openai_api_base_url"] == "string"


def test_number_option_rejects_unreadable_string(tmp_path):
    settings = Settings()
    path = write_settings(tmp_path, {"timeout": "abc"})

    was_inited, err = settings.load([path])

    assert was_inited is False
    assert isinstance(err, ValueError)
    assert "timeout" in str(err)
    assert settings.timeout == DEFAULT_SETTINGS["timeout"]


def test_number_option_accepts_numeric_string(tmp_path):
    settings = Settings()
    path = write_settings(tmp_path, {"timeout": "60"})

    was_inited, _ = settings.load([path])

    assert was_inited is True
    assert settings.timeout == "60"


def test_string_option_rejects_number(tmp_path):
    settings = Settings()
    path = write_settings(tmp_path, {"reports_path": 42})

    was_inited, err = settings.load([path])

    assert was_inited is False
    assert isinstance(err, ValueError)
    assert "reports_path" in str(err)


def test_list_option_rejects_scalar(tmp_path):
    settings = Settings()
    path = write_settings(tmp_path, {"ignore_ids_list": 5})

    was_inited, err = settings.load([path])

    assert was_inited is False
    assert isinstance(err, ValueError)


def test_bool_written_as_string_warns_but_applies(tmp_path, capsys):
    settings = Settings()
    path = write_settings(tmp_path, {"recursive_search": "true"})

    was_inited, _ = settings.load([path])

    assert was_inited is True
    assert settings.recursive_search == "true"
    assert "recursive_search" in capsys.readouterr().err


def test_bool_written_as_int_is_accepted_without_warning(tmp_path, capsys):
    settings = Settings()
    path = write_settings(tmp_path, {"recursive_search": 1})

    settings.load([path])

    assert capsys.readouterr().err == ""


def test_false_disables_string_option_without_error(tmp_path, capsys):
    settings = Settings()
    path = write_settings(tmp_path, {"proxy_url": False})

    was_inited, err = settings.load([path])

    assert err is not None and not isinstance(err, Exception)
    assert was_inited is True
    assert settings.proxy_url is False


def test_null_is_allowed_for_every_option(tmp_path):
    settings = Settings()
    path = write_settings(tmp_path, {"timeout": None, "ignore_ids_list": None})

    _, err = settings.load([path])

    assert not isinstance(err, Exception)


def test_non_object_json_is_rejected(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text("[1, 2, 3]", encoding="utf-8")

    settings = Settings()
    was_inited, err = settings.load([str(path)])

    assert was_inited is False
    assert isinstance(err, ValueError)
    assert "JSON object" in str(err)


def test_unknown_option_is_taken_as_given(tmp_path):
    settings = Settings()
    path = write_settings(tmp_path, {"some_future_option": {"a": 1}})

    was_inited, _ = settings.load([path])

    assert was_inited is True
    assert settings.some_future_option == {"a": 1}


def test_openai_api_base_url_type_is_checked(tmp_path):
    settings = Settings()
    path = write_settings(tmp_path, {"openai_api_base_url": 123})

    was_inited, err = settings.load([path])

    assert was_inited is False
    assert isinstance(err, ValueError)


def test_missing_files_keep_defaults(tmp_path):
    settings = Settings()
    was_inited, msg = settings.load([str(tmp_path / "absent.json")])

    assert was_inited is False
    assert isinstance(msg, str)
    assert settings.timeout == DEFAULT_SETTINGS["timeout"]


def test_default_settings_match_annotations():
    annotations = Settings.__annotations__
    for key in DEFAULT_SETTINGS:
        assert key in annotations, f"{key} missing from Settings annotations"
