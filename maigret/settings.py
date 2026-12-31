import os
import os.path as path
import json
import sys
import typing
from typing import Any, Dict, List, Optional

SETTINGS_FILES_PATHS = [
    # System-wide policy. Lets an administrator or a distribution package
    # configure Maigret without editing inside the installed package, whose
    # directory is read-only on a system-wide install anyway.
    '/etc/maigret/settings.json',
    path.expanduser('~/.maigret/settings.json'),
    path.join(os.getcwd(), 'settings.json'),
]

# 兜底默认值。
#
# 为什么需要这一层：`settings.json` 在 .gitignore 里（第 41 行），全新 clone
# 的仓库里根本没有这个文件，而 `Settings` 只有类级类型注解、没有实际默认值。
# 结果是 `python -m maigret --help` 在参数解析阶段就抛
# `AttributeError: 'Settings' object has no attribute 'timeout'` —— 用户还没
# 开始用就先看到一个 traceback。
#
# 本项目的分发形态是"源码自行部署"（不提供安装包），用户的第一条命令就是
# `python -m maigret`。它必须能跑起来。配置文件仍然优先：`load()` 会用文件
# 内容覆盖这里的任何键。
DEFAULT_SETTINGS = {
    # 下面这些数值不是拍脑袋定的：`tests/test_cli.py` 的 DEFAULT_ARGS 就是
    # 本项目对"没有配置文件时各参数默认值"的成文契约。原来的 settings.json
    # 不进版本库（.gitignore 第 41 行），导致这份契约失去了唯一的事实来源，
    # 只能由测试来锚定。改这里的任何数值前，先看 DEFAULT_ARGS 是否也跟着改。
    "retries_count": 0,
    # 必须是字面量 "resources/data.json"，不能换成绝对路径：
    # `db_updater.resolve_db_path()` 靠 `db_file_arg == "resources/data.json"`
    # 判断"这是默认库"，从而走自动更新 + `_best_local()` 的兜底解析。
    # 换成绝对路径会掉进"用户自定义库"分支，行为完全不同（不再自动更新）。
    "sites_db_path": "resources/data.json",
    "timeout": 30,
    "max_connections": 100,
    "recursive_search": True,
    "info_extracting": True,
    "cookie_jar_file": None,
    "ignore_ids_list": [],
    "reports_path": "reports",
    "proxy_url": None,
    "tor_proxy_url": "socks5://127.0.0.1:9050",
    "i2p_proxy_url": "http://127.0.0.1:4444",
    "domain_search": False,
    "scan_all_sites": False,
    "top_sites_count": 500,
    "scan_disabled_sites": False,
    "scan_sites_list": [],
    "self_check_enabled": False,
    "print_not_found": False,
    "print_check_errors": False,
    "colored_print": True,
    "show_progressbar": True,
    "report_sorting": "default",
    "json_report_type": "",
    "txt_report": False,
    "csv_report": False,
    "xmind_report": False,
    "pdf_report": False,
    "html_report": False,
    "graph_report": False,
    "neo4j_report": False,
    "md_report": False,
    "web_interface_port": 5000,
    "no_autoupdate": False,
    "db_update_meta_url": (
        "https://raw.githubusercontent.com/soxoj/maigret/main/"
        "maigret/resources/db_meta.json"
    ),
    "autoupdate_check_interval_hours": 24,
    "cloudflare_bypass": {},
    "openai_api_key": "",
    "openai_model": "gpt-5.4",
    "openai_api_base_url": "",
    "presence_strings": [],
    "supposed_usernames": [],
}


# How a value is described to the user when it has the wrong type. The option
# -> type table is derived from the Settings annotations and DEFAULT_SETTINGS
# below, so a new option is covered without editing a second list.
_TYPE_REQUIREMENTS = {
    'boolean': 'true or false',
    'number': 'a number',
    'string': 'a string',
    'list': 'a list',
    'object': 'a JSON object',
}


def _value_type(value: Any) -> Optional[str]:
    """The JSON type of a value, or None for null (which any option may hold)."""
    # bool is a subclass of int, so it has to be tested first.
    if isinstance(value, bool):
        return 'boolean'
    if isinstance(value, (int, float)):
        return 'number'
    if isinstance(value, str):
        return 'string'
    if isinstance(value, list):
        return 'list'
    if isinstance(value, dict):
        return 'object'
    return None


