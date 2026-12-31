# Maigret 中文增强版：Git 历史、架构演变与历史包袱审计

> 审计对象：`D:/wkb/用户名暴露`（`yang11235/username-exposure-selfcheck`）
> 审计日期：2026-12-31
> 方法：读取全部分支/标签/远程引用的 Git 历史、逐条核对关键提交与 PR 说明、对比上游 `upstream/main` 与分叉 `HEAD`、AST 扫描生产代码引用、核对文档与代码现状。
> 说明：本文只做只读分析，未修改任何业务代码；`git` 引用名以仓库当前配置为准。

---

## 0. 结论摘要

1. **这是一个「无共同祖先」的硬分叉。** 分叉历史只有 28 个线性提交（2026-11-14 起），第一个提交 `5dc24f9` 是一次性导入的压缩快照；`git merge-base HEAD upstream/main` 为空。上游 2,188 个提交、201 次 PR 合并只存在于 `upstream/main` / `upstream-v0.6.7` 等引用里，`git blame` 对上游代码全部指向 `5dc24f9`。这直接导致上游同步只能靠人工比对，且**同步时漏掉了上游新增的测试**（见 §5-C1）。
2. **上游架构的主线是「站点数据外置 + 引擎抽象 + 自动化维护」**：从 Sherlock 继承的 `data.json`（首版 1,376 站）→ 2021 年引擎/报告/执行器成型 → 2024-2026 年 Web、AI、DB 自动更新 → 2026 年下半年靠引擎批量导入把站点库推到 30,945 条。分叉的中文增强（四字段判定、痕迹检索、自查结论）建在这套数据/判定管线之上。
3. **分叉真正有价值的「有意为之」设计**：`maigret/cn/` 纯标准库底座、三级合并（`sites_cn.json > overrides.json > data.json`）、单一接入钩子 `cn/hook.py` + `MAIGRET_CN_VERDICT` 回退开关、只接管人工策展站点的渐进策略、自检把「规则失效 RULE」与「环境受限 ENV」分开、默认关闭的额外网络请求。这些是有明确取舍的，不应在清理中误伤。
4. **最该处理的历史包袱不是「老代码」，而是三类漂移**：
   - **删文件留下的空洞**：分叉删了 `maigret/resources/settings.json`，但上游 12 月同步进来的设置类型校验仍依赖它 → `BUNDLED_OPTION_TYPES` 实际为空，**设置类型校验已静默失效**（`timeout: "abc"` 会被直接应用）。
   - **上游同步只同步源码不同步测试**：84 个上游测试文件缺失（4 个随维护脚本有意删除，约 80 个是上游新增未带入），包括能抓到上述回归的 `test_settings_file_errors.py`。
   - **文档/命名滞后于迁移**：Alexa 已停服、2026-03 已迁到 Majestic Million，但字段名、CLI 帮助、docstring 仍写 Alexa；Sphinx 文档树在 12-29 同步时被重新带回，却已没有构建配置，且大量引用被删除的 snap/pyinstaller/settings.json。
5. **可直接安全移除的低风险项**（详见 §7）：`docs/source/`（57 文件约 1 MB）、`docs/Makefile|make.bat|requirements.txt`、`wizard.py`、两处 Python 3.6/3.9 兼容分支、约 10 个死函数/仅测试引用的函数、`SETTINGS_FILES_PATHS` 中已不存在的路径项、旧版 Web `/search` 流程（需确认无外部调用方）。合计约 1 MB 文档 + 数百行代码，风险低。

---

## 1. 数据范围与基本统计

| 维度 | 上游 `upstream/main` | 本仓库 `HEAD`（`update/v068-cn`） |
|---|---|---|
| 提交数 | 2,188（`v0.6.7` 标签处 1,815） | 28（线性，自 2026-11-14） |
| PR 合并提交 | 201（`v0.6.7` 处 184） | 无 PR 合并，全部直推 main |
| 时间跨度 | 2020-01-08（导入提交）→ 2026-12-28 | 2026-11-14 → 2026-12-31 |
| 站点库 | 30,945 站 / 36 引擎 / 75 标签 | 同左（2026-12-29 同步） |
| 生产 Python | — | 26,377 行（`maigret/` 25,243 + `utils/` 1,066 + `wizard.py` 68） |
| 其中 `maigret/cn/` | 无 | 33 个文件 / 11,599 行（占生产代码约 44%） |
| 测试 | 111 个 `test_*.py` | 52 个（27 个与上游共享，25 个分叉新增） |
| 相对上游的改动 | — | `maigret/` 60 个文件 +16,885/−515；全仓 +36,294/−52,773 |
| 文档 | Sphinx + 多语言 README | 自写中文 docs + 被同步带回的 `docs/source`（57 文件，约 1.03 MB） |

站点库规模演变（`maigret/resources/data.json`）：

