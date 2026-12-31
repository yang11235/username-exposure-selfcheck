"""契约测试：锁住 maigret/cn 依赖的上游接口。

同步上游后这些断言先失败，说明上游改了 cn 子包依赖的字段、枚举或调用点。
处理顺序见 docs/upstream-sync.md：先修 cn 适配层，再更新本测试。

不联网、不读大文件，只检查类/函数/源码结构，跑得快。
"""

import inspect
from pathlib import Path

from maigret.checking import process_site_result
from maigret.cn.hook import _maigret_to_raw
from maigret.cn.verdict import Status as CnStatus
from maigret.result import MaigretCheckResult, MaigretCheckStatus
from maigret.sites import MaigretDatabase, MaigretSite

ROOT = Path(__file__).resolve().parents[1]

# _maigret_to_raw 读取的全部属性；上游改名或删除任何一个都会让 cn 判定失配。
SITE_ATTRS_FOR_ADAPTER = (
    "url_probe",
    "url",
    "url_main",
    "check_type",
    "presense_strs",
    "absence_strs",
    "username_claimed",
    "username_unclaimed",
    "tags",
    "headers",
    "protection",
    "request_method",
    "request_payload",
    "type",
    "disabled",
)


def test_maigret_site_exposes_every_field_the_adapter_reads():
    for attr in SITE_ATTRS_FOR_ADAPTER:
        assert hasattr(MaigretSite, attr) or hasattr(MaigretSite("x", {}), attr), attr


def test_adapter_reads_upstream_site_fields():
    site = MaigretSite(
        "Example",
        {
            "url": "https://example.cn/u/{username}",
            "urlMain": "https://example.cn/",
            "url_probe": "https://example.cn/api/{username}",
            "type": "user_id",
            "tags": ["cn"],
            "headers": {"Referer": "https://example.cn/"},
            "protection": ["tls_fingerprint"],
            "checkType": "message",
            "presenseStrs": ['"ok":true'],
            "absenceStrs": ['"ok":false'],
            "usernameClaimed": "alice",
            "usernameUnclaimed": "zzz",
        },
    )

    raw = _maigret_to_raw(site)

    assert raw["url"] == "https://example.cn/u/{username}"
    assert raw["urlMain"] == "https://example.cn/"
    assert raw["urlProbe"] == "https://example.cn/api/{username}"
    assert raw["type"] == "user_id"
    assert raw["tags"] == ["cn"]
    assert raw["headers"] == {"Referer": "https://example.cn/"}
    assert raw["protection"] == ["tls_fingerprint"]
    assert raw["checkType"] == "message"
    assert raw["presenseStrs"] == ['"ok":true']
    assert raw["absenceStrs"] == ['"ok":false']
    assert raw["usernameClaimed"] == "alice"
    assert raw["usernameUnclaimed"] == "zzz"


def test_site_constructor_accepts_overlay_fields():
    """_msite_from_spec 用这些键构造只存在于 overlay 的站点。"""
    site = MaigretSite(
        "NewSite",
        {
            "url": "https://new.example/{username}",
            "urlMain": "https://new.example/",
            "url_probe": "https://new.example/api/{username}",
            "type": "username",
            "tags": ["cn"],
            "headers": {},
            "protection": [],
            "similar_search": False,
            "disabled": False,
        },
    )

    assert site.url_probe == "https://new.example/api/{username}"
    assert site.url_main == "https://new.example/"
    assert site.disabled is False


def test_database_interface_used_by_hook():
    db = MaigretDatabase()
    assert hasattr(db, "sites")
    assert hasattr(db, "sites_dict")
    assert callable(db.load_from_file)
    assert callable(db.load_from_path)

    params = inspect.signature(db.ranked_sites_dict).parameters
    for name in ("top", "tags", "excluded_tags", "names", "disabled", "id_type"):
        assert name in params, name


def test_cn_status_values_map_to_upstream_enum():
    for status in (CnStatus.CLAIMED, CnStatus.AVAILABLE, CnStatus.UNKNOWN):
        mapped = MaigretCheckStatus(status.value)
        assert mapped.value == status.value


def test_result_fields_written_by_hook():
    result = MaigretCheckResult(
        username="alice",
        site_name="Example",
        site_url_user="https://example.cn/alice",
        status=MaigretCheckStatus.CLAIMED,
    )
    for attr in ("status", "reason", "confidence", "rate_limited", "context", "site_url_user"):
        assert hasattr(result, attr), attr

    # hook 会覆盖这些字段，上游必须允许直接赋值（非只读 property）
    result.reason = "x"
    result.confidence = 0.5
    result.rate_limited = True
    result.context = {}
    result.site_url_user = "https://example.cn/new"


def test_process_site_result_signature_unchanged():
    params = list(inspect.signature(process_site_result).parameters)
    assert params[:5] == ["response", "query_notify", "logger", "results_info", "site"]


def test_hook_call_stays_after_upstream_verdict_and_before_id_extraction():
    """apply_cn_verdict 必须在上游判定链之后、extract_ids_data 之前。

    位置错了不会报错，只会让结论被覆盖回去，或让 UNKNOWN 页面被抽 ids。
    """
    source = (ROOT / "maigret" / "checking.py").read_text(encoding="utf-8")
    hook_pos = source.index("result = apply_cn_verdict(")
    extract_pos = source.index("extracted_ids_data = extract_ids_data(")
    assert hook_pos < extract_pos

    verdict_pos = source.index("if check_type == \"message\":")
    assert verdict_pos < hook_pos
