from flask import (
    Flask,
    render_template,
    request,
    send_from_directory,
    Response,
    flash,
    redirect,
    session,
    url_for,
)
from werkzeug.exceptions import NotFound
import logging
import os
import asyncio
import json
import queue
import secrets
import uuid
from urllib.parse import urlparse
from datetime import datetime
import threading
from threading import Thread
from typing import Any, Dict
import maigret
import maigret.settings
from maigret.checking import build_cloudflare_bypass_config
from maigret.result import MaigretCheckStatus
from maigret.sites import MaigretDatabase
from maigret.report import generate_report_context
from maigret.web.profile_card import account_fields, build_profile
from maigret.web.ai_summary import load_ai_config, summarize
from maigret.web.cookie_store import (
    cookie_domains, import_netscape, looks_netscape, save_cookies,
)
from maigret.web.cn_probe import probe_platforms
from maigret.cn.footprint import render as render_footprint
from maigret.cn.footprint import to_ai_material
from maigret.web.anchor import score_accounts
from maigret.permutator import Permute
from maigret.maigret import extract_ids_from_page
from maigret.web.url_anchor import resolve as resolve_anchor
from maigret.utils import (
    decode_percent_username,
    has_dot_segment,
    report_filename_part,
)

app = Flask(__name__)
# Use environment variable for secret key, generate random one if not set
app.secret_key = os.getenv('FLASK_SECRET_KEY', os.urandom(24).hex())

# add background job tracking
#
# 这两个 dict 被多个线程同时读写：Flask 的请求线程（/history、/results）、
# 每次检索起的 worker 线程、SSE 的生成器。CPython 的 dict 单次操作是原子的，
# 但"迭代 + 删除"不是——读侧边遍历边被 pop 会抛
# `dictionary changed size during iteration`。所以：
#   - 写侧（裁剪）在锁内改；
#   - 读侧一律先 `list(...)` 拿快照再遍历，见 _snapshot_results()。
# 这把锁只保护这两个 dict，不涉及任何 I/O，持锁时间是微秒级。
_jobs_lock = threading.Lock()

background_jobs: Dict[str, Any] = {}
job_results = {}

# 保留多少次检索的结果。
#
# job_results 只增不减：每次检索往里塞一份完整报告（含 ai_input 的整篇
# markdown），单条约 10KB，长期开着服务跑几百次就是几 MB 常驻。这对本地
# 工具不算致命，但没有任何理由让它无限长——/history 页也刷不出第 200 条。
#
# 裁剪按 finished_at 从旧到新删，且永远跳过"正在跑"和"当前这次"的条目；
# 细节见 _prune_job_results 的 docstring（那里记了三个曾经踩过的坑）。
MAX_JOB_RESULTS = 50

# Live (streaming) scan jobs, keyed by job_id. Each entry:
#   {'queue': Queue, 'cancelled': bool, 'loop': event loop, 'task': asyncio task}
# ponytail: in-memory, single-process. Entries are dropped when their SSE stream
# ends; a stream that's never consumed lingers — fine for a local tool.
live_jobs: Dict[str, Any] = {}


def _prune_job_results(keep=None) -> None:
    """把 job_results 裁剪到 MAX_JOB_RESULTS 条，`keep` 指定的条目永不删除。

    三个坑，都是实测踩出来的，改动前先读完：

    ① 按**完成时间**排序，不能按开始时间。
       一个跑了两小时的检索，它的 started_at 是最早的，按开始时间排就是
       "最旧"，任务一完成立刻把自己裁掉 —— 用户等了两小时，拿到的是
       「无效的检索会话」。所以这里用 finished_at（在 finally 里写入）。

    ② 没有完成时间的条目不参与裁剪。
       这类条目是"正在跑"的（或极端情况下写入中途），它们既不该被当成
       最旧条目删掉，也不该被计入可裁数量。旧的排序键把空串当最小，
       实际行为与"排最后"相反，导致 in-flight 条目被删、finally 里
       抛 KeyError、/status 永久停在未完成。

    ③ 只在超出上限时才排序。
       裁剪是罕见操作，没超限就立刻返回，不必让每次检索付 O(n log n)。
    """
    overflow = len(job_results) - MAX_JOB_RESULTS
    if overflow <= 0:
        return

    with _jobs_lock:
        candidates = [
            (key, value)
            for key, value in job_results.items()
            if key != keep and value.get('finished_at')
        ]
        # 用实际候选数收敛一次。切片本身就会截断（candidates[:overflow] 在
        # 候选不足时只切到有的那些），所以这里不是修 bug，只是把意图写明：
        # 可删的条数不可能超过候选数。真正要注意的是「候选不足时 dict 仍会
        # 高于上限」——那是因为有一批条目正在跑，它们不能被删，只能等它们跑完。
        removable = min(overflow, len(candidates))
        if removable <= 0:
            return

        candidates.sort(key=lambda kv: kv[1]['finished_at'])
        for key, _ in candidates[:removable]:
            job_results.pop(key, None)
            # background_jobs **故意保留**：删了它，/status/<ts> 会走
            # "无效的检索会话"分支（`timestamp not in background_jobs`），
            # 和从未存在过的 timestamp 无法区分。留着 completed=True 则会走
            # "该检索会话没有结果"——那句话是真话：它确实跑完过，只是报告
            # 被内存上限回收了。宁可说"结果没了"，也不要说"没有这次会话"。


def _snapshot_results() -> list:
    """job_results 的快照，供所有读侧遍历。

    直接 `for r in job_results.values()` 在另一线程裁剪时会抛
    `dictionary changed size during iteration`——而裁剪恰好发生在每次检索
    结束时，正是用户去看 /history、/results 的时刻。`list()` 在锁内一次取完，
    读侧拿到的是稳定副本。
    """
    with _jobs_lock:
        return list(job_results.items())


class StreamNotify:
    """query_notify shim: pushes each per-site check into a queue as an SSE event.

    maigret's search loop calls update() once per finished site check, which is
    exactly the granularity we want to stream to the browser.
    """

    def __init__(self, event_queue, username):
        self.q = event_queue
        self.username = username
        self.total = 0
        self.checked = 0
        self.sites = {}
        # Per-site results collected so far, in the shape build_reports()
        # expects. If the scan gets cancelled mid-way (Stop button), this is
        # what's left to report on — otherwise every already-streamed
        # 'found' event is silently discarded because the search() task
        # never returns to hand back its own results dict.
        self.results = {}

    def set_total(self, total):
        self.total = total
        self.q.put({'type': 'start', 'username': self.username, 'total': total})

    def set_sites(self, sites):
        self.sites = sites

    def update(self, result, is_similar=False):
        self.checked += 1
        if not is_similar:
            entry = {'status': result, 'url_user': result.site_url_user}
            site = self.sites.get(result.site_name)
            if site is not None:
                entry['site'] = site
                entry['url_main'] = site.url_main
            self.results[result.site_name] = entry
        if result.status == MaigretCheckStatus.CLAIMED and not is_similar:
            ids = {
                k: v
                for k, v in (result.ids_data or {}).items()
                if k != '_extractor' and isinstance(v, (str, int, float))
            }
            self.q.put(
                {
                    'type': 'found',
                    'username': result.username or self.username,
                    'site': result.site_name,
                    'url': result.site_url_user,
                    'ids': ids,
                }
            )
        self.q.put(
            {
                'type': 'progress',
                'checked': self.checked,
                'total': self.total,
                'site': result.site_name,
            }
        )

    # No-op sinks for the rest of the notifier surface the search loop touches.
    def start(self, message=None, id_type="username"):
        pass

    def finish(self, message=None):
        pass

    def warning(self, *a, **k):
        pass

    def info(self, *a, **k):
        pass

    def success(self, *a, **k):
        pass

    def enrich(self, *a, **k):
        pass