def _reads_as(value: Any, expected: str) -> bool:
    """Whether a value can be read as `expected`, not only whether it already is.

    A settings file that works today keeps working: a number may be written in
    quotes ("60") and a boolean as 0 or 1, the two spellings the loader has
    always accepted in practice. Only a value that cannot be read at all — a
    number option set to "abc" — is reported.
    """
    value_type = _value_type(value)
    if value_type == expected:
        return True
    if value is None and expected == 'string':
        # A string option may be set to null to unset it.
        return True
    if expected == 'number' and isinstance(value, str):
        text = value.strip()
        if not text:
            return False
        try:
            float(text)
        except ValueError:
            return False
        return True
    if expected == 'boolean' and isinstance(value, int) and not isinstance(value, bool):
        return value in (0, 1)
    return False


def _breaks_the_run(value: Any, expected: str) -> bool:
    """Whether a value makes Maigret fail where it did not fail before.

    A settings file that runs today has to keep running, so a value is only
    rejected when the option cannot be used at all: a number that is not a
    number, a path that is not a string, a mapping that is not an object.
    Everything else -- a boolean written as "true", a list option set to null --
    is passed through to the same code that handled it before this check
    existed, with a warning.
    """
    if value is None:
        # Every option may hold null: the code that reads it already does.
        return False

    if value is False and expected in ('string', 'object'):
        # `false` is how a file switches an option off, and every reader of a
        # string or object option tests it for truth before using it, so the
        # run is unaffected. A list option is different: iterating false
        # raises, which is why that one still stops.
        return False

    if expected == 'number':
        # bool is an int, and true/false have always worked as 1/0 here.
        if isinstance(value, (int, float)):
            return False
        if isinstance(value, str):
            try:
                float(value.strip())
            except ValueError:
                return True
            return False
        return True

    if expected == 'string':
        return not isinstance(value, str)

    if expected == 'boolean':
        # Anything is truthy or falsy, so a boolean option never breaks a run.
        return False

    if expected == 'list':
        return isinstance(value, (int, float, bool))

    if expected == 'object':
        return not isinstance(value, dict)

    return False


_ANNOTATION_TYPES = {
    bool: 'boolean',
    int: 'number',
    float: 'number',
    str: 'string',
    list: 'list',
    dict: 'object',
}


def _annotation_type(annotation: Any) -> Optional[str]:
    """Map a Settings annotation (int, List, dict, ...) to a JSON type."""
    if annotation in _ANNOTATION_TYPES:
        return _ANNOTATION_TYPES[annotation]
    origin = typing.get_origin(annotation)
    if origin in _ANNOTATION_TYPES:
        return _ANNOTATION_TYPES[origin]
    return None


def _read_bundled_types() -> Dict[str, str]:
    """Option name -> JSON type, taken from Settings itself.

    The class annotations say which options exist; DEFAULT_SETTINGS says what
    each one holds, including the null defaults (cookie_jar_file, proxy_url)
    whose type only the annotation carries. Deriving the table from them keeps
    the check in step with new options without a second list, and does not
    depend on a settings file being installed -- the old bundled
    resources/settings.json is no longer shipped, and reading it silently
    turned this whole check into a no-op.

    Read once at import, so the answer does not depend on anything a later
    caller patches.
    """
    types: Dict[str, str] = {}

    for key, value in DEFAULT_SETTINGS.items():
        value_type = _value_type(value)
        if value_type:
            types[key] = value_type

    for key, annotation in typing.get_type_hints(Settings).items():
        value_type = _annotation_type(annotation)
        if value_type:
            types.setdefault(key, value_type)

    return types


