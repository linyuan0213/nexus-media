"""
HTML 站点搜索器

通过 lxml HTML 解析 + CSS/XPath 选择器进行站点搜索。
不再依赖 TorrentSpider，是一个自包含的 HTML 抓取实现。

支持两种模式：
- flat（默认）：直接按 list selector 找行，逐行提取字段
- nested（FireFly）：两层结构，外层 container 提供共享字段
"""

import re
import time
from copy import deepcopy
from typing import Any
from urllib.parse import quote

from lxml import etree

import log
from app.domain.browser_operation import BROWSER_METRICS, BrowserOperationContext
from app.domain.media_type_utils import ProviderMediaTypeMapper
from app.domain.media_types import ProviderMediaType
from app.infrastructure.chrome.challenge import has_pending_turnstile, is_challenge
from app.infrastructure.chrome.diagnostics import capture_failure_screenshot
from app.infrastructure.chrome.site_lock import site_serial
from app.infrastructure.chrome.task import browser_task
from app.infrastructure.http import CookieAuth, HttpClient, HttpClientConfig
from app.services.browser_identity_service import resolve_local_site_request_headers, resolve_site_identity
from app.sites.config.site_definition import SiteDefinition
from app.sites.http import site_rate_limit
from app.sites.search.api_searcher import ApiSiteSearcher
from app.sites.search.searchers import _TRANSFORMS, _css_to_xpath, _resolve_jinja
from app.sites.search.timeouts import site_request_timeout
from app.utils.browser_mode import browser_site_key, build_browser_mode, get_chrome_server_url
from app.utils.config_tools import get_proxies