| 时间 / 版本 | 站点数 | 说明 |
|---|---:|---|
| 2020-01 首提交 | 1,376 | 继承 Sherlock 的数据文件 |
| v0.1.12（2021-01） | 2,245 | 报告/引擎/激活/提交模式成型期 |
| v0.2.0（2021-05） | 2,327 | 执行器队列、重试、超时稳定期 |
| v0.3.0（2021-06） | 2,567 | 增长放缓 |
| v0.4.0（2022-01） | 2,582 | 基本停滞 |
| v0.5.0（2025-08） | 3,143 | 三年仅增 561 站 |
| v0.6.0（2026-04） | 3,150 | AI、DB 更新、Majestic 迁移前夜 |
| v0.6.7（2026-11-21） | 11,071 | 引擎化批量导入启动 |
| main（2026-12-28） | 30,945 | DiscourseJson/MediaWikiJson/Mastodon 等引擎批量搬迁 |

这张表解释了 2026 年下半年的关键变化：**增长不再靠手写规则，而靠「引擎模板 + 批量导入」**，架构重心从「站点规则」转向「引擎与数据治理」。

---

## 2. 架构演变时间线

### 阶段 0（2020-01）：Sherlock 分支的原始形态
- 首提交 README 明确写着 "This is a sherlock fork"，`maigret/sites.py` 头部仍是 `"""Sherlock Sites Information Module"""`，类名 `SiteInformation`。
- 此时已有 `data.json`（1,376 站）、`sites.py`、`maigret.py`、`notify.py`、`result.py`，单一异步入口，aiohttp 直接发请求。
- **设计基因**：站点数据与代码分离、按用户名并发探测、`claimed/unclaimed` 样本自检——这三条一直保留到今天。

### 阶段 1（2020-12 ~ 2021-06）：产品化与模块拆分
关键提交：`315ecec`/`d389ba9`（站点存储重构与测试）、`e4765d1`（HTML 报告草稿）、`9a51fc3`（xhtml2pdf）、`cb2318a`（激活机制）、`2a07377`（CookieJar 支持，PR #36）、`90135d4`（拆分出 `checking.py` 与 `submit.py`）、`314eb25`（执行器，PR #83）、`5ee91f6`（`--retries`，PR #117）、`2fee65f`（队列 + 超时）、`9b0acc0`（`settings.py` 级联配置）。
- 2021-01-21 起引入「默认引擎」：`5a44ad7` 404 引擎、`b3861e7` 重定向引擎、`cb12b8c` 特殊站点引擎；2021-02-15 `9bc3615` 加 Discourse 引擎与 `--stats`。
- 这一阶段定下了今天代码的骨架：`MaigretSite`/`MaigretDatabase`、`checking.py` 的检查器、`executors.py` 队列、`report.py`、`activation.py`、`errors.py`、`notify.py`。

### 阶段 2（2021-07 ~ 2024-10）：规则维护期，架构基本冻结
- 绝大部分提交是站点增删、误报修复、依赖升级（dependabot 494 次提交）。
- 2022 年 Alexa 排名数据源失效，但字段与排序逻辑未改（为 2026 年的命名债埋下伏笔）。
- 2024-07 `6fb0dc1` 增加用户名排列组合（`permutator.py`）。

### 阶段 3（2024-11 ~ 2025）：重构与质量补课
- `4b13177`（PR #1942）重构自检；`c66d776`（PR #1943）重构并把覆盖率提到 60%。
- `81a817a`（PR #1952）重写 `--submit` 并补测试。
- `88d6849`（PR #1967）新增 Flask Web 前端 `--web`；`c2e3e96`（PR #1975）改进 Web。
- `269d50e`（PR #2458，2026-04）新增数据库自动更新（meta + SHA-256 + 最小版本 + 检查间隔）。

### 阶段 4（2026-03 ~ 2026-12）：引擎化、数据治理与 AI
- `97cc4b4`（PR #2301）：自检改为「默认只报告」，`--auto-disable` 需显式开启；加入诊断工具。
- `b145e7b`（PR #2317）：支持 POST 请求；**排名数据源从 Alexa 迁到 Majestic Million**。
- `b100458`（PR #2529）：AI 分析模式；`5c93b20`（PR #2628）：Cloudflare webgate 绕过；`c7edebb`（PR #2701）：错误检测与用户名抽取重构。
- `d1b8b9f`（PR #2925）：Web 改为 SSE 实时扫描、设置持久化、历史页。
- 引擎收口：`ec72abb`（PR #3089，395 个 Discourse 站迁到 DiscourseJson）、`7269060`（PR #3101，164 个 wiki 迁到 MediaWikiJson）、`334436f`（PR #3121，77 个 Mastodon 实例共用引擎）、`ec39a44`/`cdb7633`/`9063277`（PR #3346/#3347/#3350，清理引擎上冗余的 `checkType` 覆盖）。
- `12dff26`（PR #3948，2026-12-28）：当前上游 main 顶端；`b860265`（PR #3562）新增 `--confidence` 三档置信度。
- 清理类：`3eaec01`（PR #2789，ponytail 审计后删 `extractors.py`/`types.py` 等）、`296daa0`（PR #2796）、`421b04b`（PR #3315）。

