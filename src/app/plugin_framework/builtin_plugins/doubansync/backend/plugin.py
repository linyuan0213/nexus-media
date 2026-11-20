"""
DoubanSync Plugin v2
同步豆瓣在看、想看、看过记录，并自动添加订阅
"""

import contextlib
import traceback
from datetime import datetime
from threading import Event, Lock
from typing import Any

from app.domain.enums import SearchType
from app.domain.media_types import ProviderMediaType
from app.infrastructure.cache_system import get_cache_manager
from app.media import meta_info
from app.media.external.douban import DouBan
from app.plugin_framework.context import PluginContext
from app.services.downloader_core import DownloaderCore
from app.services.search_service import Searcher
from app.services.subscribe_service import SubscribeService
from app.utils.json_utils import JsonUtils

_lock = Lock()


class DoubanSyncPlugin:
    """豆瓣同步插件"""

    def __init__(
        self,
        ctx: PluginContext,
        searcher: Searcher,
        downloader: DownloaderCore,
        subscribe: SubscribeService,
        douban: DouBan | None = None,
        cache_ttl: int = 1800,
        fetch_backoff_seconds: int = 300,
    ):
        self.ctx = ctx
        self._douban = douban or DouBan()
        self._searcher = searcher
        self._downloader = downloader
        self._subscribe = subscribe
        self._cache = get_cache_manager().get_or_create(
            f"doubansync:{ctx.plugin_id}", cache_type="memory", maxsize=200, ttl=cache_ttl
        )
        self._cache_ttl = cache_ttl
        self._fetch_backoff = fetch_backoff_seconds
        self._failed_users: set[str] = set()
        self._event = Event()

    def _get_config(self):
        return self.ctx.get_config() or {}

    def _clear_rss_cache(self):
        users = self._get_config().get("users", "")
        if isinstance(users, str):
            users = users.split(",")
        for user in users:
            if user:
                self._cache.delete(self._cache_key("rss", str(user).strip()))

    def on_enable(self):
        self.ctx.info("豆瓣同步插件已启用")
        self.ctx.register_api("subscribe", self._api_subscribe)
        self._start_service()

    def on_disable(self):
        self.ctx.info("豆瓣同步插件已禁用")
        self._event.set()
        self._stop_service()
        self.ctx.unregister_all_apis()

    def on_hook(self, event, data):
        if event == "plugin.config_changed":
            if data.get("plugin_id") == self.ctx.plugin_id:
                self.ctx.info("配置已变更，重载服务")
                self._stop_service()
                self._start_service()
        elif event == "media.douban_sync":
            self._sync()

    def run(self):
        """立即运行同步"""
        self.ctx.info("手动触发豆瓣同步")
        self._sync(manual=True)

    def _start_service(self):
        config = self._get_config()
        enable = config.get("enable", False)
        if not enable:
            return

        self._event.clear()

        sync_type = config.get("sync_type", "0")
        interval = config.get("interval", 0)
        rss_interval = config.get("rss_interval", 0)

        if sync_type == "0" and interval and int(interval) > 0:
            self.ctx.info(f"豆瓣全量同步服务启动，周期：{interval} 小时")
            self.ctx.schedule_interval(
                "sync_full",
                self._sync,
                hours=int(interval),
            )
        elif sync_type == "1" and rss_interval and int(rss_interval) > 0:
            sec = int(rss_interval)
            sec = max(sec, 300)
            self.ctx.info(f"豆瓣近期动态同步服务启动，周期：{sec} 秒")
            self.ctx.schedule_interval(
                "sync_rss",
                self._sync,
                seconds=sec,
            )

    def _stop_service(self):
        for job_id in ["sync_full", "sync_rss", "sync_once"]:
            with contextlib.suppress(Exception):
                self.ctx.remove_schedule(job_id)
        self._event.set()

    def _is_enabled(self) -> bool:
        config = self._get_config()
        return bool(config.get("enable", False) and config.get("users") and config.get("types"))

    def _sync(self, manual=False):
        if not self._get_config().get("enable") and not manual:
            return
        with _lock:
            self._do_sync()

    def _do_sync(self):
        config = self._get_config()
        users = config.get("users", "")
        types = config.get("types", "")
        sync_type = config.get("sync_type", "0")
        days = config.get("days", 30)
        cookie = config.get("cookie", "")
        self._douban.set_cookie(cookie)
        auto_rss = config.get("auto_rss", False)
        recent_days = int(config.get("recent_days") or 7)

        if not users or not types:
            self.ctx.info("豆瓣配置：用户ID或同步类型未配置")
            return

        user_list = users.split(",") if isinstance(users, str) else users
        type_list = types.split(",") if isinstance(types, str) else types

        self.ctx.info(f"同步方式：{'近期动态' if sync_type == '1' else '全量同步'}")

        douban_ids = {}

        for user in user_list:
            if self._event.is_set():
                return
            if not user:
                continue
            if user in self._failed_users:
                self.ctx.warn(f"用户 {user} 近期请求失败，本次跳过")
                continue

            userinfo = self._cache_get_user_info(user)
            if not userinfo:
                self.ctx.warn(f"用户名获取失败，请检查豆瓣ID {user} 是否正确")
                self._failed_users.add(user)
                continue

            user_name = userinfo.get("name", "")

            if sync_type != "1":
                self._sync_full_user(user, user_name, type_list, days, douban_ids)
            else:
                self._sync_rss_user(user, user_name, type_list, recent_days, douban_ids)

        self.ctx.info(f"所有用户解析完成，共获取到 {len(douban_ids)} 个媒体")

        history_data = self._load_history()
        for doubanid, info in douban_ids.items():
            if self._event.is_set():
                return
            self._process_douban_media(doubanid, info, auto_rss, history_data)
        reconcile_days = recent_days if sync_type == "1" else days
        if douban_ids and reconcile_days and int(reconcile_days) > 0:
            self._reconcile_removed(
                history_data,
                {str(item) for item in douban_ids},
                int(reconcile_days),
            )
        self._save_history(history_data)

        self.ctx.info("豆瓣数据同步完成")

    def _cache_key(self, prefix: str, key: str) -> str:
        return f"{prefix}:{key}"

    def _cache_get_user_info(self, user: str) -> Any | None:
        cache_key = self._cache_key("userinfo", user)
        userinfo = self._cache.get(cache_key)
        if userinfo is not None:
            return userinfo
        userinfo = self._douban.get_user_info(userid=user)
        if userinfo:
            self._cache.set(cache_key, userinfo, ttl=self._cache_ttl)
        return userinfo

    def _sync_full_user(self, user, user_name, type_list, days, douban_ids):
        perpage = 15
        for mtype in type_list:
            if not mtype:
                continue
            self.ctx.info(f"开始获取 {user_name or user} 的 {mtype} 数据...")
            start = 0
            while True:
                page = int(start / perpage + 1)
                self.ctx.debug(f"开始解析第 {page} 页数据...")
                try:
                    cache_key = self._cache_key("wish", f"{user}:{mtype}:{start}")
                    items = self._cache.get(cache_key)
                    if items is None:
                        items = self._douban.get_douban_wish(dtype=mtype, userid=user, start=start, wait=True)
                        if items is not None:
                            self._cache.set(cache_key, items, ttl=self._cache_ttl)
                    if not items:
                        self.ctx.warn(f"第 {page} 页未获取到数据")
                        break

                    continue_next = True
                    for item in items:
                        date = item.get("date")
                        if not date:
                            continue_next = False
                            break
                        mark_date = datetime.strptime(date, "%Y-%m-%d")
                        if days and int(days) > 0:
                            if (datetime.now() - mark_date).days >= int(days):
                                continue_next = False
                                break

                        doubanid = item.get("id")
                        if str(doubanid).isdigit():
                            self.ctx.info(f"解析到媒体：{doubanid}")
                            if doubanid not in douban_ids:
                                douban_ids[doubanid] = {"user_name": user_name}

                    if not continue_next:
                        break
                    start += perpage
                except Exception as e:
                    self.ctx.error(f"{user_name or user} 第 {page} 页解析出错：{e}")
                    break

    def _sync_rss_user(self, user, user_name, type_list, recent_days, douban_ids):
        cache_key = self._cache_key("rss", user)
        all_items = self._cache.get(cache_key)
        if all_items is None:
            all_items = self._douban.get_latest_douban_interests(dtype="all", userid=user, wait=True)
            if all_items is not None:
                rss_ttl = max(60, int(self._get_config().get("rss_interval") or 300))
                self._cache.set(cache_key, all_items, ttl=min(self._cache_ttl, rss_ttl))
        if not all_items:
            return
        for mtype in type_list:
            items = [x for x in all_items if x.get("type") == mtype]
            for item in items:
                date = item.get("date")
                if not date:
                    continue
                mark_date = datetime.strptime(date, "%Y-%m-%d")
                if recent_days > 0 and (datetime.now() - mark_date).days > recent_days:
                    continue
                doubanid = item.get("id")
                if str(doubanid).isdigit():
                    self.ctx.info(f"解析到媒体：{doubanid}")
                    if doubanid not in douban_ids:
                        douban_ids[doubanid] = {"user_name": user_name}

    def _process_douban_media(self, doubanid, info, auto_rss, history_data):
        cache_key = self._cache_key("detail", str(doubanid))
        douban_info = self._cache.get(cache_key)
        if douban_info is None:
            gateway = getattr(self.ctx, "metadata_gateway", None)
            if gateway is not None:
                try:
                    record = gateway.lookup("douban", str(doubanid))
                except Exception as exc:  # noqa: BLE001 - 详情失败按无权限处理
                    self.ctx.warn(f"{doubanid} 豆瓣详情查询失败: {exc}")
                    record = None
                if record:
                    douban_info = {
                        "title": record.get("title"),
                        "year": record.get("year"),
                        "intro": record.get("overview"),
                        "cover_url": next(
                            (item.get("url") for item in (record.get("images") or {}).get("poster", [])),
                            "",
                        ),
                        "rating": record.get("ratings") or {},
                        "episodes_count": next(
                            (
                                int(item.get("episode_count") or 0)
                                for item in (record.get("seasons") or [])
                                if int(item.get("episode_count") or 0) > 0
                            ),
                            0,
                        ),
                        "imdbid": (record.get("extra") or {}).get("douban.imdb"),
                        "media_type": record.get("media_type"),
                        "content_profile": record.get("content_profile"),
                    }
                    self._cache.set(cache_key, douban_info, ttl=self._cache_ttl)
        if not douban_info:
            self.ctx.warn(f"{doubanid} 无权限访问，需要配置豆瓣Cookie")
            return

        resolved_type = ProviderMediaType.from_value(str(douban_info.get("media_type") or ""))
        if resolved_type == ProviderMediaType.UNKNOWN:
            resolved_type = ProviderMediaType.SERIES if douban_info.get("episodes_count") else ProviderMediaType.MOVIE
        media_type = resolved_type
        mi = meta_info(title="{} {}".format(douban_info.get("title"), douban_info.get("year") or ""))
        mi.douban_id = doubanid
        mi.type = media_type
        mi.overview = douban_info.get("intro")
        mi.poster_path = douban_info.get("cover_url")
        rating = douban_info.get("rating", {}) or {}
        mi.vote_average = float(rating.get("douban") or rating.get("value") or 0)
        mi.imdb_id = str(douban_info.get("imdbid") or "")
        mi.user_name = info.get("user_name")
        mi.content_profile = str(douban_info.get("content_profile") or "default")

        history = history_data.get(str(doubanid))
        if history and history.get("state") != "NEW":
            self.ctx.info(f"{doubanid} {mi.get_name()} 已处理过(state={history.get('state')})")
            return

        try:
            if auto_rss:
                self.ctx.info(f"{doubanid} {mi.get_name()} 开始自动订阅...")
                self._auto_subscribe_media(mi, history_data=history_data)
            else:
                if history:
                    self.ctx.info(f"{doubanid} {mi.get_name()} 已存在NEW记录，跳过")
                else:
                    self.ctx.info(f"{doubanid} {mi.get_name()} 记录到历史")
                    self._apply_history_update(mi, "NEW", history_data)
        except Exception as e:
            self.ctx.error(f"{doubanid} {mi.get_name()} 处理失败：{e}")

    def _auto_subscribe_media(self, media_info, history_data=None):
        self.ctx.info(f"{media_info.get_name()} 更新到订阅中...")
        try:
            result = self._subscribe.add_rss_subscribe(
                mtype=media_info.type,
                name=media_info.get_name(),
                year=media_info.year,
                channel="auto",
                metadata_ref=f"douban:{media_info.douban_id}",
                provider="douban",
                content_profile=getattr(media_info, "content_profile", None) or "default",
                image=media_info.poster_path,
                in_from=SearchType.DB.value,
            )
            self.ctx.info(f"订阅返回 result={result}")
            code, msg, _ = result
            self.ctx.info(f"订阅返回 code={code}, msg={msg}")
            if code == 0 or code == 9:
                self.ctx.info("code 匹配，准备调用 _update_history")
                self._apply_history_update(media_info, "RSS", history_data or {})
                self._post_subscribe_douban_status(str(media_info.douban_id), media_info.type)
                self.ctx.info("_update_history 调用完成")
            else:
                self.ctx.error(f"{media_info.get_name()} 添加订阅失败：{msg}")
        except Exception as e:
            self.ctx.error(f"_auto_subscribe_media 内部异常: {e}")
            self.ctx.error(traceback.format_exc())

    def _reconcile_removed(self, history_data: dict, current_ids: set[str], days: int) -> None:
        """近期窗口内删除已从豆瓣移除的记录；窗口外保留归档。"""
        now = datetime.now()
        current_time = now.strftime("%Y-%m-%d %H:%M:%S")
        for douban_id, record in list(history_data.items()):
            if str(douban_id) in current_ids:
                record["last_seen"] = current_time
                continue
            seen_text = record.get("last_seen") or record.get("add_time")
            if not seen_text:
                continue
            try:
                seen_at = datetime.strptime(str(seen_text), "%Y-%m-%d %H:%M:%S")
            except ValueError:
                continue
            if (now - seen_at).days > days:
                continue
            history_data.pop(douban_id, None)
            self.ctx.info(f"豆瓣已移除记录，同步删除历史：{record.get('name') or douban_id}")

    def _get_history(self, douban_id: str | None = None) -> Any:
        data = self._load_history()
        if douban_id:
            return data.get(str(douban_id))
        return data

    def _load_history(self) -> Any:
        content = self.ctx.read_data("history.json")
        if content:
            try:
                return JsonUtils.loads(content)
            except Exception:
                self.ctx.warn("history.json 解析失败，将重新创建")
        return {}

    def _save_history(self, data: dict) -> None:
        self.ctx.write_data("history.json", JsonUtils.dumps(data, ensure_ascii=False, indent=2))

    def _update_history(self, media, state: str) -> None:
        self.ctx.info(f"_update_history 开始执行: douban_id={media.douban_id}, state={state}")
        data = self._load_history()
        self.ctx.info(f"_load_history 返回 {len(data)} 条记录")
        self._apply_history_update(media, state, data)
        self.ctx.info("准备保存 history.json")
        self._save_history(data)
        title = media.title or media.get_name()
        self.ctx.info(f"历史记录已更新: {title} [{state}]")

    def _apply_history_update(self, media, state: str, data: dict) -> None:
        key = str(media.douban_id)
        title = media.title or media.get_name()
        media_type = media.type.value if hasattr(media.type, "value") else str(media.type)
        try:
            image = media.get_poster_image()
        except Exception:
            image = media.poster_path or ""
        data[key] = {
            "id": media.douban_id,
            "name": title,
            "year": media.year,
            "type": media_type,
            "rating": media.vote_average,
            "image": image,
            "state": state,
            "add_time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "last_seen": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    def _post_subscribe_douban_status(self, douban_id: str, media_type) -> tuple[bool, str]:
        config = self._get_config()
        mode = str(config.get("post_subscribe_status") or "auto")
        if mode == "none":
            return True, "不修改豆瓣状态"
        if mode not in {"auto", "do", "collect"}:
            mode = "auto"
        interest = mode
        if mode == "auto":
            interest = "do" if media_type == ProviderMediaType.SERIES else "collect"
        ok, msg = self._douban.set_interest(str(douban_id), interest)
        label = "在看" if interest == "do" else "看过"
        self._clear_rss_cache()
        if ok:
            self.ctx.info(f"[doubansync] 豆瓣状态已更新为{label}: {douban_id}")
            return True, f"豆瓣状态已更新为{label}"
        self.ctx.warn(f"[doubansync] 豆瓣状态更新失败({label}): {msg}")
        return False, msg

    def _api_subscribe(self, params: dict) -> dict:
        douban_id = str(params.get("douban_id") or "").strip()
        if not douban_id.isdigit():
            return {"success": False, "message": "无效的豆瓣 ID"}

        history = self._get_history(douban_id) or {}
        state = history.get("state")
        if state == "DOWNLOADED":
            return {"success": True, "state": "DOWNLOADED", "message": "订阅完成"}
        if state == "RSS":
            return {"success": True, "state": "RSS", "message": "已订阅"}

        gateway = getattr(self.ctx, "metadata_gateway", None)
        if gateway is None:
            return {"success": False, "message": "元数据网关不可用"}
        record = gateway.lookup("douban", douban_id)
        if not record or not str(record.get("title") or "").strip():
            return {"success": False, "message": "未解析到可用元数据"}

        title = str(record.get("title")).strip()
        year = record.get("year") or ""
        media_type = ProviderMediaType.from_value(str(record.get("media_type") or ""))
        if media_type == ProviderMediaType.UNKNOWN:
            media_type = (
                ProviderMediaType.SERIES
                if str(history.get("type") or "").lower() in {"tv", "series"}
                else ProviderMediaType.MOVIE
            )
        content_profile = str(record.get("content_profile") or "default")
        image = next(
            (item.get("url") for item in (record.get("images") or {}).get("poster", [])),
            "",
        )

        result = self._subscribe.add_rss_subscribe(
            mtype=media_type,
            name=title,
            year=year,
            channel="auto",
            metadata_ref=f"douban:{douban_id}",
            provider="douban",
            content_profile=content_profile,
            image=image,
            in_from=SearchType.DB.value,
        )
        code, msg, _ = result
        if code not in (0, 9):
            return {"success": False, "message": msg or "添加订阅失败"}

        data = self._load_history()
        record_history = data.get(douban_id)
        if record_history:
            record_history["state"] = "RSS"
            self._save_history(data)
        status_ok, status_msg = self._post_subscribe_douban_status(douban_id, media_type)
        message = msg or "订阅成功"
        if not status_ok:
            message = f"{message}；豆瓣状态更新失败：{status_msg}"
        return {"success": True, "state": "RSS", "message": message}

    def delete_history(self, douban_id: str) -> bool:
        data = self._load_history()
        key = str(douban_id)
        if key in data:
            del data[key]
            self._save_history(data)
            return True
        return False
