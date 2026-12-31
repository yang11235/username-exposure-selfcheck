#!/usr/bin/env python3
"""上游数据兼容性校验（同步上游后先跑这一步）。

为什么需要它：`maigret/resources/data.json` 是上游的站点库，本仓库只在
`maigret/cn/` 里叠加中文规则。上游更新站点库时可能引入新的引擎、新的
`protection` 取值、新的 `requestMethod` 或改变字段结构；这些变化不会让
代码报错，却会让 cn 适配层静默失配（比如 `_maigret_to_raw` 读不到字段，
或 overlay 里的站点找不到上游引擎）。

本脚本只读 JSON、不 import maigret，任何环境（含只有标准库的 CI）都能跑。

用法：
    python utils/check_upstream_compat.py
    python utils/check_upstream_compat.py --json   # 机器可读输出

退出码：0 全部通过（允许有 warning）；1 存在 error。
"""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA_FILE = ROOT / "maigret" / "resources" / "data.json"
SITES_CN_FILE = ROOT / "maigret" / "cn" / "data" / "sites_cn.json"
OVERRIDES_FILE = ROOT / "maigret" / "cn" / "data" / "overrides.json"

# 上游站点库当前使用的取值。上游新增取值时这里会报 error，提醒先看一眼
# 新取值是否影响 cn 判定/适配，确认后再把它加进来。
KNOWN_REQUEST_METHODS = {"", "GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
KNOWN_CHECK_TYPES = {"", "status_code", "message", "response_url"}
KNOWN_PROTECTIONS = {
    "tls_fingerprint",
    "cf_js_challenge",
    "ip_reputation",
    "custom_bot_protection",
    "cf_firewall",
    "js_challenge",
    "aws_waf_js_challenge",
    "login",
    "ddos_guard_challenge",
}

# cn overlay 新增站点（上游库里没有）必须带的字段：没有 urlMain / uri_check
# 就构造不出探测地址，站点会静默消失。带判据的普通站点（非 browser/search
# 执行器）还必须给出两侧状态码，否则四字段协议判不了。
CN_REQUIRED_FOR_NEW_SITE = ("urlMain", "uri_check")
CN_SPECIAL_EXECUTORS = {"browser", "search"}


def _load_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def check(data, sites_cn, overrides):
    """返回 (errors, warnings)。"""
    errors = []
    warnings = []

    if not isinstance(data, dict):
        return ["data.json 顶层不是对象"], warnings
    sites = data.get("sites")
    engines = data.get("engines")
    tags = data.get("tags")
    if not isinstance(sites, dict):
        return ["data.json 缺少 sites 对象"], warnings
    if not isinstance(engines, dict):
        errors.append("data.json 缺少 engines 对象")
        engines = {}
    if not isinstance(tags, (list, dict)):
        errors.append("data.json 缺少 tags 列表")
        tags = []

    known_tags = set(tags) if isinstance(tags, (list, dict)) else set()
    engine_names = set(engines)
    # 上游自身就存在大量不在 tags 列表里的标签（国家代码等），只统计不报警。
    unknown_tags = set()

    for name, site in sites.items():
        if not isinstance(site, dict):
            errors.append(f"站点 {name!r} 不是对象")
            continue

        engine = site.get("engine")
        if engine and engine not in engine_names:
            errors.append(f"站点 {name!r} 引用了不存在的引擎 {engine!r}")

        method = site.get("requestMethod", "")
        if method not in KNOWN_REQUEST_METHODS:
            errors.append(f"站点 {name!r} 的 requestMethod={method!r} 不在已知取值内")

        check_type = site.get("checkType", "")
        if check_type not in KNOWN_CHECK_TYPES:
            errors.append(f"站点 {name!r} 的 checkType={check_type!r} 不在已知取值内")

        protections = site.get("protection") or []
        if not isinstance(protections, list):
            errors.append(f"站点 {name!r} 的 protection 不是列表")
            protections = []
        for kind in protections:
            if kind not in KNOWN_PROTECTIONS:
                errors.append(f"站点 {name!r} 使用了未知 protection={kind!r}")

        for tag in site.get("tags") or []:
            if known_tags and tag not in known_tags:
                unknown_tags.add(tag)

    for label, doc in (("sites_cn.json", sites_cn), ("overrides.json", overrides)):
        if not isinstance(doc, dict) or not isinstance(doc.get("sites"), dict):
            errors.append(f"{label} 缺少 sites 对象")
            continue
        for name, entry in doc["sites"].items():
            if not isinstance(entry, dict):
                errors.append(f"{label}: 站点 {name!r} 不是对象")
                continue
            if "valid" in entry and not isinstance(entry["valid"], bool):
                errors.append(f"{label}: 站点 {name!r} 的 valid 不是布尔值")
            if name in sites:
                continue
            missing = [key for key in CN_REQUIRED_FOR_NEW_SITE if not entry.get(key)]
            if missing:
                errors.append(
                    f"{label}: 新站点 {name!r} 缺少 {', '.join(missing)}"
                    "（上游没有该站，必须自带探测地址）"
                )
            executor = str(entry.get("executor") or "").strip().lower()
            if entry.get("valid") is not False and executor not in CN_SPECIAL_EXECUTORS:
                if not (entry.get("e_code") and entry.get("m_code")):
                    errors.append(f"{label}: 新站点 {name!r} 缺少 e_code / m_code")
                if not (entry.get("e_string") or entry.get("e_strings") or entry.get("e_empty")):
                    errors.append(f"{label}: 新站点 {name!r} 缺少存在侧判据（e_string）")

    if unknown_tags:
        warnings.append(
            f"data.json 中有 {len(unknown_tags)} 个站点标签不在 tags 列表里（上游现状，可忽略）"
        )

    return errors, warnings


def main():
    parser = argparse.ArgumentParser(description="Check upstream data.json compatibility")
    parser.add_argument("--json", action="store_true", help="print JSON report")
    args = parser.parse_args()

    data = _load_json(DATA_FILE)
    sites_cn = _load_json(SITES_CN_FILE)
    overrides = _load_json(OVERRIDES_FILE)

    errors, warnings = check(data, sites_cn, overrides)

    if args.json:
        print(json.dumps({"errors": errors, "warnings": warnings}, ensure_ascii=False, indent=2))
    else:
        for message in errors:
            print(f"ERROR: {message}")
        for message in warnings:
            print(f"WARNING: {message}")
        print(
            f"checked {len(data.get('sites', {}))} upstream sites, "
            f"{len(errors)} error(s), {len(warnings)} warning(s)"
        )

    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