### 阶段 5（2026-11-14 ~ 12-31）：中文增强分叉
28 个提交可分为五组：

| 组 | 提交 | 内容 |
|---|---|---|
| 基线与判定层 | `5dc24f9`、`6e513ed` | 导入上游快照；新增 `maigret/cn/`（model/schema/overlay/verdict/scoring/hook）、平台抽取、自查结论、中文 PDF 字体、暗色图谱、CDP Cookie、`utils/cn_selfcheck.py` 与每日 CI |
| 清理与修 bug | `99b7538`、`d26cf3d`、`5f593fa`、`1a59eda`、`0d2f6f4`、`3b546a5`、`07ffac1`、`dfd00c7`、`2a273fe`、`880c3cc` | 删 `--mask`、删 `zh/apply.py` 补丁机制、补回 `ai_prompt.txt`、删上游社区文档/打包配置/维护脚本、删英文 README 与 static 配图、修 Web 四个 bug |
| Cookie 与登录态 | `e9f10db`、`a1555e6`、`46e43b0`、`c03281a`、`489f2e8`、`f93318d` | 扩展导出 httpOnly cookie、批量导入与追踪域名过滤、检测是否「真的登录」、检索后自动中文补检 |
| 公开痕迹检索 | `f4d0819`、`f3a4b35` | `--cn-footprint`、`cn/footprint.py`+`content.py`+`apis.py`、中文规则 32→47 条 |
| 同步上游与 CI 修复 | `9fc7538`、`bc6626d`、`b83f8e5`、`1349539`、`7e1698d`、`6e7df5a`、`381f52a`、`01d46ba` | 同步 v0.6.7（11,071 站）与 main（30,945 站）；修自检依赖导入、Disqus 400 反例、51CTO 200 风控页识别与停用、自检诊断输出 |

---

## 3. 关键 PR / 提交及其架构意义

| PR / 提交 | 日期 | 做了什么 | 为什么重要 |
|---|---|---|---|
| #1942 `4b13177` | 2024-12-07 | 重构自检 | 自检从脚本式逻辑变成可测试方法 |
| #1943 `c66d776` | 2024-12-08 | 重构 + 覆盖率 60% | 为后续大规模改动建立测试网 |
| #1952 `81a817a` | 2024-12-10 | 重写 `--submit` | 新站提交模式可用、有测试 |
| #1967 `88d6849` | 2024-12-16 | 新增 Web 前端 | 从纯 CLI 变成 CLI + Web 双入口 |
| #2301 `97cc4b4` | 2026-03-22 | 自检默认只报告，`--auto-disable` opt-in | 避免自检静默改坏数据库；诊断工具化 |
| #2317 `b145e7b` | 2026-03-24 | POST 支持 + Majestic Million 排名 | 支持现代 JSON 接口；Alexa 停服后的替代 |
| #2458 `269d50e` | 2026-04-04 | DB 自动更新 | 30k 站点库可以独立于发版更新，带哈希校验 |
| #2529 `b100458` | 2026-04-23 | AI 分析模式 | 引入 OpenAI 兼容接口与 `ai.py` |
| #2628 `5c93b20` | 2026-05-09 | Cloudflare webgate 绕过 | 引入 `CloudflareWebgateChecker` |
| #2701 `c7edebb` | 2026-06-07 | 错误检测/用户名抽取重构 | 把 `errors.py` 目录与 `error_detection.py` 编排分开 |
| #2789 `3eaec01` | 2026-06-21 | ponytail 审计后清理 | 上游自己也定期删死代码（`extractors.py`/`types.py`） |
| #2925 `d1b8b9f` | 2026-08-03 | Web 实时扫描（SSE）、设置持久化、历史 | 新 `/live` 流程；旧 `/search` 流程被保留成兼容路径 |
| #2954 `fbda9cd` | 2026-08-11 | 瞬时网络/代理错误重试 | 检查器稳定性 |
| #3089/#3101/#3121 | 2026-09 | DiscourseJson / MediaWikiJson / Mastodon 引擎 | 用引擎去重规则，支撑后续万级站点导入 |
| #3346/#3347/#3350 | 2026-11-10 | 清理引擎条目上的 `checkType` 覆盖 | 让「引擎决定检查方式」成为一致契约 |
| #3419 `a9e87fd` | 2026-11-18 | `db_meta.json` 与 `data.json` 同步 + 下载重试 | 数据更新链路的完整性 |
| #3425/#3427 | 2026-11-18 | 自检禁用标记变更检测、恢复需对照样本 | 防止自检误改/误恢复站点 |
| #3562 `b860265` | 2026-12-10 | `--confidence` 三档置信度 | 分叉同步后与 cn 数值置信度共用同一字段（见 §5-C5） |