class Settings:
    # main maigret setting
    retries_count: int
    sites_db_path: str
    timeout: int
    max_connections: int
    recursive_search: bool
    info_extracting: bool
    cookie_jar_file: str
    ignore_ids_list: List
    reports_path: str
    proxy_url: str
    tor_proxy_url: str
    i2p_proxy_url: str
    domain_search: bool
    scan_all_sites: bool
    top_sites_count: int
    scan_disabled_sites: bool
    scan_sites_list: List
    self_check_enabled: bool
    print_not_found: bool
    print_check_errors: bool
    colored_print: bool
    show_progressbar: bool
    report_sorting: str
    json_report_type: str
    txt_report: bool
    csv_report: bool
    xmind_report: bool
    pdf_report: bool
    html_report: bool
    graph_report: bool
    neo4j_report: bool
    md_report: bool
    web_interface_port: int
    no_autoupdate: bool
    db_update_meta_url: str
    autoupdate_check_interval_hours: int
    cloudflare_bypass: dict
    openai_api_key: str
    openai_model: str
    openai_api_base_url: str

    # submit mode settings
    presence_strings: list
    supposed_usernames: list

    def __init__(self):
        # 先铺默认值，再由 load() 覆盖。这样"没有配置文件"是可用状态，
        # 而不是每个属性访问都可能 AttributeError。
        self.__dict__.update(DEFAULT_SETTINGS)

    def _describe(self, filename: str, key: str, value: Any, expected: str) -> str:
        return (
            f"Settings file '{filename}' sets '{key}' to "
            f"{json.dumps(value)}; {key} must be "
            f"{_TYPE_REQUIREMENTS[expected]}."
        )

    def _type_problem(self, filename: str, data: Dict[str, Any]) -> Optional[str]:
        """Describe the first value that breaks the run, or None when none does."""
        expected_types = BUNDLED_OPTION_TYPES

        for key, value in data.items():
            expected = expected_types.get(key)
            if expected is None:
                # Unknown option, or one whose bundled value is null: nothing
                # to compare against, so it is taken as given.
                continue

            if _breaks_the_run(value, expected):
                return self._describe(filename, key, value, expected)

        return None

    def _type_warnings(self, filename: str, data: Dict[str, Any]) -> List[str]:
        """Values that are unusual but usable, reported without stopping the run.

        They are applied as they always were; only the message is new.
        """
        expected_types = BUNDLED_OPTION_TYPES
        warnings: List[str] = []

        for key, value in data.items():
            expected = expected_types.get(key)
            if expected is None or _reads_as(value, expected):
                continue
            if _breaks_the_run(value, expected):
                # Already reported as the error that ends the run.
                continue
            warnings.append(self._describe(filename, key, value, expected))

        return warnings

    def load(self, paths=None):
        was_inited = False

        if not paths:
            paths = SETTINGS_FILES_PATHS

        for filename in paths:
            data = {}

            # Reading and parsing are reported separately: a file that cannot
            # be opened (permissions) or decoded is not broken JSON, and
            # saying so sends the user looking in the wrong place.
            # UnicodeDecodeError is a ValueError, so it is caught first.
            try:
                with open(filename, "r", encoding="utf-8-sig") as file:
                    data = json.load(file)
            except FileNotFoundError:
                # treat as a normal situation
                continue
            except UnicodeDecodeError as error:
                return False, ValueError(
                    f"Settings file '{filename}' is not valid UTF-8: {str(error)}."
                )
            except OSError as error:
                return False, ValueError(
                    f"Could not read settings file '{filename}': {str(error)}."
                )
            except ValueError as error:
                return False, ValueError(
                    f"Problem with parsing json contents of "
                    f"settings file '{filename}':  {str(error)}."
                )

            if not isinstance(data, dict):
                return False, ValueError(
                    f"Problem with parsing json contents of "
                    f"settings file '{filename}':  Settings must be a JSON object."
                )

            problem = self._type_problem(filename, data)
            if problem:
                return False, ValueError(problem)

            for warning in self._type_warnings(filename, data):
                # Printed rather than logged: the settings are read before the
                # log level is set, and a value that changes a run has to be
                # visible without --verbose.
                print(f"Warning: {warning}", file=sys.stderr)

            self.__dict__.update(data)
            if data:
                was_inited = True

        return (
            was_inited,
            f'None of the default settings files found: {", ".join(paths)}',
        )

    @property
    def json(self):
        return self.__dict__


# Derived after the class exists: the table is built from Settings' annotations.
BUNDLED_OPTION_TYPES: Dict[str, str] = _read_bundled_types()