# Configuration
app.config["MAIGRET_DB_FILE"] = os.path.join(
    os.path.dirname(os.path.dirname(__file__)), 'resources', 'data.json'
)
_MAIGRET_HOME = os.path.join(os.path.expanduser("~"), ".maigret")
os.makedirs(_MAIGRET_HOME, exist_ok=True)
app.config["COOKIES_FILE"] = os.path.join(_MAIGRET_HOME, "cookies.txt")
app.config["UPLOAD_FOLDER"] = 'uploads'
app.config["REPORTS_FOLDER"] = os.path.join(_MAIGRET_HOME, "reports")
app.config["SETTINGS_FILE"] = os.path.join(_MAIGRET_HOME, "web_settings.json")
# Set by the CLI from --proxy, --tor-proxy, --i2p-proxy (or their settings) and
# --cloudflare-bypass
app.config["PROXY_URL"] = None
app.config["TOR_PROXY_URL"] = None
app.config["I2P_PROXY_URL"] = None
app.config["CLOUDFLARE_BYPASS"] = False

# Search-wide defaults, editable from the Settings modal (base.html). Persisted
# to app.config["SETTINGS_FILE"] so they survive a process restart.
DEFAULT_SETTINGS = {
    'timeout': 10,
    'top_sites': 500,
    'tags': [],
    'excluded_tags': [],
    'site_list': [],
    'proxy': '',
    'tor_proxy': '',
    'i2p_proxy': '',
    'permute': False,
    'disable_recursive_search': False,
    'disable_extracting': False,
    'with_domains': False,
    'use_cookies': False,
    # 从本机已登录的 Chrome 取 Cookie（CDP）。和 use_cookies 是两种来源，
    # 同时打开时以浏览器为准 —— 浏览器里的那份永远是"当前"的。
    'use_browser_cookies': False,
}


def _as_bool(value) -> bool:
    """把 settings.json 里手写的值收敛成 bool。

    `bool("false")` 是 True —— 手写配置时很容易踩这个。JSON 里写 `false`
    得到的是 False（没问题），但写成字符串 `"false"`、`"0"`、`"no"` 就全变成
    True 了，用户以为自己关掉了某个开关，实际是开着的。

    只把明确的"假"值当 False，其余按 Python 的真值语义（None → False）。
    """
    if isinstance(value, str):
        return value.strip().lower() not in ('', '0', 'false', 'no', 'off')
    return bool(value)


def load_settings():
    settings = dict(DEFAULT_SETTINGS)
    path = app.config["SETTINGS_FILE"]
    if os.path.exists(path):
        try:
            with open(path, encoding='utf-8') as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                settings.update(saved)
            else:
                logging.error(f"Ignoring settings in {path}: expected a JSON object")
        except (json.JSONDecodeError, OSError) as e:
            logging.error(f"Failed to load settings from {path}: {e}")
    return settings


def save_settings(settings):
    with open(app.config["SETTINGS_FILE"], 'w', encoding='utf-8') as f:
        json.dump(settings, f, indent=2)


def parse_settings_form(form):
    # The form asks for at least 1; a hand-made POST can send anything.
    try:
        timeout = int(form.get('timeout'))
    except (TypeError, ValueError):
        timeout = DEFAULT_SETTINGS['timeout']
    if timeout < 1:
        timeout = DEFAULT_SETTINGS['timeout']

    try:
        top_sites = int(form.get('top_sites'))
    except (TypeError, ValueError):
        top_sites = DEFAULT_SETTINGS['top_sites']
    if top_sites < 1:
        top_sites = DEFAULT_SETTINGS['top_sites']

    return {
        'timeout': timeout,
        'top_sites': top_sites,
        'tags': form.getlist('tags'),
        'excluded_tags': form.getlist('excluded_tags'),
        'site_list': [s.strip() for s in form.get('site', '').split(',') if s.strip()],
        'proxy': form.get('proxy', '').strip(),
        'tor_proxy': form.get('tor_proxy', '').strip(),
        'i2p_proxy': form.get('i2p_proxy', '').strip(),
        'permute': 'permute' in form,
        'disable_recursive_search': 'disable_recursive_search' in form,
        'disable_extracting': 'disable_extracting' in form,
        'with_domains': 'with_domains' in form,
        'use_cookies': 'use_cookies' in form,
        'use_browser_cookies': 'use_browser_cookies' in form,
    }