分叉侧的关键决策提交：
- `6e513ed`：四字段判定（`e_code`/`e_string`/`m_code`/`m_string`）、三级合并、平台抽取、自查结论。
- `d26cf3d`：删除 `zh/apply.py`——它从 714 行旧基线重放汉化补丁，会静默删掉 6 个新函数；仓库自己就是源码后，这套「给 site-packages 打补丁」的机制已无存在理由。
- `99b7538`：删除 `--mask`——项目不做分享，且只遮 6 类字段、遮不住上游 `ids_data`，是半成品。
- `1a59eda`/`0d2f6f4`：删社区文档、打包配置、维护脚本、英文 README 与 static 配图，明确「GitHub 上只留本项目真正用得着的东西」。
- `5f593fa`：`ai_prompt.txt` 被 `.gitignore` 的 `*.txt` 漏掉，导致 AI 分析必然 `FileNotFoundError`；加例外并补回文件。
- `f4d0819`：公开痕迹检索，默认关闭，只读公开页，带预算与站点间隔。
- `b83f8e5`/`381f52a`/`01d46ba`：自检 CI 的三轮修复（命名空间引导、ENV/RULE 分类、200 风控页识别与诊断）。

---

## 4. 有意为之、且仍然成立的设计

| 设计 | 证据 | 为什么应保留 |
|---|---|---|
| 站点数据外置为 JSON + 引擎模板 | 首提交即 `data.json`；2026 年引擎批量导入使站点 3k→30k | 数据与代码解耦，规则可由非程序员维护，可自动更新 |
| 判定/错误分层 | `error_detection.py` 编排、`errors.py` 文案与阈值、`checking.py` 检查器、`result.py` 状态枚举 | 错误分类可汇总、可测试、可报告 |
| 异步队列执行器 | `executors.py` 中注释详述为何用 `asyncio.wait` 而非 `wait_for`、取消如何传播 | 这些注释是踩坑记录，删除会重新引入超时/取消 bug |
| DB 自动更新带完整性校验 | `db_updater.py`：meta、`data_sha256`、最小版本、24h 间隔、临时文件原子替换 | 30k 站点库独立演进的基础设施 |
| 配置级联与严格校验 | `settings.py`：内置→`/etc`→`~/.maigret`→cwd，类型错误报「哪个文件哪个键」 | 方向正确，但分叉缺失内置文件导致校验失效（§5-B3） |
| Web 实时扫描 | `live_jobs` + SSE + 50 条结果裁剪 + CSRF + 失败/断连处理 | 2026 年 Web 主路径，测试覆盖多 |
| cn 子包「纯标准库底座」 | `model/schema/overlay/verdict/scoring` 不 import aiohttp/上游 | 可在只装 aiohttp 的 CI 里独立测试；`cn_selfcheck.py` 的命名空间引导正是为此 |
| 单一集成钩子 + 回退开关 | `cn/hook.py` 是 `checking.py` 唯一判定入口；`MAIGRET_CN_VERDICT=0/1/all` | 出问题可整体回退；默认只接管人工策展站点，风险可控 |
| 自检区分 RULE 与 ENV | `utils/cn_selfcheck.py`：规则失效才退出码 1；风控/登录/超时记 ENV | 避免「每天都是红的等于没有告警」 |
| 默认关闭的额外请求 | `--cn-footprint` 默认关；`--enrich` 默认关；`--checkpoint` 默认关 | 不改变老用户行为与请求量 |
| 排除表「只标记、不删除」 | `cn/report.py` / `cn/exclusions.py` 注释与实现 | 安全工具不能静默把结果抹掉；每条排除留痕 |

---

## 5. 历史遗留清单

### A. 上游早期设计残留（Sherlock 时代 / 2020-2021）

| 项 | 位置 | 现状与判断 |
|---|---|---|
| 拼写与字段命名 | `data.json` 的 `presenseStrs`、`caseSentitive`（2 处）、`urlMain`、`usernameClaimed` 等 | 2020 年 Sherlock 数据格式的拼写错误；**不能直接改数据键**，解析器与导入器已按此兼容。属于必须保留的「历史协议」 |
| 类级可变默认值 | `sites.py` `MaigretSite` 的 `tags=[]`、`headers={}`、`errors={}` 等类属性 | 实例通常被 `information` 覆盖，但缺省时共享类对象；是早期风格，重构需谨慎 |
| `Mock` 作为生产默认 logger | `checking.py` `CheckerBase.__init__` 的 `Mock()` | 为测试方便引入，生产代码用 `unittest.mock`；可换成轻量空 logger，低优先级 |
| `NOT_SERIALIZABLE_FIELDS` 用 camelCase 名单 | `sites.py`：`engineData`、`requestFuture`、`urlRegexp`、`statedFields`、`unknownFields` 等 | 因 `json` 属性先做 snake→camel 再比对，名字是对的；但依赖字符串而非属性名，易碎 |
| `alexa_rank` 字段名与「Alexa」文案 | `sites.py:118`、`checking.py:1209`、`maigret.py:414`「ranked by Alexa Top」、多处 docstring | 数据源 2026-03 已迁 Majestic Million，但字段名 `alexaRank` 和文案未改；**数据键保留兼容，文案应改** |
| `ProxiedAiohttpChecker` | `checking.py:450` 空子类，`pass` | 代理支持已并入 `SimpleAiohttpChecker`（构造参数 `proxy`），此类别无存在必要 |
| 早期交互脚本 `wizard.py` | 根目录 68 行 | 不在入口点、不在 README、硬编码 `./maigret/resources/data.json`，只被 lint 扫描；CLI 早已覆盖其功能 |
| 旧版 Web `/search` + `/status/<ts>` 流程 | `web/app.py:64` `background_jobs`、`:673` `process_search_task`、`:1296` `/search`、`:1324` `/status`、`status.html` | 2024-12 的第一代流程；2026-08 的 `/live` 是主页实际使用路径，`index.html` 只 POST `/live`。旧流程仅由测试和外部直接 POST 维持；`background_jobs` 保留只是为了让 `/status` 能说「结果没了」 |
| `extract_ids_from_results` | `maigret.py:171` | 注释说明保留为「public mapping API」，但未从 `maigret/__init__.py` 导出、文档未提，仅测试引用；CLI 已改用无损的 `_iter_result_ids` |
| `MaigretSite.stats` 永远被排除序列化 | `sites.py` `NOT_SERIALIZABLE_FIELDS` | 字段仍在类上、几乎无写入点；历史统计字段 |

