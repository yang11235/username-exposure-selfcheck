# 上游同步规范（upstream sync）

本仓库基于 [soxoj/maigret](https://github.com/soxoj/maigret)，在 `maigret/cn/` 里叠加中文判定与公开痕迹检索。
上游每 2–3 周发一版、站点库几乎每周更新；本仓库的改动则集中在中文子包、Web 报告与部署脚本。

目标是**可预期地吸收上游的站点数据与判定改进，同时不让中文子包和 Web 定制被反复冲掉**。

---

## 1. 当前关系

- 远端：`origin` = 本仓库（`yang11235/username-exposure-selfcheck`），`upstream` = `https://github.com/soxoj/maigret.git`。
- 历史上分叉是从上游快照复制后重新提交的，**没有共同祖先**；`git blame` 上游代码全指向分叉快照提交，导致无法用普通 merge/rebase 判断"哪些是本地改动"。
- 已通过一次零内容变更的 `git merge -s ours --allow-unrelated-histories upstream/main` 把上游顶端接成第二父提交，恢复祖先关系。此后上游提交可直接 `git log upstream/main..HEAD` / `git log HEAD..upstream/main` 对比。
- 上游 main 上的大量测试（约 80 个）在本仓库被有意裁掉；同步时不要无脑恢复，按第 3 节分层决定。

## 2. 分层策略

按"改一处会牵动多少本地定制"把上游变更分三层，分别对待：

| 层 | 上游路径 | 频率 | 同步方式 | 风险 |
|---|---|---|---|---|
| **数据层** | `maigret/resources/data.json`、`engines`、`tags` | 每周 | 定期整文件取上游，再跑兼容性校验 + 自检 | 低（有脚本兜底） |
| **引擎/判定层** | `maigret/checking.py`、`sites.py`、`result.py`、`executors/`、`ai.py` 等 | 每月 | 按需 cherry-pick 单个提交，必须带上游测试 | 中（`cn/hook.py` 挂在这些接口上） |
| **Web/报告层** | `maigret/web/`、`maigret/report.py`、模板与静态资源 | 按需 | **默认冻结**；只有安全/关键修复才手工移植 | 高（中文报告与 Web 定制密集） |

### 数据层同步（推荐每两周或上游发版时）

```bash
git fetch upstream main
# 只取数据文件，不引入上游其他改动
git checkout upstream/main -- maigret/resources/data.json
python utils/check_upstream_compat.py      # 结构 / 引擎 / 枚举 / overlay 校验
.venv-ai/Scripts/python.exe -m pytest tests/test_cn_schema.py tests/test_cn_overlay.py \
    tests/test_cn_upstream_contract.py -q  # 真实库不变量
python utils/cn_selfcheck.py --write-doc   # 真实站点探测（需网络，失败项按 RULE/ENV 分类）
git commit -am "chore(data): sync upstream data.json"
```

`utils/check_upstream_compat.py` 会拦下这些情况：

- `data.json` 顶层结构变化、缺少 `sites`/`engines`/`tags`；
- 站点引用了不存在的引擎；
- `requestMethod` / `checkType` / `protection` 出现未知取值（上游新增枚举，需要人工确认是否影响 cn 判定）；
- `sites_cn.json` / `overrides.json` 中上游没有的新站点缺少 `urlMain` / `uri_check` 或判据字段。

### 引擎/判定层同步（按需）

```bash
git log --oneline HEAD..upstream/main -- maigret/checking.py maigret/sites.py maigret/result.py maigret/ai.py
git cherry-pick <commit>
.venv-ai/Scripts/python.exe -m pytest tests/test_cn_upstream_contract.py tests/test_cn_verdict.py \
    tests/test_cn_hook.py tests/test_ai.py -q
```

合并前先确认契约测试仍通过——它锁住了 `cn/hook.py` 依赖的上游接口：

- `MaigretSite` 上 `_maigret_to_raw` 读取的 15 个字段（含 `presense_strs` 的拼写）；
- `MaigretSite` 构造参数（`_msite_from_spec` 用到的键）；
- `MaigretDatabase.sites / sites_dict / ranked_sites_dict / load_from_file / load_from_path`；
- `MaigretCheckStatus` 取值与 cn `Status` 的映射；
- `MaigretCheckResult` 可写字段（`reason` / `confidence` / `rate_limited` / `context` / `site_url_user`）；
- `process_site_result` 的签名，以及 `apply_cn_verdict` 的调用位置（必须在上游判定链之后、`extract_ids_data` 之前）。

### Web/报告层（默认冻结）

`maigret/web/app.py`、`ai_summary.py`、`url_anchor.py` 与 `maigret/report.py` 有大量中文报告、AI 摘要、锚点解析定制。
上游的 Web/报告提交默认不合入；确需移植时逐个提交手工改，并跑 `tests/test_web*.py`、`tests/test_cn_report.py`。

## 3. 不要带回的上游内容

分叉有意裁掉或改写的东西，同步时不要恢复：

- `wizard.py`、`docs/source/`（Sphinx 文档树）、`docs/Makefile|make.bat|requirements.txt`；
- snap / pyinstaller / readthedocs / 发布类 workflow；
- `maigret/resources/settings.json`（默认值已内置到 `maigret/settings.py` 的 `DEFAULT_SETTINGS`，不要恢复文件依赖）；
- 上游的 `.po` 翻译树（若未被引用）；
- 约 80 个被裁掉的上游测试：只恢复与本次同步代码直接相关的测试。

## 4. 校验清单（每次同步后必跑）

```bash
# 1) 离线测试（网络相关用例单独排除）
.venv-ai/Scripts/python.exe -m pytest tests/ -q -m "not slow" \
    --ignore=tests/test_maigret.py

# 2) 关键不变量
.venv-ai/Scripts/python.exe -m pytest tests/test_settings_validation.py \
    tests/test_cn_upstream_contract.py tests/test_cn_schema.py tests/test_cn_overlay.py -q

# 3) 数据兼容性与 lint
python utils/check_upstream_compat.py
.venv-ai/Scripts/python.exe -m flake8 --max-line-length 110 --extend-ignore E203 \
    maigret/cn maigret/web utils

# 4) 需要网络时：中文规则真实探测
python utils/cn_selfcheck.py --write-doc
```

`test_maigret.py::test_self_check_db` 与 `test_extract_ids_from_page` 依赖外网，离线环境失败属正常，不算回归。

## 5. 回退

- 数据层：`git revert <sync-commit>` 即可，代码无耦合。
- 判定层：`MAIGRET_CN_VERDICT=0` 可让 cn 判定整体回退到上游逻辑（运行时开关，无需回滚代码）。
- 合并冲突：不要用 `git merge -s ours` 处理日常同步（它只保留本地一侧）；本仓库已恢复祖先关系，普通 merge/cherry-pick 即可。