class HtmlSiteSearcher:
    """
    HTML 站点搜索器
    """

    def __init__(self, site_def: SiteDefinition, site_engine, user_config: dict | None = None):
        self._site = site_def
        self._user_config = user_config or {}
        self._site_engine = site_engine
        self.last_error: str = ""
        self._operation_context: BrowserOperationContext | None = None

    def search(
        self,
        keyword: str = "",
        page: int = 0,
        mtype: ProviderMediaType | None = None,
        page_size: int | None = None,
        content_profile: str | None = None,
    ) -> list[dict[str, Any]]:
        if not self._site.html:
            return []
        self.last_error = ""
        self._operation_context = BrowserOperationContext.create("search", self._domain() or self._site.name)
        operation = self._operation_context
        log.info(f"[HtmlSiteSearcher] event=search_start {operation.fields(keyword=keyword, page=page)}")
        is_browse = not keyword
        url = self._build_url(keyword, page, mtype, page_size)
        if not url:
            return []

        budget = site_request_timeout()
        deadline = time.monotonic() + budget

        def remaining() -> float:
            return max(5.0, deadline - time.monotonic())

        html_text = self._fetch_html(url, timeout=max(1, int(remaining())))
        if html_text and is_challenge(html_text):
            BROWSER_METRICS.record_challenge("unknown", solved=False)
        result = self._parse_html(html_text, is_browse=is_browse) if html_text else []
        # 关键词搜索且结果为空：站点搜索表单受 CF/Turnstile 保护（普通 GET 不生效），
        # 走浏览器交互：过盾 → 填词 → 点提交 → 取结果
        # 合法空结果不再触发浏览器表单回退；只有页面缺失或明确处于挑战/内嵌验证时才走表单搜索。
        needs_browser_form = (
            not result
            and keyword
            and bool(self._user_config.get("chrome"))
            and (
                not html_text
                or is_challenge(html_text)
                or has_pending_turnstile(html_text)
                or not self._has_result_structure(html_text)
            )
        )
        if needs_browser_form:
            form_html = self._browser_form_search(keyword)
            if form_html:
                parsed = self._parse_html(form_html, is_browse=False)
                if parsed:
                    result = parsed
        # 仅浏览（无关键词）模式才做"整页浏览器渲染"回退；关键词搜索若回退到
        # 列表页会把首页当搜索结果（假阳性），因此关键词搜索只认表单搜索结果。
        if not result and is_browse and bool(self._user_config.get("chrome")):
            rendered = self._fetch_html(url, force_browser=True)
            if rendered and rendered != html_text:
                retried = self._parse_html(rendered, is_browse=is_browse)
                if retried:
                    result = retried
        log.info(
            f"[HtmlSiteSearcher] event=search_done {operation.fields(keyword=keyword, page=page, results=len(result))}"
        )
        return result

    @staticmethod
    def _cfg_get(cfg, key, default=None):
        if isinstance(cfg, dict):
            return cfg.get(key, default)
        return getattr(cfg, key, default) if hasattr(cfg, key) else default

    def _domain(self) -> str:
        return (self._user_config.get("domain") or self._site.domain or "").rstrip("/")

    def _has_result_structure(self, html_text: str) -> bool:
        """页面是否包含站点配置的搜索结果容器（合法空结果仍有容器）。"""
        if not html_text:
            return False
        try:
            doc = etree.HTML(html_text)
            if doc is None:
                return False
            cfg = self._site.html
            parser_type = self._cfg_get(cfg, "parser_type", "flat")
            torrents_cfg = self._cfg_get(cfg, "torrents", {})
            if parser_type == "nested":
                selector = self._cfg_get(self._cfg_get(torrents_cfg, "container", {}), "selector", "")
            else:
                selector = self._cfg_get(self._cfg_get(torrents_cfg, "list", {}), "selector", "")
            return bool(selector and doc.cssselect(selector))
        except Exception:
            return False

    def _build_url(
        self, keyword: str, page: int, mtype: ProviderMediaType | None, page_size: int | None = None
    ) -> str | None:
        cfg = self._site.html
        if not (isinstance(cfg, dict) or hasattr(cfg, "search")):
            return None

        template_vars = {
            "keyword": keyword or "",
            "page": str(page),
            "page_1": str(int(page) + 1),
        }

        browse_cfg = self._cfg_get(cfg, "browse")
        if not keyword and browse_cfg:
            browse_path = self._cfg_get(browse_cfg, "path", "")
            start = int(self._cfg_get(browse_cfg, "start", 1) or 1)
            browse_vars = {**template_vars, "page": str(int(page) + start)}
            browse_path = (browse_path or "").format(**browse_vars)
            domain = self._domain()
            path_with_slash = f"/{browse_path.lstrip('/')}" if browse_path else ""
            return f"{domain}{path_with_slash}"

        search_cfg = self._cfg_get(cfg, "search", {})
        if not search_cfg:
            return None

        paths = self._cfg_get(search_cfg, "paths", [{"path": "", "method": "get"}]) or []
        path = ""
        for p in paths:
            if isinstance(p, dict):
                path = p.get("path", "")
                break

        path = path.format(**template_vars)

        domain = self._domain()
        params = dict(self._cfg_get(search_cfg, "params", {}) or {})
        params_filled = {}
        for k, v in params.items():
            if isinstance(v, str):
                try:
                    params_filled[k] = v.format(**template_vars)
                except KeyError:
                    params_filled[k] = v
            else:
                params_filled[k] = v

        if mtype:
            for pk in ("cat", "category", "cat_id"):
                if pk in params_filled:
                    params_filled[pk] = ProviderMediaTypeMapper.to_site_cat(mtype)

        # 每页数量：站点参数中存在 page_size/limit/per_page 等键时覆盖为前端选择值
        if page_size:
            for size_key in ("page_size", "pagesize", "per_page", "perpage", "limit"):
                if size_key in params_filled:
                    params_filled[size_key] = int(page_size)

        qs = "&".join(f"{k}={quote(str(v))}" for k, v in params_filled.items() if v)
        path_with_slash = f"/{path.lstrip('/')}" if path else ""
        url = f"{domain}{path_with_slash}"
        if qs:
            url += f"{'&' if '?' in url else '?'}{qs}"
        if not keyword:
            url = re.sub(r"(search|keyword)=[^&]*&?", "", url).rstrip("&").rstrip("?")
            if page >= 0:
                url += f"{'&' if '?' in url else '?'}page={int(page) + 1}"
        return url

    def _browse_url(self) -> str:
        """站点列表页地址：部分 NexusPHP 要求先在列表页完成搜索人机验证."""
        cfg = self._site.html
        browse_cfg = self._cfg_get(cfg, "browse") or {}
        path = self._cfg_get(browse_cfg, "path", "") or ""
        if not path:
            search_cfg = self._cfg_get(cfg, "search", {}) or {}
            paths = self._cfg_get(search_cfg, "paths", []) or []
            if paths and isinstance(paths[0], dict):
                path = paths[0].get("path", "") or ""
        path = (path or "torrents.php").split("?")[0].lstrip("/")
        return f"{self._domain().rstrip('/')}/{path}"

    def _browser_form_search(self, keyword: str) -> str | None:
        """浏览器过盾后重新提交搜索链接，返回结果页 HTML（站点搜索受 CF 保护）."""
        if not keyword or not self._user_config.get("chrome"):
            return None
        server = get_chrome_server_url()
        if not server:
            return None
        domain = self._user_config.get("domain") or self._site.domain or ""
        search_url = self._build_url(keyword, 0, None, None)
        if not search_url:
            return None
        deadline = time.monotonic() + site_request_timeout()

        def remaining() -> float:
            return max(5.0, deadline - time.monotonic())

        # 先用站点首页触发/完成挑战，再在同一会话加载真实搜索 URL。
        base_url = f"{domain.rstrip('/')}/"
        proxies = get_proxies() if self._user_config.get("proxy") else None
        proxy_url = proxies.get("http") if isinstance(proxies, dict) else None
        browser_cfg = build_browser_mode(
            site_info={
                **self._user_config,
                "chrome": True,
                "ua": self._user_config.get("ua"),
                "browser_render": True,
                "browser_persistent": bool(self._user_config.get("browser_persistent", True)),
            },
            site_key=browser_site_key(self._user_config, domain),
            proxy_url=proxy_url,
            render_html=True,
            identity=resolve_site_identity(self._user_config, user_id=self._user_config.get("user_id")),
        )
        session_id = browser_cfg.session_key if browser_cfg and browser_cfg.session_key else domain
        fp_profile_id = browser_cfg.fp_profile_id if browser_cfg else None
        fingerprint = browser_cfg.fingerprint_profile if browser_cfg else "native"
        cookie = self._user_config.get("cookie") or ""

        def _accept_results(html_text: str | None) -> str | None:
            """仅接受'非挑战页且能解析出结果'的 HTML，避免把盾页面当成结果返回."""
            if not html_text:
                return None
            if is_challenge(html_text):
                log.debug(f"[HtmlSiteSearcher]{self._site.name} 仍处于盾挑战页，未过盾")
                return None
            if self._parse_html(html_text, is_browse=False):
                return html_text
            return None

        def _reuse_fetch(session) -> str | None:
            """复用会话 clearance 直接请求搜索链接（锁外，允许并发）."""
            try:
                res = session.fetch(search_url, method="GET")
                body = (res or {}).get("body") or (res or {}).get("html") or ""
                return _accept_results(body)
            except Exception as e:  # noqa: BLE001
                log.debug(f"[HtmlSiteSearcher]{self._site.name} 复用会话请求失败: {e}")
            return None

        operation = self._operation_context or BrowserOperationContext.create("search", domain or self._site.name)
        task = None
        try:
            with browser_task(
                session_id,
                server_url=server,
                user_agent=browser_cfg.user_agent if browser_cfg else None,
                proxy_url=proxy_url,
                fp_profile_id=fp_profile_id,
                fingerprint=fingerprint,
                persist=True,
                navigate_timeout=max(1, int(remaining())),
                challenge_timeout=max(1, int(remaining())),
                timeout=max(1, int(remaining())),
                operation_context=operation,
            ) as task:
                session = task.session
                # 1) 过盾后的并发路径：已有 clearance 时直接请求，无需拿站点锁
                reused = _reuse_fetch(session)
                if reused:
                    return reused
                # 2) 需要过盾：仅此阶段串行（双重检查，避免并发重复过盾）
                with site_serial(session_id):
                    reused = _reuse_fetch(session)
                    if reused:
                        return reused
                    # 首页触发挑战，再在同一临时页请求搜索 URL；页面退出自动关闭 tab。
                    with task.page(base_url, cookie=cookie) as page:
                        page.load(search_url, cookie=cookie, timeout=max(1, int(remaining())))
                        search_html = page.html() or ""
                        accepted = _accept_results(search_html)
                        if accepted:
                            log.info(f"[HtmlSiteSearcher]{self._site.name} 过盾后搜索成功")
                            return accepted
                        # 观众等 NexusPHP 新主题：搜索页会提示“请返回种子列表页
                        # 重新进行验证”，验证组件只在列表页，必须先在列表页过盾。
                        need_list_verify = (
                            "人机验证" in search_html
                            or "验证接口超时" in search_html
                            or not has_pending_turnstile(search_html)
                        )
                        if need_list_verify:
                            list_url = self._browse_url()
                            page.load(list_url, cookie=cookie, timeout=max(1, int(remaining())))
                            list_html = page.html() or ""
                            if has_pending_turnstile(list_html) or "turnstile" in list_html.lower():
                                try:
                                    page.turnstile(timeout=max(1, int(min(90.0, remaining()))))
                                except Exception as e:  # noqa: BLE001
                                    log.debug(f"[HtmlSiteSearcher]{self._site.name} 列表页 Turnstile 失败: {e}")
                                page.load(search_url, cookie=cookie, timeout=max(1, int(remaining())))
                                accepted = _accept_results(page.html())
                                if accepted:
                                    log.info(f"[HtmlSiteSearcher]{self._site.name} 列表页过盾后搜索成功")
                                    return accepted
                        try:
                            page.turnstile(timeout=max(1, int(min(90.0, remaining()))))
                        except Exception as e:  # noqa: BLE001
                            log.debug(f"[HtmlSiteSearcher]{self._site.name} Turnstile 处理失败: {e}")
                        page.load(search_url, cookie=cookie, timeout=max(1, int(remaining())))
                        return _accept_results(page.html())
        except Exception as e:  # noqa: BLE001
            log.warn(f"[HtmlSiteSearcher]{self._site.name} 浏览器搜索失败: {e}")
            if task is not None:
                capture_failure_screenshot(task.session, operation, "search_browser_error")
            return None

    def _fetch_html(self, url, force_browser: bool = False, timeout: float | None = None):
        cookie = self._user_config.get("cookie", "")
        headers = {}
        ua = self._user_config.get("ua", "")
        if ua:
            headers["User-Agent"] = ua
        try:
            headers.update(
                resolve_local_site_request_headers(
                    self._user_config,
                    user_id=self._user_config.get("user_id"),
                    site_type="html",
                )
            )
        except Exception as exc:  # noqa: BLE001
            log.debug(f"[HtmlSiteSearcher]{self._site.name} 同步直连指纹请求头失败: {exc}")
        proxies = get_proxies() if self._user_config.get("proxy") else None
        proxy_url = proxies.get("http") if proxies else None
        engine = self._site_engine
        rate_limiter = getattr(engine, "site_limiter", None)
        rate_limiter_engine = rate_limiter.engine if rate_limiter else None
        rl_kwargs = site_rate_limit.get_rate_limit_kwargs(engine, self._site)
        chrome_enabled = bool(self._user_config.get("chrome"))
        render = bool(self._user_config.get("browser_render"))

        def _request(with_browser):
            # 浏览器模式请求用完即关：非持久会话立即删除，避免 nexus-chrome 会话/标签页堆积
            client = None
            try:
                client = HttpClient(
                    config=HttpClientConfig(
                        proxy_url=proxy_url,
                        browser=with_browser,
                        timeout=timeout or site_request_timeout(),
                    ),
                    rate_limiter=rate_limiter_engine,
                )
                res = client.get(url=url, headers=headers, auth=CookieAuth(cookie) if cookie else None, **rl_kwargs)
                if not res.is_success:
                    self.last_error = f"HTTP {res.status_code}"
                    log.warn(f"[HtmlSiteSearcher]{self._site.name} HTTP {res.status_code}, url={url}")
                    return None
                encoding = self._site.encoding or None
                return res.content.decode(encoding) if encoding else res.text
            except Exception as e:
                self.last_error = f"{type(e).__name__}"
                log.warn(f"[HtmlSiteSearcher]{self._site.name} 请求失败: {e}")
                return None
            finally:
                if client is not None and with_browser is not None:
                    client.close()

        # 站点开启浏览器自动化：直连失败 / 挑战页 / 内嵌 Turnstile 时经 nexus-chrome 渲染再取一次
        html = _request(None) if not force_browser else None
        need_browser = (
            force_browser
            or html is None
            or is_challenge(html)
            or (chrome_enabled and bool(html) and has_pending_turnstile(html))
        )
        if need_browser:
            if not chrome_enabled:
                return html
            browser = build_browser_mode(
                site_info={
                    **self._user_config,
                    "chrome": True,
                    "ua": ua,
                    # 强制/内嵌验证场景需要渲染后再取 DOM（等待 JS/挑战完成）
                    "browser_render": True if (force_browser or has_pending_turnstile(html or "")) else render,
                    "browser_persistent": bool(self._user_config.get("browser_persistent", True)),
                },
                site_key=browser_site_key(self._user_config, self._site.domain or ""),
                proxy_url=proxy_url,
                render_html=render,
                identity=resolve_site_identity(self._user_config, user_id=self._user_config.get("user_id")),
            )
            html = _request(browser)
        return html

    def _parse_html(self, html_text, is_browse=False):
        html_doc = etree.HTML(html_text)
        cfg = self._site.html

        parser_type = self._cfg_get(cfg, "parser_type", "flat")

        if parser_type == "nested":
            return self._parse_nested(html_doc, cfg)
        return self._parse_flat(html_doc, cfg, is_browse=is_browse)

    def _parse_flat(self, html_doc, cfg, is_browse=False):
        torrents_cfg = self._cfg_get(cfg, "torrents", {})

        if is_browse and self._cfg_get(torrents_cfg, "browse_list"):
            list_cfg = self._cfg_get(torrents_cfg, "browse_list", {})
            fields_cfg = self._cfg_get(torrents_cfg, "browse_fields", {})
        else:
            list_cfg = self._cfg_get(torrents_cfg, "list", {})
            fields_cfg = self._cfg_get(torrents_cfg, "fields", {})

        list_selector = self._cfg_get(list_cfg, "selector", "")
        if not list_selector:
            return []

        xpath = _css_to_xpath(list_selector)
        try:
            rows = html_doc.xpath(xpath)
        except Exception:
            rows = []
        # 部分站点行位于 <tbody> 内而选择器写的是 `table > tr`：补一层 tbody 兜底
        if not rows and "> tr" in list_selector and "tbody" not in list_selector:
            try:
                rows = html_doc.xpath(_css_to_xpath(list_selector.replace("> tr", "> tbody > tr", 1)))
            except Exception:
                rows = []
        if not rows and ":has(" not in list_selector:
            try:
                rows = html_doc.cssselect(list_selector)
            except Exception:
                rows = []
        if not rows and ":has(" not in list_selector:
            for fallback_selector in ("table.table-list tr", "table tbody tr"):
                try:
                    candidate = html_doc.cssselect(fallback_selector)
                except Exception:
                    candidate = []
                if candidate:
                    rows = candidate
                    break

        results = []
        for row in rows:
            item = self._extract_fields(row, fields_cfg)
            if item and item.get("title"):
                self._fix_size(item)
                self._normalize_html_result(item)
                results.append(item)
                log.info(
                    f"[HtmlSiteSearcher]{self._site.name} item: title={item.get('title')!r}, "
                    f"size={item.get('size')!r}, seeders={item.get('seeders')!r}, "
                    f"description={item.get('description')!r}"
                )
        return results

    def _normalize_html_result(self, item):
        domain = self._domain()
        for old_key, new_key in [("download", "enclosure"), ("details", "page_url")]:
            if old_key in item and new_key not in item:
                item[new_key] = item.pop(old_key)
        for url_field in ("enclosure", "page_url"):
            val = item.get(url_field, "")
            if val and isinstance(val, str) and not val.startswith("http") and not val.startswith("magnet"):
                if val.startswith("/"):
                    val = f"{domain}{val}"
                else:
                    val = f"{domain}/{val}"
                item[url_field] = val

    def _parse_nested(self, html_doc, cfg):
        torrents_cfg = self._cfg_get(cfg, "torrents", {})
        domain = self._domain()

        container_xpath = self._cfg_get(torrents_cfg, "container_xpath") or '//table[contains(@class, "gm_table")]'
        row_xpath = self._cfg_get(torrents_cfg, "row_xpath") or './/tr[@id="gm_tr_item"]'
        container_fields_cfg = self._cfg_get(torrents_cfg, "container_fields", {}) or {}
        fields_cfg = self._cfg_get(torrents_cfg, "fields", {}) or {}

        containers = html_doc.xpath(container_xpath)
        torrents = []

        template_vars = {"domain": domain}

        for container in containers:
            ct = deepcopy(container)
            container_vals = {}
            for _fname, _fcfg in container_fields_cfg.items():
                container_vals[_fname] = self._extract_nested_value(ct, _fcfg, template_vars, container_vals)
            template_vars.update(container_vals)

            rows = ct.xpath(row_xpath)
            for row in rows:
                rt = deepcopy(row)
                field_vals = dict(container_vals)
                for fname, fcfg in fields_cfg.items():
                    field_vals[fname] = self._extract_nested_value(rt, fcfg, template_vars, field_vals)

                item = {}
                for fname, _ in fields_cfg.items():
                    item[fname] = field_vals.get(fname)

                for cf_name, cf_val in container_vals.items():
                    item[cf_name] = cf_val

                item.setdefault("uploadvolumefactor", 1.0)
                item.setdefault("grabs", "")
                item.setdefault("downloadvolumefactor", 1.0)

                if item.get("title"):
                    self._fix_size(item)
                    self._normalize_html_result(item)
                    torrents.append(item)
                    log.info(
                        f"[HtmlSiteSearcher]{self._site.name} item: title={item.get('title')!r}, "
                        f"description={item.get('description')!r}"
                    )

        return torrents

    @staticmethod
    def _fix_size(item):
        size = item.get("size")
        if size is None:
            return
        if isinstance(size, (int, float)):
            return
        if isinstance(size, str):
            # 同时支持十进制单位 (GB/MB/KB) 和二进制单位 (GiB/MiB/KiB)
            m = re.match(r"([\d,.]+)\s*([KMGT]?i?B)", str(size), re.IGNORECASE)
            if m:
                val = float(m.group(1).replace(",", ""))
                unit = m.group(2).upper()[0]
                multipliers = {"B": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4}
                item["size"] = int(val * multipliers.get(unit, 1))
            else:
                try:
                    item["size"] = int(float(str(size).replace(",", "")))
                except ValueError, TypeError:
                    item["size"] = 0

    def _extract_nested_value(self, element, fcfg, template_vars, field_vals):
        if not isinstance(fcfg, dict):
            return fcfg

        template = fcfg.get("template", "")
        if template:
            tpl_vars = {**template_vars, **field_vals}
            return template.format(**tpl_vars)

        xpath = fcfg.get("xpath", "")
        if not xpath:
            return fcfg.get("default", "")

        els = element.xpath(xpath)
        if not els:
            return fcfg.get("default", "")

        val = None
        if isinstance(els, list):
            if isinstance(els[0], str):
                val = els
            elif hasattr(els[0], "attrib"):
                val = els[0] if len(els) == 1 else els

        if isinstance(val, list) and val and isinstance(val[0], str):
            join_delim = fcfg.get("join", "")
            val = join_delim.join(v.strip() for v in val) if join_delim else val[0]
        elif val is not None and not isinstance(val, list) and hasattr(val, "text"):
            val = (val.text or "").strip()

        replace_map = fcfg.get("replace")
        if replace_map and isinstance(val, str):
            for old, new in (replace_map if isinstance(replace_map, dict) else {}).items():
                val = val.replace(old, new.format(**template_vars))

        filters = fcfg.get("filters")
        if filters and val is not None:
            val = self._apply_html_filters(str(val) if not isinstance(val, str) else val, filters)

        transform = fcfg.get("transform")
        if transform and transform in _TRANSFORMS:
            val = _TRANSFORMS[transform](val)

        if_present = fcfg.get("if_present")
        if if_present is not None:
            val = if_present if val else fcfg.get("default", 1.0)

        return val if val is not None else fcfg.get("default", "")

    def _extract_fields(self, element, fields_cfg):
        first_pass = {}
        for fname, fcfg in fields_cfg.items():
            if not isinstance(fcfg, dict):
                continue
            val = self._extract_field_value(element, fcfg)
            first_pass[fname] = val

        result = {}
        for fname, fcfg in fields_cfg.items():
            if not isinstance(fcfg, dict):
                result[fname] = fcfg
                continue
            text_tpl = fcfg.get("text", "")
            if text_tpl:
                result[fname] = _resolve_jinja(text_tpl, first_pass)
                if fname == "title":
                    t2 = fcfg.get("attribute", "")
                    if t2:
                        raw = self._extract_field_value(
                            element, {"selector": fcfg.get("selector", ""), "attribute": t2}
                        )
                        if raw:
                            result[fname] = raw
                    if result[fname] is None:
                        result[fname] = first_pass.get(fname, "")
            else:
                result[fname] = first_pass.get(fname, "")
        if not result.get("title") and not result.get("title_default"):
            # 通用兜底：大多数 PT 站点详情链接包含 /torrent/ 或 magnet。
            try:
                anchors = element.cssselect('a[href*="/torrent/"]')
            except Exception:
                anchors = []
            for anchor in anchors:
                title = "".join(anchor.xpath(".//text()")).strip()
                href = anchor.get("href") or ""
                if title and href:
                    result["title"] = title
                    result["details"] = href
                    break
        if not result.get("title") and not result.get("title_default"):
            return None
        return result

    def _extract_field_value(self, element, fcfg):
        selector = fcfg.get("xpath") or fcfg.get("selector", "")

        val = None
        if selector:
            if selector.startswith(("//", ".")):
                xpath = selector
            else:
                xpath = _css_to_xpath(selector)
            try:
                els = element.xpath(xpath)
            except Exception:
                els = []
            if not els and not selector.startswith("//") and not selector.startswith("."):
                try:
                    els = element.cssselect(selector)
                except Exception:
                    els = []

            if els:
                attr = fcfg.get("attribute", "")
                contents = fcfg.get("contents", 0)
                remove_sel = fcfg.get("remove", "")

                if attr and hasattr(els[0], "attrib") and attr in els[0].attrib:
                    val = els[0].attrib[attr]
                elif hasattr(els[0], "text"):
                    if len(els) > 1 and not attr:
                        # 多元素且无 attribute：提取所有元素文本并拼接
                        parts = []
                        for el in els:
                            txt = "".join(e for e in el.xpath(".//text()") if e).strip()
                            if txt:
                                parts.append(txt)
                        join_delim = fcfg.get("join", "|")
                        val = join_delim.join(parts)
                    else:
                        if remove_sel:
                            try:
                                for rm_el in els[0].xpath(remove_sel):
                                    if rm_el.text:
                                        els[0].text = (els[0].text or "").replace(rm_el.text, "")
                            except Exception as e:  # noqa: BLE001
                                log.debug(f"[HtmlSiteSearcher]忽略异常: {e}")
                        val = "".join(e for e in els[0].xpath(".//text()") if e).strip()
                        if not val:
                            val = (els[0].text or "").strip()
                        if not val:
                            val = (els[0].text_content() or "").strip() if hasattr(els[0], "text_content") else ""
                        if contents and isinstance(contents, int):
                            lines = val.split("\n")
                            val = lines[contents] if contents < len(lines) else val
                elif isinstance(els, list) and els and isinstance(els[0], str):
                    val = els[0]
                else:
                    val = str(els[0]) if els else None

        case = fcfg.get("case")
        if case:
            for css_class, mapped_val in case.items():
                if css_class == "*":
                    val = mapped_val
                    break
                try:
                    # 支持属性选择器，如 span[alt='Free']
                    attr_m = re.match(r"(\w+)\[(\w+)=['\"](.+?)['\"]\]", css_class)
                    if attr_m:
                        tag, attr, value = attr_m.groups()
                        found = element.xpath(f".//{tag}[@{attr}='{value}']")
                        if found:
                            val = mapped_val
                            break
                        continue

                    # 支持文本包含选择器，如 span:contains('Free')
                    contains_m = re.match(r"(\w*):contains\(['\"](.+?)['\"]\)", css_class)
                    if contains_m:
                        tag, text = contains_m.groups()
                        xpath_expr = (
                            f".//{tag}[contains(text(), '{text}')]" if tag else f".//*[contains(text(), '{text}')]"
                        )
                        found = element.xpath(xpath_expr)
                        if found:
                            val = mapped_val
                            break
                        continue

                    cls_xpath = f".//{css_class.replace('.', '[@class]')}"
                    if element.xpath(cls_xpath):
                        val = mapped_val
                        break
                    attr_xpath = f".//*[@class='{css_class}']"
                    if element.xpath(attr_xpath):
                        val = mapped_val
                        break
                except Exception as e:  # noqa: BLE001
                    log.debug(f"[HtmlSiteSearcher]忽略异常: {e}")
                try:
                    if css_class.startswith("img."):
                        cls = css_class[4:]
                        found = element.xpath(f".//img[contains(@class, '{cls}')]")
                        if found:
                            val = mapped_val
                            break
                except Exception as e:  # noqa: BLE001
                    log.debug(f"[HtmlSiteSearcher]忽略异常: {e}")

        filters = fcfg.get("filters", [])
        if filters and val is not None:
            val = self._apply_html_filters(str(val) if not isinstance(val, str) else val, filters)

        default_val = fcfg.get("default_value", "")
        if val is None and default_val:
            val = _resolve_jinja(default_val, {})

        return val if val is not None else None

    @staticmethod
    def _apply_html_filters(value, filters):
        return ApiSiteSearcher._apply_filters(value, filters)