### B. 平台/环境变迁导致的失效代码

| 项 | 位置 | 证据与影响 |
|---|---|---|
| Python 3.6 兼容分支 | `checking.py:392` `if sys.version_info.minor > 6 and ...` | `pyproject.toml` 要求 `python = "^3.10"`，CI 矩阵 3.10–3.14；条件恒真 |
| Python <3.10 兼容分支 | `maigret.py:1904-1907` `if sys.version_info.minor >= 10: asyncio.run(...) else: get_event_loop()` | 同上，else 分支不可达（且用 `minor` 判断在 Python 4 会出错） |
| 内置 `settings.json` 缺失 | `settings.py:8` `SETTINGS_FILES_PATHS[0]`；`settings.py:188 _read_bundled_types()`；`tests/conftest.py:17`；`docs/deploy.md:368`；`docs/source/settings.rst` | 分叉首快照因 `.gitignore` 的 `settings.json` 规则漏掉该文件，改用 `DEFAULT_SETTINGS` 兜底；12-29 同步进来的上游设置校验仍读该文件，读不到返回 `{}`，**类型校验静默失效**（实测 `Settings().load([file])` 对 `{"timeout":"abc"}` 返回成功并应用）。上游对应测试 `test_settings_file_errors.py` 等未同步，故 CI 未发现 |
| Sphinx 文档树 | `docs/source/` 57 文件约 1.03 MB；`docs/Makefile`、`docs/make.bat`、`docs/requirements.txt` | 分叉 11-15 明确删过 Sphinx/readthedocs；12-29 同步 main 时又带回 `docs/source`，但 `.readthedocs.yaml` 未恢复、CI 无文档构建。内容仍描述 snap/pyinstaller、`resources/settings.json`、上游 `utils/update_site_data.py` 等已删除物 |
| 旧 Web 流程 | 同 §5-A | 上游 2026-08 用 `/live` 替代后未删旧路由，属于「上游遗留 + 分叉保留」 |
| CDP 读取本机 Chrome Cookie 的主路径 | `cn/browser_cookies.py`（318 行）+ `cn/executors/cdp.py`（364 行）+ `cn/executors/browser.py` 中 Cookie 相关部分 | 文档明确：Chrome 136+ 默认用户目录禁止远程调试（实测 157 同样），独立 profile 能连但没有登录态；推荐路径已改为「浏览器扩展导出 cookies.txt 上传」。CDP 仍可用于独立 profile 与 JS 挑战页兜底（`fetch_site_response`），但「一键读取本机已登录 Cookie」的产品承诺已基本失效 |
| XMind 依赖与手写归档规范化 | `report.py` 仍用 `XMind` 包生成，再手工补 `META-INF/manifest.xml` | 不是遗留：`XMind` 依赖仍在使用，`_normalize_xmind_archive` 是为现代阅读器补 manifest 的必要补丁 |

### C. 分叉过程产生的漂移与残留