def get_csrf_token():
    token = session.get('csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['csrf_token'] = token
    return token


@app.before_request
def check_csrf_token():
    if request.method != 'POST':
        return None
    expected = session.get('csrf_token')
    sent = request.form.get('csrf_token') or request.headers.get('X-CSRF-Token')
    # compare_digest raises TypeError on a str with non-ASCII characters, which
    # turned a bad token into a 500 instead of the 400 below. Compare bytes.
    if (
        not expected
        or not sent
        or not secrets.compare_digest(expected.encode(), sent.encode())
    ):
        return {'error': 'Missing or invalid CSRF token'}, 400
    return None


@app.context_processor
def inject_settings():
    return {
        'web_settings': load_settings(),
        'cookie_domains': cookie_domains(),
        'csrf_token': get_csrf_token(),
    }


def setup_logger(log_level, name):
    logger = logging.getLogger(name)
    logger.setLevel(log_level)
    return logger


async def _load_browser_jar():
    """从本机 Chrome 取 Cookie，返回 CookieJar；取不到返回 None。

    单独抽出来是因为有两个调用方：检索（经 resolve_cookie_source）和
    中文补检（直接要一份 jar 手工拼 Cookie 头）。抽出来之前，补检那条
    链路只读 cookies.txt，浏览器里明明登录着也看不见。

    失败一律返回 None 不抛：调试端口没开是最常见的情况（默认就没开），
    为它中断补检等于把"可选增强"变成"硬前置"。
    """
    try:
        from maigret.cn import browser_cookies

        raw = await browser_cookies.collect()
        if raw:
            return browser_cookies.to_cookiejar(raw)
    except Exception as exc:  # noqa: BLE001 - 见 docstring
        logging.warning("读取本机浏览器 Cookie 失败，本次不使用：%s", exc)
    return None


async def resolve_cookie_source(options, logger):
    """决定这次检索用哪个 Cookie 来源。

    两种来源：
        use_browser_cookies  从本机已登录的 Chrome 取（CDP，内存直用、不落盘）
        use_cookies          读 ~/.maigret/cookies.txt

    浏览器优先：那份永远是"当前"的，而 cookies.txt 是某天手动粘进去的快照。
    浏览器取不到时**退回** cookies.txt（如果也勾了），再取不到就不带 Cookie
    继续跑 —— 和 `load_cookie_jar` 的降级口径一致：Cookie 只提高成功率，
    不该因为拿不到就让整次检索一个站点都不查。

    为什么失败只 warning 不抛：调试端口没开是最常见的情况（默认就没开），
    为它中断整次检索等于把"可选增强"变成了"硬前置"。
    """
    if options.get('use_browser_cookies'):
        jar = await _load_browser_jar()
        if jar is not None:
            logger.info("已从本机浏览器载入 Cookie（内存直用，未落盘）")
            return jar
        logger.warning("本机浏览器里没有可用的 Cookie，本次不带 Cookie")

    if options.get('use_cookies'):
        return app.config["COOKIES_FILE"]
    return None


async def maigret_search(username, options, query_notify=None):
    logger = setup_logger(logging.WARNING, 'maigret')
    try:
        settings = maigret.settings.Settings()
        settings.load()
        cf_bypass_config = build_cloudflare_bypass_config(
            settings, force_enable=app.config["CLOUDFLARE_BYPASS"]
        )
        if cf_bypass_config:
            modules_summary = ", ".join(
                f"{m.get('name', m.get('method'))}({m.get('url')})"
                for m in cf_bypass_config["modules"]
            )
            logger.info(
                f"Cloudflare webgate active: triggers={cf_bypass_config['trigger_protection']}, "
                f"modules=[{modules_summary}]"
            )

        db = MaigretDatabase().load_from_path(app.config["MAIGRET_DB_FILE"])

        # cn overlay 与 CLI 走同一条装配路径，否则 Web 端的"快速检索"会是
        # 一个只有 6 个中文站的子集，而命令行里同样是 500 站却含 20 个中文站——
        # 同一个开关在两个入口给出不同结果，用户只会认为工具坏了。
        from maigret.cn.hook import augment_sites, register_overlay_sites

        register_overlay_sites(db)

        top_sites = int(options.get('top_sites') or 500)
        if options.get('all_sites'):
            top_sites = 999999999  # effectively all

        tags = options.get('tags', [])
        excluded_tags = options.get('excluded_tags', [])
        site_list = options.get('site_list', [])
        logger.info(f"Filtering sites by tags: {tags}, excluded: {excluded_tags}")

        sites = db.ranked_sites_dict(
            top=top_sites,
            tags=tags,
            excluded_tags=excluded_tags,
            names=site_list,
            disabled=False,
            id_type='username',
        )

        if not site_list:
            sites = augment_sites(
                sites, db, 'username', tags=tags, excluded_tags=excluded_tags
            )

        logger.info(f"Found {len(sites)} sites matching the tag criteria")

        if query_notify is not None and hasattr(query_notify, 'set_total'):
            query_notify.set_total(len(sites))
        if query_notify is not None and hasattr(query_notify, 'set_sites'):
            query_notify.set_sites(sites)

        results = await maigret.search(
            username=username,
            site_dict=sites,
            timeout=int(options.get('timeout', 30)),
            logger=logger,
            id_type='username',
            query_notify=query_notify,
            no_progressbar=bool(query_notify),
            cookies=await resolve_cookie_source(options, logger),
            is_parsing_enabled=(not options.get('disable_extracting', False)),
            recursive_search_enabled=(
                not options.get('disable_recursive_search', False)
            ),
            check_domains=options.get('with_domains', False),
            proxy=options.get('proxy', None),
            tor_proxy=options.get('tor_proxy', None),
            i2p_proxy=options.get('i2p_proxy', None),
            cloudflare_bypass=cf_bypass_config,
        )
        return results
    except Exception as e:
        logger.error(f"Error during search: {str(e)}")
        raise


async def search_multiple_usernames(usernames, options):
    usernames = list(usernames)

    # The settings modal exposes a Permute checkbox (settings.permute, read into
    # options['permute']), but nothing consumed it: permutation is implemented in
    # the CLI entry point, and the web app calls maigret.search() directly,
    # bypassing that code. Expand the list the same way the CLI does.
    if options.get('permute') and len(usernames) > 1:
        variants = Permute({u: 'username' for u in usernames}).gather(method='strict')
        usernames = [u for u in variants if u not in usernames] + usernames

    results = []
    errors = []
    for username in usernames:
        try:
            search_results = await maigret_search(username.strip(), options)
            results.append((username.strip(), 'username', search_results))
        except Exception as e:
            logging.error(f"Error searching username {username}: {str(e)}")
            errors.append(f"{username}: {e}")

    # 全部用户名都失败时把错误抛上去。否则 build_reports 收到空列表，用户看到的是
    # 一个"已完成但 0 命中"的结果页 —— 和"这人确实没有账号"长得一模一样，
    # 而这正是最不该混淆的两件事。部分失败则保留成功的那几个，继续出报告。
    if not results and errors:
        raise RuntimeError('；'.join(errors[:3]))
    return results


def sanitize_username_for_path(username: str) -> str:
    """Remove path separators and dangerous components from username for safe file path usage."""
    # Same rule as the CLI reports: separators, control characters and the
    # characters Windows forbids become "_", and over-long names are cut
    sanitized = report_filename_part(username)
    # Remove . and .. components
    sanitized = sanitized.strip('.')
    # If empty after sanitization, use a fallback
    return sanitized or '_'


def _cn_clusters(results) -> list:
    """跨站身份归并，整理成模板能直接渲染的结构。

    失败一律返回空列表：聚类是锦上添花，一次 numpy/Pillow 缺失不该让整个
    结果页 500。与证据抽取、头像抓取的处理方式保持一致。
    """
    try:
        from maigret.cn.identity import cluster, describe
        from maigret.cn.report import build_accounts

        return describe(cluster(build_accounts(results)))
    except Exception as exc:  # noqa: BLE001 — 降级为空，不打断报告
        logging.warning(f"身份归并失败，本次不展示身份簇：{exc}")
        return []


def build_reports(general_results, usernames, session_key, proxy=None):
    """Write per-username CSV/JSON/PDF/HTML reports + combined graph to disk.

    Shared by the background /search job and the live SSE /api/scan job, so
    both flows land on the same results.html (report buttons + profile list).
    """
    os.makedirs(app.config["REPORTS_FOLDER"], exist_ok=True)
    session_folder = os.path.join(app.config["REPORTS_FOLDER"], f"search_{session_key}")
    os.makedirs(session_folder, exist_ok=True)

    graph_path = os.path.join(session_folder, "combined_graph.html")
    maigret.report.save_graph_report(
        graph_path,
        general_results,
        MaigretDatabase().load_from_path(app.config["MAIGRET_DB_FILE"]),
    )

    individual_reports = []
    found_count = 0
    # AI 摘要吃的是**整次检索**的上下文，不是最后一个用户名的画像：
    # 多用户名时只喂最后一个人，摘要会漏掉其他用户名。
    # 每个用户名各自生成一段再拼接——不把多个用户名塞进同一次
    # generate_report_context 调用，单用户名的报告上下文互不串味。
    # 一条结果都没有时留空串，`/api/ai` 会据此回"没有可分析的结果"。
    ai_parts = []
    used_filenames = set()
    for username, id_type, results in general_results:
        safe_username = sanitize_username_for_path(username)
        # Sanitization is not injective. Keep every result downloadable, even
        # on case-insensitive filesystems, rather than overwriting earlier files.
        filename_stem = safe_username
        suffix = 2
        while filename_stem.casefold() in used_filenames:
            filename_stem = f"{safe_username}_{suffix}"
            suffix += 1
        used_filenames.add(filename_stem.casefold())
        report_base = os.path.join(session_folder, f"report_{filename_stem}")

        csv_path = f"{report_base}.csv"
        json_path = f"{report_base}.json"
        pdf_path = f"{report_base}.pdf"
        html_path = f"{report_base}.html"

        # Only this username's results: the context feeds the per-username
        # HTML/PDF report, so passing every result made each report show the
        # other usernames' hits as well.
        context = generate_report_context([(username, id_type, results)])
        if general_results:
            ai_parts.append(
                maigret.report.generate_markdown_report(context)
            )

        maigret.report.save_csv_report(csv_path, username, results)
        maigret.report.save_json_report(
            json_path, username, results, report_type='ndjson'
        )
        pdf_error = None
        try:
            maigret.report.save_pdf_report(pdf_path, context, proxy=proxy)
        except maigret.report.PdfSupportUnavailable as exc:
            # PDF is optional; keep the other completed reports usable.
            logging.warning("PDF report unavailable for %s: %s", username, exc)
            pdf_error = str(exc)
        maigret.report.save_html_report(html_path, context)

        claimed_profiles = []
        for site_name, site_data in results.items():
            if (
                site_data.get('status')
                and site_data['status'].status == MaigretCheckStatus.CLAIMED
                and not site_data.get('is_similar')
            ):
                claimed_profiles.append(
                    {
                        'site_name': site_name,
                        'url': site_data.get('url_user', ''),
                        'tags': (
                            site_data.get('status').tags
                            if site_data.get('status')
                            else []
                        ),
                        'fields': account_fields(site_data.get('status')),
                    }
                )

        found_count += len(claimed_profiles)
        individual_reports.append(
            {
                'username': username,
                # Used in download links, so always '/' and not os.path.join
                'csv_file': f"search_{session_key}/report_{filename_stem}.csv",
                'json_file': f"search_{session_key}/report_{filename_stem}.json",
                'pdf_file': (
                    f"search_{session_key}/report_{filename_stem}.pdf"
                    if pdf_error is None
                    else None
                ),
                'pdf_error': pdf_error,
                'html_file': f"search_{session_key}/report_{filename_stem}.html",
                'claimed_profiles': claimed_profiles,
                'profile': build_profile(username, results, brief=context.get('brief', '')),
                'clusters': _cn_clusters(results),
            }
        )

    return {
        'status': 'completed',
        'session_folder': f"search_{session_key}",
        'graph_file': f"search_{session_key}/combined_graph.html",
        'ai_input': '\n\n'.join(ai_parts),
        'usernames': usernames,
        'individual_reports': individual_reports,
        'found_count': found_count,
    }


def process_search_task(usernames, options, timestamp):
    started_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        general_results = loop.run_until_complete(
            search_multiple_usernames(usernames, options)
        )
        job_results[timestamp] = build_reports(
            general_results, usernames, timestamp, proxy=options.get('proxy')
        )
        _anchor = background_jobs.get(timestamp, {}).get('anchor')
        if _anchor:
            job_results[timestamp]['anchor'] = _anchor

    except Exception as e:
        logging.error(f"Error in search task for timestamp {timestamp}: {str(e)}")
        job_results[timestamp] = {
            'status': 'failed',
            'error': str(e),
            'usernames': usernames,
        }
    finally:
        # Every search job runs in its own thread with its own loop; without
        # closing it each completed search leaks one event loop for the life
        # of the process. The live-SSE path (run_stream_job) already closes.
        loop.close()
        entry = job_results.setdefault(
            timestamp, {'status': 'failed', 'error': '未知错误', 'usernames': usernames}
        )
        entry['started_at'] = started_at
        entry['finished_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        background_jobs.setdefault(timestamp, {})['completed'] = True
        _prune_job_results(keep=timestamp)


def parse_usernames(form):
    usernames_input = form.get('usernames', '').strip()
    usernames = [
        decode_percent_username(u.strip())
        for u in usernames_input.replace(',', ' ').split()
        if u.strip()
    ]
    # A name with a "." or ".." segment is resolved as a path step by the HTTP
    # client, so the request would leave the site's profile path; no account is
    # named that, so it is dropped before the scan. The %-decode above runs
    # first, so a pasted "%2E%2E" is caught here too.
    usernames = [u for u in usernames if not has_dot_segment(u)]
    # the same name twice would be searched twice and listed twice in the results
    return list(dict.fromkeys(usernames))


def parse_search_options(form):
    settings = load_settings()
    return {
        'top_sites': settings['top_sites'],
        'timeout': settings['timeout'],
        'use_cookies': _as_bool(settings.get('use_cookies')),
        # 必须和 use_cookies 一起传：resolve_cookie_source() 读的是
        # options['use_browser_cookies']，设置页里勾了却漏传这个键，
        # 开关就是死的——页面能勾、能检测到 Cookie 条数，检索时一条也不用。
        'use_browser_cookies': _as_bool(settings.get('use_browser_cookies')),
        'all_sites': form.get('mode') == 'full',
        'disable_recursive_search': settings['disable_recursive_search'],
        'disable_extracting': settings['disable_extracting'],
        'with_domains': settings['with_domains'],
        # Proxies saved in the web settings win over the command line ones
        'proxy': settings['proxy'] or app.config["PROXY_URL"] or None,
        'tor_proxy': settings['tor_proxy'] or app.config["TOR_PROXY_URL"] or None,
        'i2p_proxy': settings['i2p_proxy'] or app.config["I2P_PROXY_URL"] or None,
        'permute': ('permute' in form) if 'permute_touched' in form else settings['permute'],
        'parse_url': (form.get('parse_url') or '').strip(),
        'tags': settings['tags'],
        'excluded_tags': settings['excluded_tags'],
        'site_list': settings['site_list'],
    }


async def _stream_search(job, usernames, options):
    q = job['queue']
    general_results = []
    # 本函数里 extract_ids_from_page 需要一个 logger（它是上游 maigret.py 的
    # 函数，签名要求传 logger）。原来这里漏了定义，被下面的 except 吞成
    # 「URL 解析失败：name 'logger' is not defined」，于是"从主页 URL 开始"
    # 只解析出了核心锚点，页面里的其它 ID 一个都没抽出来。
    logger = setup_logger(logging.WARNING, 'maigret')

    # 从主页 URL 反解出「站点 + 用户名」，记为本次检索的核心锚点
    parse_url = options.get('parse_url')
    if parse_url:
        try:
            _anchor_site, _anchor_user = resolve_anchor(parse_url)
        except Exception:
            _anchor_site, _anchor_user = None, None
        if _anchor_site:
            job['anchor'] = {'site': _anchor_site, 'username': _anchor_user}
            q.put({'type': 'anchor', 'site': _anchor_site, 'username': _anchor_user})

    if parse_url:
        try:
            # 用 to_thread 跑：extract_ids_from_page 内部是 requests 的同步
            # 请求，还会按 mutate_url 展开成多个 URL。直接在协程里调，会把
            # 整个事件循环卡住若干个 timeout 那么久——SSE 断流、进度条不动、
            # /stop 也点不进去（job['task'] 还没赋值）。它本来就是阻塞 I/O，
            # 丢给线程池才是正确形态。
            extracted = await asyncio.to_thread(
                extract_ids_from_page,
                parse_url,
                logger,
                timeout=int(options.get('timeout', 10)),
            )
        except Exception as exc:
            extracted = {}
            q.put({'type': 'error', 'message': f'URL 解析失败：{exc}'})
        if extracted:
            q.put({'type': 'parsed', 'items': [f'{v}（{t}）' for v, t in extracted.items()]})
            if not job.get('anchor'):
                _s, _u = resolve_anchor(parse_url, None, extracted)
                if _s:
                    job['anchor'] = {'site': _s, 'username': _u}
                    q.put({'type': 'anchor', 'site': _s, 'username': _u})
            for value in extracted:
                if value and value not in usernames:
                    usernames.append(value)

    if options.get('permute') and len(usernames) > 1:
        try:
            variants = Permute({u: 'username' for u in usernames}).gather(method='strict')
        except Exception:
            variants = {}
        added = [v for v in variants if v not in usernames][:40]
        if added:
            q.put({'type': 'variants', 'items': added})
            usernames.extend(added)
    for username in usernames:
        if job['cancelled']:
            break
        notify = StreamNotify(q, username.strip())
        task = asyncio.ensure_future(
            maigret_search(username.strip(), options, query_notify=notify)
        )
        job['task'] = task
        try:
            results = await task
            general_results.append((username.strip(), 'username', results))
        except asyncio.CancelledError:
            # The task never got to return its own results dict, but every
            # site checked before cancellation already streamed a 'found' /
            # 'progress' event and was captured by the notifier — report on
            # that instead of throwing it away.
            if notify.results:
                general_results.append((username.strip(), 'username', notify.results))
            q.put({'type': 'stopped', 'username': username.strip()})
            break
        except Exception as e:
            if notify.results:
                general_results.append((username.strip(), 'username', notify.results))
            q.put({'type': 'error', 'message': str(e), 'username': username.strip()})

    # 检索跑完接着跑中文平台补检（B 站搜索、微博）。
    #
    # 为什么放在这里而不是让用户再点一次按钮：补检本来就是这次检索的一部分，
    # 分成两步只让人多操作一次，还容易忘记点。事件用 'cn' 推给前端；
    # 结果页只展示、**不再提供手动重跑**——重跑会把过期后的空结果覆盖上去，
    # 看起来像数据丢了。要重查就重导 Cookie 再跑一次检索。
    #
    # 放在 for 循环之后、且只看最后一个用户名：补检接口是按用户名搜人，
    # 多个用户名（尤其是 permute 生成的几十个变体）逐个补检会把请求量放大
    # 到几百次，而变体本来就不是"真实的人"。用户输入的第一个用户名才是主体。
    if not job['cancelled'] and usernames:
        try:
            browser_jar = None
            if options.get('use_browser_cookies'):
                browser_jar = await _load_browser_jar()
            items, notes = await probe_platforms([usernames[0]], browser_jar)
            job['cn_probe'] = {'items': items, 'notes': notes}
            q.put({'type': 'cn', 'items': items, 'notes': notes})
        except Exception as exc:  # 补检失败不该影响已经拿到的检索结果
            logging.warning('自动中文补检失败：%s', exc)
            q.put({'type': 'cn', 'items': [], 'notes': [f'补检未完成：{exc}']})

    return general_results


def run_stream_job(job_id, usernames, options):
    started_at = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    job = live_jobs[job_id]
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    job['loop'] = loop
    general_results = []
    try:
        general_results = loop.run_until_complete(
            _stream_search(job, usernames, options)
        )
    except Exception as e:
        job['queue'].put({'type': 'error', 'message': str(e)})
    finally:
        loop.close()

    # Same report files + results page as the classic /search flow, so the
    # live graph is a progress view, not a replacement for the report.
    done_event = {'type': 'done'}
    if general_results:
        try:
            job_results[job_id] = build_reports(
                general_results, usernames, job_id, proxy=options.get('proxy')
            )
            _anchor = job.get('anchor')
            if _anchor:
                job_results[job_id]['anchor'] = _anchor
            job_results[job_id]['started_at'] = started_at
            job_results[job_id]['finished_at'] = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
            # 自动补检的结果随结果页一起渲染，用户不必再点一次按钮。
            _cn = job.get('cn_probe')
            if _cn:
                job_results[job_id]['cn_probe'] = _cn
            _prune_job_results(keep=job_id)
            done_event['redirect'] = f"/results/search_{job_id}"
        except Exception as e:
            logging.error(f"Error building reports for live scan {job_id}: {str(e)}")
            # The browser is told the scan is done either way, so without this
            # a failed report build read as "Completed — nothing to analyze"
            # and the results were gone with only a server-side log line.
            done_event['error'] = str(e)
    job['done_event'] = done_event
    job['queue'].put(done_event)
    if job.get('stream_disconnected'):
        live_jobs.pop(job_id, None)


def start_live_job(usernames, options):
    job_id = uuid.uuid4().hex
    live_jobs[job_id] = {
        'queue': queue.Queue(),
        'cancelled': False,
        'loop': None,
        'task': None,
    }
    Thread(target=run_stream_job, args=(job_id, usernames, options)).start()
    return job_id


@app.route('/api/scan', methods=['POST'])
def scan_start():
    usernames = parse_usernames(request.form)
    if not usernames:
        return {'error': 'At least one username is required'}, 400

    options = parse_search_options(request.form)
    job_id = start_live_job(usernames, options)
    return {'job_id': job_id}


@app.route('/api/ai/<job_id>', methods=['POST'])
def ai_analysis(job_id):
    result = job_results.get(job_id)
    if not result or not result.get('ai_input'):
        return {'error': '这次检索没有可分析的结果'}, 404

    cfg = load_ai_config()
    if not cfg.get('api_key'):
        return {
            'error': '未配置 API Key：在 ~/.maigret/settings.json 写入 openai_api_key 后重启服务'
        }, 400

    try:
        text = asyncio.run(summarize(result['ai_input'], cfg))
    except Exception as exc:
        logging.error(f'AI analysis failed for {job_id}: {exc}')
        return {'error': f'调用失败：{exc}'}, 502

    return {'ok': True, 'text': text, 'model': cfg.get('model'), 'source': cfg.get('source')}


@app.route('/api/scan/<job_id>/stream')
def scan_stream(job_id):
    job = live_jobs.get(job_id)
    if not job:
        result = job_results.get(job_id)
        if result and result.get('status') == 'completed':
            # The worker may have finished while the browser was disconnected.
            event = {
                'type': 'done',
                'redirect': f"/results/{result['session_folder']}",
            }
            return Response(
                f"data: {json.dumps(event)}\n\n", mimetype='text/event-stream'
            )
        return "Unknown job", 404

    def gen():
        job['stream_disconnected'] = False
        try:
            while True:
                try:
                    event = job['queue'].get(timeout=1)
                except queue.Empty:
                    # An older connection may have consumed the terminal event
                    # just before noticing that its browser went away.
                    event = job.get('done_event')
                    if event is None:
                        continue
                yield f"data: {json.dumps(event)}\n\n"
                if event.get('type') == 'done':
                    break
        finally:
            # A disconnected browser must not orphan a still-running scan.
            # The worker retires detached jobs once its terminal event is queued.
            job['stream_disconnected'] = True
            if job.get('done_event'):
                live_jobs.pop(job_id, None)

    return Response(gen(), mimetype='text/event-stream')


@app.route('/api/scan/<job_id>/stop', methods=['POST'])
def scan_stop(job_id):
    job = live_jobs.get(job_id)
    if not job:
        return {'error': 'unknown job'}, 404

    job['cancelled'] = True
    loop = job.get('loop')
    task = job.get('task')
    # The worker closes its loop as soon as the last check returns and only
    # then builds the reports, so a Stop click during report building reached
    # a closed loop and answered 500 instead of acknowledging. Cancel only
    # what is still running, and treat a loop that closes in between as done.
    if loop and task and not task.done():
        try:
            loop.call_soon_threadsafe(task.cancel)
        except RuntimeError:
            pass
    return {'ok': True}


@app.route('/')
def index():
    return render_template('index.html')


@app.route('/api/anchor/<job_id>', methods=['POST'])
def anchor_score(job_id):
    result = job_results.get(job_id)
    if not result:
        return {'error': '这次检索没有可用的结果'}, 404

    payload = request.get_json(silent=True) or {}
    site = payload.get('site') or request.form.get('site')
    user = payload.get('username') or request.form.get('username')
    if not site:
        return {'error': '没有指定核心账号'}, 400

    accounts = []
    for report in result.get('individual_reports') or []:
        for acc in report.get('claimed_profiles') or []:
            item = dict(acc)
            item['username'] = report.get('username')
            accounts.append(item)
    if not accounts:
        return {'error': '这次检索没有命中的账号'}, 400

    data = score_accounts(site, accounts, user)
    if data.get('error'):
        return data, 400
    return {'ok': True, **data}


@app.route('/api/sites')
def api_sites():
    """Site names/URLs for the Filters site-picker datalist, fetched lazily
    from the Settings modal instead of loading the DB on every page render."""
    db = MaigretDatabase().load_from_path(app.config["MAIGRET_DB_FILE"])
    # A set: with 18k sites a list membership test made this endpoint
    # quadratic and took several seconds.
    site_options = set()
    for site in db.sites:
        site_options.add(site.name)
        if site.url_main:
            site_options.add(site.url_main)
    return {'sites': sorted(site_options)}


@app.route('/api/browser-cookies')
def api_browser_cookies():
    """探测本机浏览器里的登录态，供设置页显示"能不能自动读"。

    只返回域名和条数，**永远不返回值**：这个接口的输出会进页面，
    Cookie 值进页面就等于进了浏览器历史、缓存、截图。
    """
    from maigret.cn import browser_cookies

    try:
        info = asyncio.run(browser_cookies.browser_info())
    except browser_cookies.BrowserCookieError as exc:
        return {'available': False, 'reason': str(exc)}, 200

    if not info:
        return {
            'available': False,
            'reason': (
                '没检测到调试端口。Chrome 157+ 有一条硬性限制：'
                '默认用户目录上不允许开远程调试（报 '
                '"DevTools remote debugging requires a non-default data directory"），'
                '所以必须显式指定 --user-data-dir 才能读到登录态。'
                '注意：指定一个**临时目录**虽然能连上，但那里没有你的登录态，'
                '读到的是访客 cookie。'
            ),
            'port': browser_cookies.cdp_port(),
        }, 200

    try:
        raw = asyncio.run(browser_cookies.collect())
    except Exception as exc:
        return {'available': False, 'browser': info.get('Browser'), 'reason': str(exc)}, 200

    return {
        'available': True,
        'browser': info.get('Browser'),
        'total': len(raw),
        'domains': browser_cookies.summarize(raw, limit=20),
        # 各站是否"真的登录了"：只看有没有该站的身份凭证 cookie。
        # 没有它就等于没登录，而 baidu.com 上的 BAIDUID 只是访客标识——
        # 用户看到"有百度 cookie"以为登录了，实际查不出任何个人信息。
        'logins': browser_cookies.detect_logins(raw),
    }, 200


def _describe_cookie_coverage():
    """已保存的 cookies.txt 解锁了哪些站，返回 (可判定, 仍缺)。

    只看"有没有该站的登录凭据"——和 browser_cookies.detect_logins 同一套判据，
    只是数据源换成磁盘上的 cookies.txt。

    为什么值得做这个提示：用户按教程从扩展导出一份 cookie，可能只勾了
    普通 cookie、漏了 httpOnly 的会话凭据。导入行为"成功"，检索却依然判不出来，
    而界面上看不出差别。直接告诉他"缺 BDUSS，百度仍然查不了"才有用。
    """
    from maigret.cn.browser_cookies import LOGIN_MARKERS

    present = set()
    try:
        for row in _cookie_rows_for_coverage():
            present.add(row)
    except Exception:  # noqa: BLE001 - 提示性功能，失败就不提示
        return [], []

    unlocked, missing = [], []
    for key, (marker, label) in LOGIN_MARKERS.items():
        if marker in present:
            unlocked.append(label)
        else:
            missing.append(label)
    # 缺的一栏太长会淹没重点，只报最常需要登录的几个站
    priority = ['百度', '微博', '知乎', 'B站']
    missing = [m for m in missing if m in priority]
    return unlocked, missing


def _cookie_rows_for_coverage():
    """cookies.txt 里所有 cookie 的 name 集合（去掉 __Host-/__Secure- 前缀）。"""
    from maigret.web.cookie_store import _rows

    names = set()
    for row in _rows():
        parts = row.split("\t")
        if len(parts) < 7:
            continue
        name = parts[5].strip()
        for prefix in ("__Host-", "__Secure-"):
            if name.startswith(prefix):
                name = name[len(prefix):]
        names.add(name)
    return names


@app.route('/settings', methods=['POST'])
def settings_update():
    save_settings(parse_settings_form(request.form))
    _domain = (request.form.get('cookie_domain') or '').strip()
    _text = (request.form.get('cookie_text') or '').strip()
    # 上传的文件优先于粘贴框：用户拉一个大文件进来时，粘贴框通常是空的。
    # 扩展「导出全部」动辄上千条、几十万字节，粘进 textarea 会让浏览器卡死，
    # 所以文件上传才是批量场景的正常入口。
    _upload = request.files.get('cookie_file')
    _upload_error = None
    if _upload and _upload.filename:
        try:
            _text = _upload.read().decode('utf-8', 'replace').strip()
        except Exception as _exc:
            _upload_error = f'读取文件失败：{_exc}'
            _text = ''

    _drop_trackers = bool(request.form.get('cookie_only_relevant'))

    if _upload_error:
        flash(_upload_error, 'danger')
    elif _text:
        try:
            if looks_netscape(_text):
                _n, _d = import_netscape(_text, drop_trackers=_drop_trackers)
                # 只说"导入 N 条"没有信息量：用户真正想知道的是**这些 cookie
                # 解锁了哪些站**。没有登录凭据的 cookie（比如只有 BAIDUID）
                # 导入再多也判不出账号。
                unlocked, locked = _describe_cookie_coverage()
                _extra = '（已丢弃追踪类域名）' if _drop_trackers else ''
                if unlocked:
                    flash(f'已导入 {_d} 个域名的 {_n} 条 Cookie{_extra}；'
                          f'可判定的站：{"、".join(unlocked)}。', 'success')
                elif locked:
                    flash(f'已导入 {_d} 个域名的 {_n} 条 Cookie{_extra}，'
                          f'但里面没有 {"、".join(locked)} 的登录凭据——'
                          f'这些站仍然判不出来。扩展导出时记得包含 httpOnly cookie。', 'warning')
                else:
                    flash(f'已导入 {_d} 个域名的 {_n} 条 Cookie{_extra}。', 'success')
            elif _domain:
                _n = save_cookies(_domain, _text)
                flash(f'已保存 {_domain} 的 {_n} 个 Cookie。', 'success')
            else:
                flash('粘贴的是 Cookie 头，还需要填写域名。', 'danger')
        except Exception as _exc:
            flash(f'Cookie 保存失败：{_exc}', 'danger')
    flash('设置已保存。', 'success')
    return redirect(_safe_referrer())


def _safe_referrer():
    """把 request.referrer 收敛成站内**路径**，认不出就回首页。

    原来直接 `redirect(request.referrer)`：Referer 是客户端可伪造的请求头，
    构造一个带外站 Referer 的表单提交，保存设置后就被跳到任意站点。这类
    "开放重定向"本身危害有限，但常被用来把钓鱼页伪装成本工具的后续步骤——
    用户看到域名换了，却以为还在同一流程里。

    做法：只取 `path?query` 拼回站内，**绝不返回绝对 URL**。这样就不需要
    和 Referer 里的 host 做任何比较，也就绕开了三个坑：

        ① 伪造 Host。若拿 `parsed.netloc == request.host` 判定，而 Host 头
           同样由客户端控制，同时伪造 Host 与 Referer 就能让等式成立。
           路径方案根本不看 host，不参与判定。
        ② 控制字符绕过。`/\\t/evil.com` 归一化后"以 / 开头、不以 // 开头"
           会被放行，而 TAB 在写响应头时被剥掉，Location 变成 `//evil.com`，
           浏览器按协议相对地址解析成外站。这里显式拒绝控制字符。
        ③ 大小写与默认端口。`LOCALHOST:5000` vs `localhost:5000` 的字符串
           不等会把合法跳转误判成外站，用户保存设置后莫名其妙回到首页。

    站内跳转本来也只需要 path —— 页面永远在同一个 origin 下。
    """
    referrer = request.referrer or ''
    if not referrer:
        return url_for('index')

    # 控制字符一律拒绝（含 TAB / CR / LF）。它们在响应头序列化时被剥离，
    # 剥离后可能把 "/\t/evil.com" 变成 "//evil.com"。
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in referrer):
        return url_for('index')

    # 反斜杠在部分浏览器里等同斜杠，先归一，避免 `\\evil.com` 漏网
    raw = referrer.replace('\\', '/')
    parsed = urlparse(raw)

    # 以 `//` 开头：协议相对地址，浏览器会当成外站。
    # 这条必须先判，因为 `///evil.com` 会被 urlparse 解析成 host=""、
    # path="/evil.com"，单看 path 是个合法站内路径，就漏过去了。
    if raw.startswith('//'):
        return url_for('index')

    path = parsed.path or ''

    # 解析出 host 的（绝对 URL）：只接受本站。这里用 netloc 比较是为了让
    # 浏览器正常发送的 `http://host/page` 也能跳回去；判定失败时一律回首页，
    # 不返回那个绝对地址——返回值永远是 path，host 不参与构造，所以即便
    # Host 头被伪造，也不会把外站写进 Location。
    if parsed.netloc and parsed.netloc != request.host:
        return url_for('index')

    if not path.startswith('/'):
        return url_for('index')

    return path + (f'?{parsed.query}' if parsed.query else '')


@app.route('/history')
def history():
    # 快照读：直接遍历 job_results.values() 时，另一线程的裁剪会让这里抛
    # `dictionary changed size during iteration`。而裁剪恰好发生在检索结束时，
    # 正是用户点开 /history 的时刻。
    entries = sorted(
        (r for _, r in _snapshot_results()),
        key=lambda r: r.get('started_at', ''),
        reverse=True,
    )
    return render_template('history.html', entries=entries)


@app.route('/live', methods=['POST'])
def live_start():
    usernames = parse_usernames(request.form)
    if not usernames:
        flash('至少需要输入一个用户名', 'danger')
        return redirect(url_for('index'))

    options = parse_search_options(request.form)
    job_id = start_live_job(usernames, options)
    return redirect(url_for('live_results', job_id=job_id))


@app.route('/live/<job_id>')
def live_results(job_id):
    result = job_results.get(job_id)
    if job_id not in live_jobs and not result:
        flash('扫描会话不存在或已过期。', 'danger')
        return redirect(url_for('index'))

    done_redirect = None
    if result and result.get('status') == 'completed':
        done_redirect = url_for('results', session_id=result['session_folder'])

    return render_template('live.html', job_id=job_id, done_redirect=done_redirect)


# Modified search route
@app.route('/search', methods=['POST'])
def search():
    usernames = parse_usernames(request.form)
    if not usernames:
        flash('至少需要输入一个用户名', 'danger')
        return redirect(url_for('index'))

    # Use a unique key even when searches start in the same clock tick.
    timestamp = uuid.uuid4().hex

    options = parse_search_options(request.form)
    logging.info(
        f"Starting search for usernames: {usernames} with tags: {options['tags']}, "
        f"excluded: {options['excluded_tags']}"
    )

    # Start background job
    background_jobs[timestamp] = {
        'completed': False,
        'thread': Thread(
            target=process_search_task, args=(usernames, options, timestamp)
        ),
    }
    background_jobs[timestamp]['thread'].start()  # type: ignore[union-attr]

    return redirect(url_for('status', timestamp=timestamp))


@app.route('/status/<timestamp>')
def status(timestamp):
    logging.info(f"Status check for timestamp: {timestamp}")

    # Validate timestamp
    if timestamp not in background_jobs:
        flash('无效的检索会话。', 'danger')
        logging.error(f"Invalid search session: {timestamp}")
        return redirect(url_for('index'))

    # Check if job is completed
    if background_jobs[timestamp]['completed']:
        result = job_results.get(timestamp)
        if not result:
            flash('该检索会话没有结果。', 'warning')
            logging.error(f"No results found for completed session: {timestamp}")
            return redirect(url_for('index'))

        if result['status'] == 'completed':
            # Note: use the session_folder from the results to redirect
            return redirect(url_for('results', session_id=result['session_folder']))
        else:
            error_msg = result.get('error', '未知错误。')
            flash(f'检索失败：{error_msg}', 'danger')
            logging.error(f"Search failed for session {timestamp}: {error_msg}")
            return redirect(url_for('index'))

    # If job is still running, show a status page
    return render_template('status.html', timestamp=timestamp)


@app.route('/results/<session_id>')
def results(session_id):
    # Find completed results that match this session_folder.
    # 快照读：这里的 next(生成器) 会逐项推进迭代器，跨字节码——另一线程
    # 裁剪时 pop 会让它抛 `dictionary changed size during iteration`。
    result_data = next(
        (
            r
            for _, r in _snapshot_results()
            if r.get('status') == 'completed' and r.get('session_folder') == session_id
        ),
        None,
    )

    if not result_data:
        flash('该会话没有结果。', 'danger')
        logging.error(f"Results for session {session_id} not found in job_results.")
        return redirect(url_for('index'))

    return render_template(
        'results.html',
        anchor=result_data.get('anchor'),
        usernames=result_data['usernames'],
        graph_file=result_data['graph_file'],
        individual_reports=result_data['individual_reports'],
        # 检索结束时就跑过的中文补检结果；没有就是 None，前端不渲染那块。
        cn_probe=result_data.get('cn_probe'),
        timestamp=session_id.replace('search_', ''),
    )


@app.route('/reports/<path:filename>')
def download_report(filename):
    reports_root = app.config["REPORTS_FOLDER"]
    os.makedirs(reports_root, exist_ok=True)
    try:
        return send_from_directory(reports_root, filename)
    except NotFound:
        return "File not found", 404
    except Exception as e:
        logging.error(f"Error serving file {filename}: {str(e)}")
        return "File not found", 404


@app.route('/api/cn/<job_id>', methods=['POST'])
def cn_probe(job_id):
    """按需重跑中文平台补检。

    Web 界面**不再调用**这个接口：补检已经在检索结束时自动跑过，结果随
    结果页一起渲染（见 `_stream_search` 末尾）。留这个路由是给脚本/命令行
    用的（`curl -X POST localhost:5000/api/cn/<job_id>`）。

    注意补检数量与自动补检保持一致：只看第一个用户名。permute 会生成几十个
    变体，逐个补检会把请求量放大到几百次，而变体本来就不是真实的人。
    """
    result = job_results.get(job_id)
    if not result:
        return {'error': '这次检索没有可用的结果'}, 404

    usernames = (result.get('usernames') or [])[:1]
    if not usernames:
        return {'ok': True, 'items': [], 'notes': ['没有可补检的用户名']}

    try:
        # 和检索共用同一个 Cookie 来源：用户在设置里勾了"从浏览器读取"时，
        # 补检也要用那份，否则会出现"检索带上了 Cookie、补检却说需要登录"。
        browser_jar = None
        if _as_bool(load_settings().get('use_browser_cookies')):
            browser_jar = asyncio.run(_load_browser_jar())

        items, notes = asyncio.run(probe_platforms(usernames, browser_jar))
    except Exception as exc:
        logging.error(f'CN probe failed for {job_id}: {exc}')
        return {'error': f'补检失败：{exc}'}, 502

    return {'ok': True, 'items': items, 'notes': notes}


def claimed_pages_from_report(result: Dict[str, Any], limit: int = 20):
    """从 Web 端的结果结构里取出"已确认账号的主页"。

    注意这里取的是 `individual_reports[*].claimed_profiles`，
    不是 `result['results']` —— **后者在 Web 端不存在**。
    `build_reports()` 返回的是渲染用的结构（`individual_reports` /
    `ai_input` / `found_count`…），原始站点结果没有放进返回值里。
    一开始按 CLI 的 `results` 写，取到的永远是空，症状就是"痕迹检索
    一条都没有、也不报错"。
    """
    pages = []
    seen = set()
    for report in (result.get('individual_reports') or []):
        for item in (report.get('claimed_profiles') or []):
            url = item.get('url') or ''
            if not url.startswith('http'):
                continue
            # API 端点回的是 JSON，抽不出条目，白白消耗一次请求
            host = urlparse(url).netloc.lower()
            if host.startswith('api.') or '/api/' in url:
                continue
            if url in seen:
                continue
            seen.add(url)
            pages.append((str(item.get('site_name') or host), url))
            if len(pages) >= limit:
                return pages
    return pages


@app.route('/api/footprint/<job_id>', methods=['POST'])
def footprint_probe(job_id):
    """按需跑公开痕迹检索。

    为什么是"按需"而不是"检索结束时自动跑"（补检是自动的）：
        补检打的是几个接口，请求量小；痕迹检索会去第三方论坛翻页，
        请求量是它的十倍以上。那种事必须由用户按一下才发生。

    只查第一个用户名，理由同 `cn_probe`：permute 生成的变体不是真实的人，
    逐个深挖会把请求量放大到几百次。

    读页面的边界、请求预算、被拦的处理，全部在 `cn/footprint.py` 里；
    这个路由只负责取输入、调它、把结果递出去。
    """
    result = job_results.get(job_id)
    if not result:
        return {'error': '这次检索没有可用的结果'}, 404

    usernames = (result.get('usernames') or [])[:1]
    if not usernames:
        return {'ok': True, 'summary': None, 'notes': ['没有可检索的用户名']}

    payload = request.get_json(silent=True) or {}
    forums = payload.get('forums') or None
    threads = payload.get('threads') or None
    try:
        budget = int(payload.get('budget') or 60)
    except (TypeError, ValueError):
        budget = 60
    # 上限夹在 1..200：前端传个 100000 进来，等于让用户在不知情的情况下
    # 对着别人服务器打一万次请求。
    budget = max(1, min(budget, 200))

    # 已确认账号的主页：不需要"发现"，结果里就有。不传的话，
    # 用户看到的就只有几个论坛资料页——那点内容没法分析。
    pages = claimed_pages_from_report(result)

    try:
        summary = asyncio.run(_run_footprint(usernames[0], forums, threads, budget, pages))
    except Exception as exc:
        logging.error(f'Footprint search failed for {job_id}: {exc}')
        return {'error': f'痕迹检索失败：{exc}'}, 502

    return {
        'ok': True,
        'summary': summary,
        'text': render_footprint(summary),
        'ai_material': to_ai_material(summary),
    }


async def _run_footprint(username, forums, threads, budget, pages=()):
    import aiohttp

    from maigret.cn.footprint import search_footprints

    # trust_env=False：走干净会话，不继承环境里的代理设置，
    # 与其他执行器（executors/search.py）同一口径。
    async with aiohttp.ClientSession(trust_env=False) as session:
        return await search_footprints(
            username,
            session,
            sites=forums or None,
            seed_urls=threads or (),
            pages=pages,
            max_requests=budget,
        )


if __name__ == '__main__':
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
    )
    debug_mode = os.getenv('FLASK_DEBUG', 'False').lower() in ['true', '1', 't']

    # Host configuration: secure by default
    # Use 127.0.0.1 for local development, 0.0.0.0 only if explicitly set
    host = os.getenv('FLASK_HOST', '127.0.0.1')
    port = int(os.getenv('FLASK_PORT', '5000'))

    app.run(host=host, port=port, debug=debug_mode)