| 项 | 位置 | 证据与影响 |
|---|---|---|
| **上游测试未同步** | `tests/` | 上游 111 个 `test_*.py`，本仓 52 个（27 共享 + 25 分叉新增）；**84 个上游测试缺失**，其中 4 个随维护脚本删除（`test_generate_changelog`/`test_idempotent_writes`/`test_standalone_wrapper`/`test_workflows`），约 80 个是上游 11-14 之后新增（如 `test_confidence.py`、`test_web_disconnect.py`、`test_settings_file_errors.py`）。同步提交 `bc6626d` 只改了 23 个既有测试文件，未带入新增测试 |
| 设置类型校验失效 | 同 §5-B | 直接的回归，且缺测试保护；优先级最高 |
| 两套 AI 配置加载 | `ai.py`（CLI）与 `web/ai_summary.py`（Web） | Web 版直接读 `~/.maigret/settings.json`，不走 `Settings` 级联；默认模型 `gpt-4o`，而 `settings.py`/CLI 默认 `gpt-5.4`；DeepSeek 端点/模型配对逻辑只存在于 Web 版 |
| 远程排除表是「为不存在的服务写的代码」 | `cn/exclusions.py`（356 行）+ `maigret.py:782` `--cn-exclusions-url` + `load_remote`/缓存 | `DEFAULT_RULES = []`，无内置远程地址，仓库不运营线上服务，README 只写了本地 `--cn-exclusions`；远程下载、缓存 TTL、版本拒绝逻辑当前无数据源 |
| 仅测试/无调用的函数 | 见下表 | 多为重构后遗留，靠测试「续命」 |
| 文档/数字滞后 | README、`docs/deploy.md`、`cn/hook.py`、`cn/__init__.py` | README 写「cn 约 7500 行」实际 11,599；`deploy.md` 写「5000+ 站点」实际 30,945；`hook.py:10` 写「33 个」策展站实际 51 条规则（34 valid）；`cn/__init__.py` 写「上游文件零改动」实际改动了 36 个上游文件 |
| URL 锚点硬编码用户缓存库 | `web/url_anchor.py:12` `Path.home()/".maigret"/"data.json"` | `db_updater._best_local()` 在没有缓存时会回退到内置 `resources/data.json`，但 `url_anchor` 不会；全新安装/`--no-autoupdate` 时 `~/.maigret/data.json` 可能不存在，锚点解析静默失败；也忽略 `--db` 与 Web 的 `MAIGRET_DB_FILE` |
| 置信度字段双类型 | `result.py:130` 与 `:138`（同一字段先 `None` 后被 `confidence` 覆盖）、`checking.py:1192` | 上游是 `"high"/"medium"/"low"` 字符串，cn 是 0–1 浮点；`json()` 里 `confidence` 键重复写入；CLI `--confidence` 帮助仍写三档，但 cn 站会打印数值 |
| 无效/重复清理项 | `web/app.py:230` `UPLOAD_FOLDER='uploads'` 无使用；`sites.py` `_requests_proxies` 等 | 低影响，可顺手清 |

**死函数 / 仅测试引用函数清单**（AST 扫描 + 全仓 grep 核对）：

| 函数 | 位置 | 引用情况 | 建议 |
|---|---|---|---|
| `run_sync` | `cn/footprint.py:1509` | 0 引用（docstring 说给 CLI 用，但 CLI 已直接 await 异步版） | 删除 |
| `close_default_executor` | `cn/executors/browser.py:229` | 0 引用 | 删除（或在应用退出时真正调用） |
| `delete_domain` | `web/cookie_store.py:142` | 仅 1 个测试 | 删除，或接到设置页的「删除域名」按钮 |
| `evidence_to_objects` | `cn/report.py:287` | 仅测试 | 删除（标了「兼容入口」但无内部调用方） |
| `pillow_available` | `cn/identity.py:151` | 仅测试 | 移到测试，或用于能力提示 |
| `validate_sites` / `assert_four_fields` | `cn/schema.py:345/366` | 仅测试 | 若保留为库 API 应在 `cn_import.py` 使用；否则删 |
| `confidence_band` | `cn/scoring.py:142` | 仅测试 | 删除或接入 UI 显示 |
| `looks_like_block_page` | `cn/verdict.py:256` | 仅测试 | 删除或供自检/补检使用 |
| `reset_cache` | `cn/hook.py:63` | 仅测试（测试钩子） | 保留，注释标明 test-only |
| `extract_ids_from_results` | `maigret.py:171` | 仅测试 | 若确为外部 API，导出并写文档；否则删除 |

---

## 6. 「为解决已不存在的问题而引入」的清单

| 机制 | 当初解决的问题 | 为什么问题已不存在 | 处置 |
|---|---|---|---|
| `zh/apply.py` 汉化补丁机 | 上游装在 `site-packages`，需要逐条替换英文 | 仓库自己就是源码，直接改模板/代码；旧基线重放还会删新函数 | **已删**（`d26cf3d`），正确 |
| `--mask` 脱敏 | 截图/分享报告时遮住敏感字段 | 产品决定不分享、不上传；且只遮 6 类字段遮不住 `ids_data` | **已删**（`99b7538`），正确 |
| Python 3.6/3.7/3.9 兼容分支 | 早期支持旧解释器 | `pyproject.toml` 已要求 ≥3.10，CI 3.10–3.14 | 可删（`checking.py:392`、`maigret.py:1904-1907`） |
| Alexa 排名数据源 | 2018-2021 用 Alexa 排名做 top-N | Alexa 2022 停服，2026-03 已迁 Majestic Million | 数据源已换；仅剩字段名/文案/文档待清理 |
| snap / pyinstaller / readthedocs / 发布 workflow | 上游面向多分发渠道 | 分叉明确只提供源码自部署，已删这些 workflow 与打包目录 | 已删；但同步又带回 `docs/source`，应再删或真正启用文档构建 |
| 内置 `settings.json` 默认值 | 上游 2021 起用 JSON 作为出厂默认 | 分叉改为 `DEFAULT_SETTINGS`（代码内默认） | 删掉残留路径引用，或恢复该文件以修复类型校验 |
| CDP 读取本机 Chrome Cookie | 不想手动导出 Cookie | Chrome 136+ 默认 profile 禁止远程调试；独立 profile 无登录态 | 降级为高级选项/删除 Web 开关；保留浏览器执行器的 JS 挑战兜底 |
| 旧 Web `/search` + `/status` | 2024 版无实时进度的扫描流程 | 2026-08 起 `/live` + SSE 取代；首页已不调用旧入口 | 评估外部调用后删除旧路由/全局/模板/测试 |
| `ProxiedAiohttpChecker` | 2021 年代理需要单独检查器类 | `SimpleAiohttpChecker` 已原生支持 `proxy` 参数 | 用 `SimpleAiohttpChecker` 替换 |
| 远程假阳性排除表 | 想不发版就修误报 | 项目不运营线上服务，没有默认 URL/数据；本地表已够用 | 删除或明确标注实验性 |
| `run_sync` | CLI 主流程是同步的 | CLI 已改为 async 调用 | 删除 |
| `extract_ids_from_results` | 递归搜索早期按用户名映射的 API | 已改为 `_iter_result_ids` 保留类型信息 | 决定是否对外保留 |

---

## 7. 可安全移除的历史包袱（分级）

### A 级：低风险，纯删除/几行改动（建议直接做）

| # | 项 | 位置 | 预计影响 | 验证方式 |
|---|---|---|---|---|
| A1 | `docs/source/` + `docs/Makefile` + `docs/make.bat` + `docs/requirements.txt` | 57 文件约 1.03 MB | 无代码依赖；CI 不构建文档；内容已与分叉现状冲突（snap/pyinstaller/settings.json） | `grep -rn docs/source .github` 无引用；删后 `pytest -q` 不受影响 |
| A2 | `wizard.py` | 68 行 | 非入口点、无文档 | 从 lint 命令移除 `wizard.py`，确认无 import |
| A3 | Python 版本分支 | `checking.py:392`、`maigret.py:1904-1907` | 行为不变（条件恒真/不可达） | 跑 `tests/test_cli.py`、`tests/test_checking.py` |
| A4 | 死函数 8 个 | §5-C 表前 8 行 | 无生产调用；删除对应测试或改测试 | 全仓 grep + `pytest tests/test_cn_* tests/test_web.py` |
| A5 | 已不存在的设置路径项 + 过时注释 | `settings.py:8`、`:95` 注释、`conftest.py:17` | 若同时修复 B1，则一并处理 | `Settings()` 导入与 `test_settings.py` |
| A6 | 文案/数字修正 | `maigret.py:414` Alexa；`cn/hook.py:10` 33；README 7500；`deploy.md` 5000+/settings.json 行；`cn/__init__.py`「零改动」 | 仅文档 | `grep -rn` 复核 |

### B 级：需要小改动（建议排期）

| # | 项 | 做法 | 风险点 |
|---|---|---|---|
| B1 | **修复设置类型校验** | 二选一：① 从上游恢复 `maigret/resources/settings.json` 并加 `.gitignore` 例外 `!maigret/resources/settings.json`；② 改为从 `DEFAULT_SETTINGS` 推导 `BUNDLED_OPTION_TYPES`（不依赖文件）。同时把 `test_settings_file_errors.py` 等上游设置测试补回 | 选 ② 更符合分叉「不保留上游冗余文件」的方向；注意 `DEFAULT_SETTINGS` 的 null 值（`cookie_jar_file: None` 等）类型推断 |
| B2 | 统一 AI 配置 | 抽一个 `load_ai_config(settings)`：CLI 用 `Settings`，Web 复用同一函数；默认模型统一（当前 `gpt-4o` vs `gpt-5.4`） | Web 依赖 `~/.maigret/settings.json` 与 `DEEPSEEK_API_KEY` 行为，需保持兼容 |
| B3 | `url_anchor` 使用传入的库路径 | 由 Web 传入 `app.config["MAIGRET_DB_FILE"]` 或复用已加载的 `MaigretDatabase`，去掉 `~/.maigret/data.json` 硬编码 | 需处理缓存失效（mtime）与 30k 站点解析耗时 |
| B4 | 置信度字段类型收敛 | 把 cn 数值放 `confidence_score`（或 `cn_confidence`），`confidence` 只留上游字符串；或统一数值并在报告层格式化 | 影响报告、续跑记录、`--confidence` 输出；需迁移测试 |
| B5 | 清理 `background_jobs` 之外的上游新测试 | 用 `git diff upstream/main` 对比补齐 80 个缺失测试（先补 settings/web/confidence 相关） | 部分测试依赖被分叉删掉的 utils/static，需筛选 |

### C 级：需要产品决策

| # | 项 | 选项 |
|---|---|---|
| C1 | 旧 Web `/search` + `/status` | 若确认无外部脚本调用：删除路由、`background_jobs`、`process_search_task`、`status.html` 与相关测试，`/history` 改读 `job_results`；否则保留并标注 deprecated |
| C2 | CDP 浏览器 Cookie 读取 | ① 保留为「独立 profile / 高级选项」并在 UI 明示限制；② 删除 Web 端「从本机浏览器读取」开关与 `browser_cookies.py`，只留 `cookies.txt` 上传；无论哪种都保留 `cn/executors/browser.py` 的 JS 挑战兜底（`fetch_site_response`） |
| C3 | 远程排除表 | 删除 `--cn-exclusions-url`/`load_remote`/缓存（约 150 行 + 1 个 CLI 开关），或保留但标为 experimental 并补文档 |
| C4 | `docs/source` | 删除（推荐，与分叉定位一致）；或恢复 `.readthedocs.yaml`/文档 CI 并重写与分叉一致的内容 |
| C5 | `cn/importers` | 已被 `docs/cn-rules.md` 记录，保留为离线工具即可，不纳入运行时 |

### 建议执行顺序

1. **P0（正确性）**：B1 + 补上游设置/置信度/Web 测试 → 让 CI 能发现同类回归。
2. **P1（零风险清理）**：A1–A6 → 减少约 1 MB 文档与数百行死代码，消除文档自相矛盾。
3. **P2（一致性）**：B2–B4 → 消除两套 AI 配置、硬编码 DB 路径、双类型置信度。
4. **P3（决策）**：C1/C2/C3/C4。
5. **流程改进**：后续同步上游时保留 Git 祖先（用 `git merge` 或至少 `git subtree`/完整树合并），并把上游新增测试一并带入；否则每次同步都会继续产生「源码新、测试旧、资源缺」的漂移。

---

## 8. 不要误删的「看似遗留」

| 项 | 原因 |
|---|---|
| `data.json` 的 `alexaRank` 键 | 30,945 条数据与上游同步都依赖它；只改展示文案，不要改数据键（除非做兼容双读） |
| `presenseStrs`、`caseSentitive` 等拼写 | 同上，是 Sherlock 以来的事实协议；改键会破坏上游数据合并与导入器 |
| `activation.py` | 2021 年引入，但 2026 年仍被 OnlyFans/Proton 等站使用 |
| `CurlCffiChecker` / `CloudflareWebgateChecker` | 2026 年新能力，仍在 `checking.py` 选择链中使用 |
| `XMind` 依赖与 `_normalize_xmind_archive` | 仍在生成并修复 XMind 报告，非死依赖 |
| `executors.py` 中的长注释 | 记录 `wait` vs `wait_for`、取消传播等真实坑，删注释会重蹈覆辙 |
| `cn/hook.py` 默认只接管策展站点 | 刻意避免 3 万上游站点被更严格的四字段判定大量判 UNKNOWN |
| `MAIGRET_CN_VERDICT=0/1/all` | 一键回退开关，是分叉可维护性的关键 |
| `DEFAULT_SETTINGS["sites_db_path"] == "resources/data.json"` 字面量 | `db_updater.resolve_db_path()` 靠它判断「默认库」；改成绝对路径会跳过自动更新 |
| `settings.py` 的 `/etc/maigret/settings.json` 等路径 | 系统级/用户级/项目级级联是有意设计，只是第一项文件缺失 |
| `--no-recursion`、`--no-extracting` 等否定开关 | 上游既有 CLI 契约，`tests/test_cli.py` 的 `DEFAULT_ARGS` 锚定 |
| `utils/cn_import.py` + `cn/importers/` | 有文档、有测试的离线格式转换工具，不是运行时死代码 |

---

## 9. 附：核对命令

```bash
# 分叉与上游无共同祖先
git merge-base HEAD upstream/main            # 无输出

# 分叉提交（28 个）
git log --oneline 5dc24f9^..HEAD

# 相对上游 main 的差异
git diff --stat upstream/main HEAD
git diff --name-status upstream/main HEAD -- tests | grep '^D' | wc -l   # 84

# 站点库规模
git show upstream/main:maigret/resources/data.json | python -c "import sys,json;print(len(json.load(sys.stdin)['sites']))"

# 设置校验失效（不依赖 maigret 包初始化）
python - <<'EOF'
import importlib.util, os
p=os.path.abspath('maigret/settings.py')
spec=importlib.util.spec_from_file_location('s', p); m=importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
print(os.path.exists(m.SETTINGS_FILES_PATHS[0]), m.BUNDLED_OPTION_TYPES)
EOF
```

---

*本报告基于 2026-12-31 的仓库状态与 `upstream/main`（`12dff26`，2026-12-28）生成。*
