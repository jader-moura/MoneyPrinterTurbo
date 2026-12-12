import base64
import contextlib
import contextvars
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import io
import itertools
import math
import os
import random
import re
import tempfile
import threading
import time
import uuid
import warnings
from pathlib import Path
from typing import Any, Callable, Iterator, List
from urllib.parse import quote_plus, urlencode, urlsplit, urlunsplit

import requests
from loguru import logger

from app.utils.request_logging import trace_http_call
from moviepy.video.io.VideoFileClip import VideoFileClip
from PIL import Image, ImageOps, UnidentifiedImageError

from app.config import config
from app.models import image_style as image_style_model
from app.models.schema import ImageMotion, MaterialInfo, VideoAspect, VideoConcatMode
from app.services import (
    codex_image,
    generation_progress,
    infistar_video,
    jalapeno_video,
    material_cache,
    material_upload,
    metaso_minimax,
    muapi,
    ofox,
    task_artifacts,
    video,
    volcengine_seedance,
)
from app.utils import logging_utils, utils

# Thread-safe counter for API key rotation
_api_key_counter = 0
_api_key_lock = threading.Lock()

# A provider URL can point to an unexpectedly large object or never-ending stream.
# Short stock and generated clips should stay well below this conservative cap.
MAX_VIDEO_DOWNLOAD_BYTES = 512 * 1024 * 1024

# 画面是现画出来的，不是搜出来的。这两种源吃的"关键词"其实是提示词原文，
# 所以上游要给它们一整句画面描述，而不是拿去搜索的短查询。
# These sources draw the picture instead of searching for one, so the
# "keyword" they receive is the prompt itself and wants to be a full visual
# sentence rather than a short search query.
GENERATED_IMAGE_SOURCES = frozenset({"openai_image", "codex_image"})

# 默认保持串行，与旧版行为一致；有需要时可在配置中提高库存素材并发数。
_DEFAULT_MATERIAL_CONCURRENCY = 1


def _get_material_concurrency() -> int:
    try:
        concurrency = int(config.app.get("material_concurrency", _DEFAULT_MATERIAL_CONCURRENCY))
    except (TypeError, ValueError):
        concurrency = _DEFAULT_MATERIAL_CONCURRENCY
    return max(1, min(8, concurrency))


class _OpenAIImageDecodeError(ValueError):
    """表示兼容接口返回的字节无法解码为图片，不包含本地文件写入故障。"""


class OpenAIImagePaidResultError(RuntimeError):
    """A paid image request cannot provide a usable local video material."""


class OpenAIImageUnconfirmedError(OpenAIImagePaidResultError):
    """A paid image request may have succeeded without returning a response."""


class CodexImageMaterialError(OpenAIImagePaidResultError):
    """Stop the image loop while retaining a translatable, sanitized error."""

    def __init__(self, error):
        self.key = error.key
        self.params = error.params
        messages = {
            "codex.image.save_failed": "Could not save the generated Codex image. Generation stopped without retrying.",
            "codex.image.render_failed": "Could not render the generated Codex image. Generation stopped without retrying.",
        }
        super().__init__(messages.get(self.key, str(error)))


def _safe_public_url(value: Any) -> str | None:
    """
    只保留可公开展示的 HTTP(S) 页面地址，并移除查询参数和凭据。

    素材下载地址可能携带 API Key、签名 JWT 或临时 token。任务清单只需要
    帮助用户回到供应商的公开素材页，不应保存鉴权参数；用户信息形式的 URL
    同样拒绝，避免 ``https://user:pass@example.com`` 一类内容落盘。
    """
    if not isinstance(value, str) or not value.strip():
        return None

    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return None
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return None
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", ""))


def _creator_info(value: Any) -> dict[str, str] | None:
    """从不同供应商的作者结构中提取统一的公开字段。"""
    if isinstance(value, str) and value.strip():
        return {"name": value.strip()}
    if not isinstance(value, dict):
        return None

    creator: dict[str, str] = {}
    creator_id = value.get("id")
    creator_name = value.get("name") or value.get("username")
    creator_page = _safe_public_url(
        value.get("url") or value.get("profile_url") or value.get("profile_page")
    )
    if creator_id is not None:
        creator["id"] = str(creator_id)
    if creator_name:
        creator["name"] = str(creator_name)
    if creator_page:
        creator["profile_page"] = creator_page
    return creator or None


def _material_source_record(item: MaterialInfo, local_path: str) -> dict[str, Any]:
    """
    为成功下载的素材生成轻量来源记录。

    ``source_info`` 可能来自缓存，甚至来自外部构造的 ``MaterialInfo``，因此
    不能原样写入。这里按白名单重新构造，只保留公开页面、业务标识和尺寸，
    并只记录本地文件名，避免用户目录或 Docker 挂载路径进入任务文件。
    """
    source = item.source_info if isinstance(item.source_info, dict) else {}
    record: dict[str, Any] = {
        "provider": str(item.provider or source.get("provider") or ""),
        "local_file": Path(local_path).name,
        "duration": int(item.duration),
    }

    search_term = source.get("search_term")
    asset_id = source.get("asset_id")
    source_page = _safe_public_url(source.get("source_page"))
    if isinstance(search_term, str) and search_term.strip():
        record["search_term"] = search_term.strip()
    if asset_id not in (None, ""):
        record["asset_id"] = str(asset_id)
    if source_page:
        record["source_page"] = source_page

    creator = _creator_info(source.get("creator"))
    if creator:
        record["creator"] = creator

    raw_rendition = source.get("rendition")
    if isinstance(raw_rendition, dict):
        rendition = {}
        for field in ("id", "width", "height"):
            value = raw_rendition.get(field)
            if value not in (None, ""):
                rendition[field] = str(value) if field == "id" else value
        if rendition:
            record["rendition"] = rendition
    return record


def _persist_material_sources(
    task_id: str,
    material_sources: list[dict[str, Any]],
) -> None:
    """
    将当前实际下载成功的素材来源补充到任务清单。

    任务记录是辅助能力，不能改变视频下载函数的返回值，也不能因为写盘失败
    中断成片主流程。``patch_script_data`` 会负责原子替换和异常日志；这里仅在
    成功后记录数量，便于确认任务追溯信息是否已经落盘。
    """
    try:
        saved = task_artifacts.patch_script_data(
            task_id,
            material_sources=material_sources,
        )
        if saved:
            logger.info(
                f"saved material source records: "
                f"task_id={task_id}, count={len(material_sources)}"
            )
    except Exception as exc:
        # task_artifacts 自身已经按失败降级设计，这里仍保留最后一道隔离，
        # 防止未来实现调整或目录解析异常意外影响素材下载返回值。
        logger.warning(
            "failed to persist material source records: "
            f"task_id={task_id}, error={type(exc).__name__}, detail={exc}"
        )


def _get_tls_verify() -> bool:
    # 默认开启 TLS 证书校验，防止素材搜索和下载过程被中间人篡改。
    # 仅在企业代理、自签证书等明确需要的场景下，允许用户通过
    # `config.toml` 显式设置 `tls_verify = false` 临时关闭。
    tls_verify = config.app.get("tls_verify", True)
    if isinstance(tls_verify, str):
        tls_verify = tls_verify.strip().lower() not in ("0", "false", "no", "off")

    if not tls_verify:
        logger.warning(
            "TLS certificate verification is disabled by config.app.tls_verify=false. "
            "Only use this in trusted proxy environments."
        )

    return bool(tls_verify)


def get_api_key(cfg_key: str):
    api_keys = config.app.get(cfg_key)
    if not api_keys:
        raise ValueError(
            f"\n\n##### {cfg_key} is not set #####\n\n"
            f"Please set it in the config.toml file: {config.config_file}\n"
        )

    # if only one key is provided, return it
    if isinstance(api_keys, str):
        return api_keys

    global _api_key_counter
    with _api_key_lock:
        _api_key_counter += 1
        return api_keys[_api_key_counter % len(api_keys)]


def _redact_secret(message: str, secret: str) -> str:
    """
    对即将写入日志的异常文本做最小范围脱敏。

    requests 的连接异常可能包含完整请求 URL，而 Pixabay API Key 通过查询
    参数传递。这里同时替换原始值和 URL 编码值，既保留网络错误信息用于排查，
    又避免密钥进入日志文件。
    """
    safe_message = str(message)
    if not secret:
        return safe_message

    safe_message = safe_message.replace(secret, "***")
    encoded_secret = quote_plus(secret)
    if encoded_secret != secret:
        safe_message = safe_message.replace(encoded_secret, "***")
    return safe_message


def _redact_request_error(error: Exception, *secrets: str) -> str:
    """
    保留网络异常的可排查信息，同时移除 API Key 和代理凭据。

    直接只记录异常类型会丢失 DNS、证书、超时等关键上下文；直接记录原始异常
    又可能回显完整请求 URL。统一入口可以让三个素材供应商使用相同脱敏规则。
    """
    safe_message = str(error)
    for secret in secrets:
        safe_message = _redact_secret(safe_message, str(secret or ""))
    for proxy_url in config.proxy.values():
        safe_message = _redact_secret(safe_message, str(proxy_url))
    return safe_message


def _is_cloudflare_challenge(response: requests.Response) -> bool:
    """
    识别 Cloudflare 返回的 HTML Challenge，而不是把它当成 Pixabay JSON。

    Cloudflare 通常会设置 `cf-mitigated: challenge`；部分部署只返回带有
    "Just a moment" 或 challenge-platform 的 HTML，因此保留内容特征兜底。
    响应正文仅在内存中判断，不写入日志，避免记录无价值的大段 HTML。
    """
    headers = getattr(response, "headers", {}) or {}
    if str(headers.get("cf-mitigated", "")).lower() == "challenge":
        return True

    content_type = str(headers.get("content-type", "")).lower()
    if "text/html" not in content_type:
        return False

    body = str(getattr(response, "text", "")).lower()
    return "just a moment" in body or "/cdn-cgi/challenge-platform/" in body


def _stock_search_results(
    provider: str, response: Any, results_key: str
) -> list | None:
    """
    Return the result list of a Pexels or Coverr search response.

    When the search failed, log why and return None. As in the Pixabay search,
    the log gets the status and content type but not the response body, and a
    401 names the setting that holds the rejected key.
    """
    status_code = int(getattr(response, "status_code", 200))
    headers = getattr(response, "headers", {}) or {}
    content_type = str(headers.get("content-type", "")) or "unknown"
    if status_code == 401:
        logger.error(
            f"{provider} rejected the API key: status=401. "
            f"Check {provider}_api_keys in config.toml."
        )
        return None
    if status_code == 429:
        logger.error(
            f"{provider} API rate limit exceeded: "
            f"status=429, retry_after={headers.get('retry-after') or 'unknown'}"
        )
        return None
    if status_code >= 400:
        logger.error(
            f"{provider} search request failed: "
            f"status={status_code}, content_type={content_type}"
        )
        return None
    try:
        body = response.json()
    except ValueError:
        logger.error(
            f"{provider} returned an unexpected non-JSON response: "
            f"status={status_code}, content_type={content_type}"
        )
        return None
    if not isinstance(body, dict) or not isinstance(body.get(results_key), list):
        logger.error(f"{provider} video search returned an unsupported response")
        return None
    return body[results_key]


def _matches_video_aspect(
    width: Any,
    height: Any,
    video_aspect: VideoAspect,
    *,
    is_vertical: Any = None,
) -> bool:
    """
    判断远端素材是否与目标画面方向一致。

    Pexels、Pixabay 和 Coverr 的响应字段并不统一，因此先使用宽高做可靠判断；
    Coverr 部分历史响应缺少尺寸时，再使用明确的 ``is_vertical`` 布尔值兜底。
    无法确认方向的素材直接跳过，避免竖屏任务混入横屏素材并在成片中产生黑边。
    """
    aspect = VideoAspect(video_aspect)
    try:
        normalized_width = int(float(width))
        normalized_height = int(float(height))
    except (OverflowError, TypeError, ValueError):
        normalized_width = 0
        normalized_height = 0

    if normalized_width > 0 and normalized_height > 0:
        if aspect == VideoAspect.portrait:
            return normalized_height > normalized_width
        if aspect == VideoAspect.landscape:
            return normalized_width > normalized_height
        return normalized_width == normalized_height

    if isinstance(is_vertical, bool) and aspect != VideoAspect.square:
        return is_vertical == (aspect == VideoAspect.portrait)
    return False


def _filter_materials_by_aspect(
    items: List[MaterialInfo],
    video_aspect: VideoAspect,
) -> List[MaterialInfo]:
    """
    对缓存结果再次校验方向。

    素材搜索缓存最长保留 24 小时，升级前写入的缓存可能包含方向不匹配的素材。
    在统一缓存入口过滤可以让修复立即生效，也能防御第三方 Provider 或旧缓存
    遗漏远端筛选。无法读取 rendition 尺寸的旧条目按未验证处理并跳过。
    """
    aspect = VideoAspect(video_aspect)
    if aspect == VideoAspect.square:
        # Pixabay 和 Coverr 很少提供原生方形素材。方形输出沿用既有行为，
        # 接受可用候选并交给视频合成阶段裁剪，避免升级后 1:1 任务无素材。
        return list(items)

    filtered_items = []
    for item in items:
        source_info = item.source_info if isinstance(item.source_info, dict) else {}
        rendition = source_info.get("rendition")
        rendition = rendition if isinstance(rendition, dict) else {}
        if _matches_video_aspect(
            rendition.get("width"),
            rendition.get("height"),
            aspect,
        ):
            filtered_items.append(item)
    return filtered_items


def search_videos_pexels(
    search_term: str,
    minimum_duration: int,
    video_aspect: VideoAspect = VideoAspect.portrait,
) -> List[MaterialInfo]:
    aspect = VideoAspect(video_aspect)
    video_width, video_height = aspect.to_resolution()
    api_key = get_api_key("pexels_api_keys")
    headers = {
        "Authorization": api_key,
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36",
    }
    # Build URL
    params = {"query": search_term, "per_page": 20}
    if aspect != VideoAspect.square:
        params["orientation"] = aspect.name
    query_url = f"https://api.pexels.com/v1/videos/search?{urlencode(params)}"
    logger.info(f"searching videos on pexels: term={search_term!r}")

    try:
        r = trace_http_call(
            "GET", requests.get,
            query_url,
            headers=headers,
            proxies=config.proxy,
            verify=_get_tls_verify(),
            timeout=(30, 60),
        )
        videos = _stock_search_results("pexels", r, "videos")
        if videos is None:
            return []
        video_items = []
        # loop through each video in the result
        for v in videos:
            if not isinstance(v, dict):
                continue
            duration = v.get("duration")
            # check if video has desired minimum duration
            if (
                isinstance(duration, bool)
                or not isinstance(duration, (int, float))
                or not math.isfinite(duration)
                or duration < minimum_duration
            ):
                continue
            video_files = v.get("video_files")
            if not isinstance(video_files, list):
                continue
            # Prefer the smallest rendition that can fill the output canvas.
            # Square output can crop either orientation, as other providers do.
            renditions = []
            for video in video_files:
                if not isinstance(video, dict):
                    continue
                try:
                    w = int(video.get("width"))
                    h = int(video.get("height"))
                except (OverflowError, TypeError, ValueError):
                    continue
                video_url = video.get("link")
                if not isinstance(video_url, str) or not video_url:
                    continue
                if (
                    (aspect == VideoAspect.square or _matches_video_aspect(w, h, aspect))
                    and w >= video_width
                    and h >= video_height
                ):
                    renditions.append((w * h, video, w, h, video_url))
            if renditions:
                _, video, w, h, video_url = min(renditions, key=lambda candidate: candidate[0])
                item = MaterialInfo()
                item.provider = "pexels"
                item.url = video_url
                item.duration = duration
                item.source_info = {
                    "provider": "pexels",
                    "search_term": search_term,
                    "asset_id": (
                        str(v.get("id")) if v.get("id") is not None else None
                    ),
                    "source_page": _safe_public_url(v.get("url")),
                    "creator": _creator_info(v.get("user")),
                    "rendition": {
                        "id": (
                            str(video.get("id"))
                            if video.get("id") is not None
                            else None
                        ),
                        "width": w,
                        "height": h,
                    },
                }
                video_items.append(item)
        return video_items
    except Exception as e:
        logger.error(
            "pexels video search failed: "
            f"error={type(e).__name__}, detail={_redact_request_error(e, api_key)}"
        )

    return []


def search_videos_pixabay(
    search_term: str,
    minimum_duration: int,
    video_aspect: VideoAspect = VideoAspect.portrait,
) -> List[MaterialInfo]:
    aspect = VideoAspect(video_aspect)

    video_width, video_height = aspect.to_resolution()

    api_key = get_api_key("pixabay_api_keys")
    # Build URL
    params = {
        "q": search_term,
        "video_type": "all",  # Accepted values: "all", "film", "animation"
        "per_page": 50,
        "key": api_key,
    }
    query_url = f"https://pixabay.com/api/videos/?{urlencode(params)}"
    logger.info(
        f"searching videos on pixabay: term={search_term!r}, "
        f"proxy_enabled={bool(config.proxy)}"
    )

    try:
        r = trace_http_call(
            "GET", requests.get,
            query_url, proxies=config.proxy, verify=_get_tls_verify(), timeout=(30, 60)
        )
        status_code = int(getattr(r, "status_code", 200))
        headers = getattr(r, "headers", {}) or {}
        content_type = str(headers.get("content-type", ""))
        retry_after = headers.get("retry-after")
        cf_ray = headers.get("cf-ray")

        if _is_cloudflare_challenge(r):
            logger.error(
                "pixabay search was blocked by a Cloudflare challenge: "
                f"status={status_code}, cf_ray={cf_ray or 'unknown'}. "
                "Check the server network or proxy, or use Pexels/Coverr instead."
            )
            return []

        if status_code == 429:
            logger.error(
                "pixabay API rate limit exceeded: "
                f"status=429, retry_after={retry_after or 'unknown'}"
            )
            return []

        if status_code >= 400:
            logger.error(
                "pixabay search request failed: "
                f"status={status_code}, content_type={content_type or 'unknown'}"
            )
            return []

        try:
            response = r.json()
        except ValueError:
            logger.error(
                "pixabay returned an unexpected non-JSON response: "
                f"status={status_code}, content_type={content_type or 'unknown'}"
            )
            return []

        video_items = []
        if not isinstance(response, dict) or not isinstance(
            response.get("hits"), list
        ):
            logger.error("pixabay video search returned an unsupported response")
            return video_items
        videos = response["hits"]
        # loop through each video in the result
        for v in videos:
            if not isinstance(v, dict):
                continue
            duration = v.get("duration")
            # check if video has desired minimum duration
            if (
                isinstance(duration, bool)
                or not isinstance(duration, (int, float))
                or not math.isfinite(duration)
                or duration < minimum_duration
            ):
                continue
            video_files = v.get("videos")
            if not isinstance(video_files, dict):
                continue
            # loop through each url to determine the best quality
            for video_type, video in video_files.items():
                if not isinstance(video, dict):
                    continue
                try:
                    w = int(video["width"])
                    h = int(video["height"])
                except (KeyError, OverflowError, TypeError, ValueError):
                    continue
                video_url = video.get("url")
                if not isinstance(video_url, str) or not video_url:
                    continue
                # Pixabay 很少返回原生方形视频；1:1 输出继续接受满足分辨率的
                # 候选并由合成阶段裁剪。横竖屏则必须严格匹配目标方向。
                orientation_matches = aspect == VideoAspect.square or (
                    _matches_video_aspect(w, h, aspect)
                )
                if orientation_matches and w >= video_width and h >= video_height:
                    item = MaterialInfo()
                    item.provider = "pixabay"
                    item.url = video_url
                    item.duration = duration
                    item.source_info = {
                        "provider": "pixabay",
                        "search_term": search_term,
                        "asset_id": (
                            str(v.get("id")) if v.get("id") is not None else None
                        ),
                        "source_page": _safe_public_url(v.get("pageURL")),
                        "creator": _creator_info(
                            {
                                "id": v.get("user_id"),
                                "name": v.get("user"),
                            }
                        ),
                        "rendition": {
                            "id": video_type,
                            "width": w,
                            "height": video.get("height"),
                        },
                    }
                    video_items.append(item)
                    break
        return video_items
    except Exception as e:
        error_message = _redact_request_error(e, api_key)
        logger.error(
            "pixabay search request failed: "
            f"error={type(e).__name__}, detail={error_message}"
        )

    return []


def search_videos_coverr(
    search_term: str,
    minimum_duration: int,
    video_aspect: VideoAspect = VideoAspect.portrait,
) -> List[MaterialInfo]:
    """
    Coverr (https://coverr.co) - free HD/4K stock videos,
    subject to Coverr license terms (https://coverr.co/license).

    Coverr API notes (based on official docs at api.coverr.co/docs/):
      - 鉴权: Authorization: Bearer <api_key>
      - 搜索端点: GET /videos?query=...,响应结构 {"hits": [...], ...}
      - 加 ?urls=true 在搜索响应里直接返回 mp4 直链
      - URL 是 signed JWT(绑定 API key,无过期时间)
      - Coverr 支持通过 filter=is_vertical:true/false 筛选横竖屏素材；
        响应返回后仍根据 max_width/max_height 或 is_vertical 做本地校验
      - duration 字段同时存在 number 和 string 两种形态,本函数都接受

    本函数使用 urls.mp4_download 字段作为下载地址 —— 按 Coverr 官方文档
    (https://api.coverr.co/docs/videos/#download-a-video) 的说法,
    GET 这个 URL 本身就被 Coverr 当作一次合法的 download 事件计入统计,
    无需再调用 PATCH /videos/:id/stats/downloads。
    """
    aspect = VideoAspect(video_aspect)
    api_key = get_api_key("coverr_api_keys")
    headers = {"Authorization": f"Bearer {api_key}"}
    params = {
        "query": search_term,
        "page_size": 20,
        "urls": "true",
        "sort": "popular",
    }
    # 服务端方向筛选可以直接从完整搜索结果中返回目标素材，避免先取热门结果再
    # 本地过滤导致竖屏候选为空。方形素材没有对应布尔条件，继续依赖本地宽高校验。
    if aspect == VideoAspect.portrait:
        params["filter"] = "is_vertical:true"
    elif aspect == VideoAspect.landscape:
        params["filter"] = "is_vertical:false"
    query_url = f"https://api.coverr.co/videos?{urlencode(params)}"
    logger.info(f"searching videos on coverr: term={search_term!r}")

    try:
        r = trace_http_call(
            "GET", requests.get,
            query_url,
            headers=headers,
            proxies=config.proxy,
            verify=_get_tls_verify(),
            timeout=(30, 60),
        )
        hits = _stock_search_results("coverr", r, "hits")
        if hits is None:
            return []
        video_items: List[MaterialInfo] = []

        for v in hits:
            if not isinstance(v, dict):
                continue
            # duration 在不同响应里可能是 number(11.625) 或 string("10.500000")
            try:
                duration = int(float(v.get("duration") or 0))
            except (OverflowError, TypeError, ValueError):
                continue
            if duration < minimum_duration:
                continue

            video_id = v.get("id")
            urls = v.get("urls")
            if not isinstance(urls, dict):
                continue
            mp4_download_url = urls.get("mp4_download")
            if (
                not video_id
                or not isinstance(mp4_download_url, str)
                or not mp4_download_url
            ):
                continue
            if aspect != VideoAspect.square and not _matches_video_aspect(
                v.get("max_width"),
                v.get("max_height"),
                aspect,
                is_vertical=v.get("is_vertical"),
            ):
                continue

            item = MaterialInfo()
            item.provider = "coverr"
            item.url = mp4_download_url
            item.duration = duration
            item.source_info = {
                "provider": "coverr",
                "search_term": search_term,
                "asset_id": str(video_id),
                "source_page": _safe_public_url(v.get("canonical_url") or v.get("url")),
                "creator": _creator_info(v.get("creator") or v.get("author")),
                "rendition": {
                    "id": "mp4_download",
                    "width": v.get("max_width"),
                    "height": v.get("max_height"),
                },
            }
            video_items.append(item)
        return video_items
    except Exception as e:
        logger.error(
            "coverr video search failed: "
            f"error={type(e).__name__}, detail={_redact_request_error(e, api_key)}"
        )

    return []


# WaveSpeed AI (https://wavespeed.ai) 通过文生视频模型按脚本关键词直接生成素材，
# 与三个库存素材源共用 MaterialInfo 结果结构和后续下载、剪辑流程。
WAVESPEED_API_BASE_URL = "https://api.wavespeed.ai/api/v3"
WAVESPEED_DEFAULT_T2V_MODEL = "bytedance/seedance-2.0-fast/text-to-video"
WAVESPEED_POLL_INTERVAL_SECONDS = 2.0
WAVESPEED_RUN_TIMEOUT_SECONDS = 600.0
# 默认模型 bytedance/seedance-2.0-fast/text-to-video 只接受 4-15 秒；超出
# 范围的请求会被 API 直接拒绝。WebUI 默认片段时长是 3 秒，因此必须在提交
# 前收敛到模型支持区间，多出的时长由现有剪辑流程按片段时长裁掉。
WAVESPEED_MIN_DURATION_SECONDS = 4
WAVESPEED_MAX_DURATION_SECONDS = 15
# 三个失败态语义不同（模型报错 / 用户取消 / 平台超时），但对素材流程都意味着
# 本关键词没有产物，统一按空结果处理，交给上层跳过该片段继续生成。
WAVESPEED_FAILURE_STATUSES = frozenset({"failed", "cancelled", "timeout"})
# 与 WaveSpeed 官方 Python SDK / n8n 节点保持同一口径：429 与 5xx 属于临时
# 故障，值得有限次退避重试；4xx 是明确的客户端错误，快速失败。
WAVESPEED_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
# 单次轮询允许的连续临时失败次数。一次不走运的 GET 不能让已经计费的任务失联。
WAVESPEED_MAX_POLL_RETRIES = 5
# 线性退避基数，第 n 次重试等待 base * n 秒。
WAVESPEED_RETRY_BASE_SECONDS = 1.0
# 产物下载失败时对同一个签名地址的重试次数。素材已经付费生成，优先重试原
# 地址，不能因为一次下载抖动就重新提交一次付费生成任务。
WAVESPEED_MAX_DOWNLOAD_RETRIES = 2


class WaveSpeedUnconfirmedTaskError(RuntimeError):
    """
    付费生成任务已提交，但最终状态无法在本地确认。

    这类异常绝不等价于“该任务失败、可以重来”：远端任务可能仍在运行或已经
    完成并计费。素材流程必须就此停止，不再为后续关键词提交新的付费任务，
    并把已提交的 prediction id 传给任务状态供人工找回。
    """

    def __init__(self, message: str, prediction_id: str = ""):
        super().__init__(message)
        self.prediction_id = prediction_id


class WaveSpeedDownloadError(RuntimeError):
    """A paid prediction completed, but its video could not be saved locally."""

    def __init__(self, message: str, prediction_id: str = ""):
        super().__init__(message)
        self.prediction_id = prediction_id


def _wavespeed_status_code(response: Any) -> int:
    """读取响应状态码；测试替身或异常对象缺少该字段时按 200 处理。"""
    try:
        return int(getattr(response, "status_code", 200))
    except (TypeError, ValueError):
        return 200


def _is_wavespeed_retryable_error(error: Exception) -> bool:
    """
    判断轮询异常是否值得重试。

    连接、超时一类网络异常没有状态码，按临时故障处理；带状态码的响应只在
    429 和 5xx 时重试，与官方 SDK 的重试集合保持一致。
    """
    if isinstance(
        error,
        (
            requests.exceptions.ConnectionError,
            requests.exceptions.Timeout,
            requests.exceptions.ChunkedEncodingError,
        ),
    ):
        return True
    response = getattr(error, "response", None)
    if response is not None:
        return _wavespeed_status_code(response) in WAVESPEED_RETRYABLE_STATUS_CODES
    return False


def _wavespeed_duration_bounds() -> tuple[int, int]:
    """
    返回当前模型支持的生成时长区间（秒）。

    默认区间对应默认 Seedance 模型；用户切换到其它文生视频模型时，可以在
    配置中同步调整区间。任何异常配置都退回默认值，并保证 min <= max，
    避免把用户输入变成必然失败的远端请求。
    """

    def read_bound(key: str, fallback: int) -> int:
        try:
            value = int(config.app.get(key, fallback))
        except (TypeError, ValueError):
            return fallback
        return value if value >= 1 else fallback

    min_duration = read_bound("wavespeed_min_duration", WAVESPEED_MIN_DURATION_SECONDS)
    max_duration = read_bound("wavespeed_max_duration", WAVESPEED_MAX_DURATION_SECONDS)
    return min_duration, max(max_duration, min_duration)


def generate_videos_wavespeed(
    search_term: str,
    minimum_duration: int,
    video_aspect: VideoAspect = VideoAspect.portrait,
) -> List[MaterialInfo]:
    """
    用 WaveSpeed 文生视频模型为一个脚本关键词生成一段素材。

    与库存素材源的 search_videos_* 保持同一签名和空列表失败约定，
    使其可以直接接入 ``download_videos`` 的通用下载与时长核算流程。
    ``minimum_duration`` 在生成语境下就是目标片段时长（秒）。
    """
    aspect = VideoAspect(video_aspect)
    video_width, video_height = aspect.to_resolution()
    api_key = get_api_key("wavespeed_api_keys")
    model_id = (
        str(
            config.app.get("wavespeed_text_to_video_model", "")
            or WAVESPEED_DEFAULT_T2V_MODEL
        )
        .strip()
        .strip("/")
    )
    headers = {"Authorization": f"Bearer {api_key}"}
    requested_duration = max(int(minimum_duration), 1)
    min_duration, max_duration = _wavespeed_duration_bounds()
    duration = min(max(requested_duration, min_duration), max_duration)
    if duration != requested_duration:
        # 生成比请求更长不会影响成片：剪辑流程仍按片段时长裁剪；生成比请求
        # 更短的情况只发生在请求超过模型上限时，此时也只能收敛到上限。
        logger.info(
            f"wavespeed clip duration clamped to model-supported range: "
            f"requested={requested_duration}s, using={duration}s "
            f"(supported {min_duration}-{max_duration}s)"
        )
    payload = {
        "prompt": search_term,
        "aspect_ratio": aspect.value,
        "duration": duration,
    }
    logger.info(
        f"generating video on wavespeed: model={model_id}, "
        f"term={search_term!r}, duration={duration}s"
    )

    # 提交 POST 绝不自动重试：请求可能已经在远端创建了付费任务，重发会造成
    # 重复生成和重复扣费（与官方 SDK 的 submission 策略一致）。
    generation_progress.submitting("wavespeed")
    try:
        submit_response = trace_http_call(
            "POST", requests.post,
            f"{WAVESPEED_API_BASE_URL}/{model_id}",
            json=payload,
            headers=headers,
            proxies=config.proxy,
            verify=_get_tls_verify(),
            timeout=(30, 60),
        )
    except Exception as e:
        # 没有收到响应并不代表任务没有创建。此时状态不明，必须终止整个生成
        # 流程，而不是继续为下一个关键词提交新的付费任务。
        raise WaveSpeedUnconfirmedTaskError(
            "wavespeed submission did not return a response, the task may "
            "already exist remotely: "
            f"error={type(e).__name__}, detail={_redact_request_error(e, api_key)}"
        ) from e

    submit_status = _wavespeed_status_code(submit_response)
    if submit_status >= 500:
        # 5xx 可能发生在任务创建之后，无法判断是否已经计费。
        raise WaveSpeedUnconfirmedTaskError(
            f"wavespeed submission failed with HTTP {submit_status}, "
            "the task may already exist remotely"
        )
    try:
        submit_body = submit_response.json()
    except Exception as e:
        if 400 <= submit_status < 500:
            # 网关或鉴权层返回的 4xx 可能是纯文本/HTML。4xx 仍是明确拒绝，
            # 远端没有创建任务，不能误报为“可能已计费”而终止整个任务。
            logger.error(
                "wavespeed video generation request rejected: "
                f"http_status={submit_status}, unreadable body: {type(e).__name__}"
            )
            return []
        raise WaveSpeedUnconfirmedTaskError(
            "wavespeed submission returned an unreadable response, the task "
            f"may already exist remotely: error={type(e).__name__}"
        ) from e

    submit_data = submit_body.get("data") if isinstance(submit_body, dict) else None
    if not isinstance(submit_body, dict) or submit_body.get("code") != 200:
        # 4xx 与业务错误码是明确的拒绝，远端没有创建任务，也就不存在重复
        # 计费风险，按现有素材源约定返回空结果并继续。
        logger.error(
            "wavespeed video generation request rejected: "
            f"http_status={submit_status}, "
            f"code={submit_body.get('code') if isinstance(submit_body, dict) else None}, "
            f"detail={_redact_secret(str((submit_body or {}).get('message') or ''), api_key)}"
        )
        return []
    prediction_id = (
        str(submit_data.get("id") or "") if isinstance(submit_data, dict) else ""
    )
    if not prediction_id:
        # 提交被接受但没拿到 ID：任务可能已经存在却无法追踪，不能继续下单。
        raise WaveSpeedUnconfirmedTaskError(
            "wavespeed accepted the submission without returning a prediction id"
        )
    # 生成任务提交成功即产生远端计费副作用，先落日志记录任务 ID，
    # 即使后续轮询失败，用户仍能凭 ID 在 WaveSpeed 控制台找回产物。
    logger.info(f"wavespeed prediction created: id={prediction_id}")

    result_data = _wait_for_wavespeed_prediction(
        prediction_id=prediction_id,
        headers=headers,
        api_key=api_key,
    )
    if result_data is None:
        return []

    try:
        video_items = []
        outputs = result_data.get("outputs")
        for output in outputs if isinstance(outputs, list) else []:
            # 产物 URL 是带签名的临时下载地址，必须整体保留（不能剥离查询参
            # 数），因此不写入 source_info，只用于随后的立即下载。
            if not isinstance(output, str) or not output.startswith(
                ("http://", "https://")
            ):
                continue
            item = MaterialInfo()
            item.provider = "wavespeed"
            item.url = output
            item.duration = duration
            item.source_info = {
                "provider": "wavespeed",
                "search_term": search_term,
                "asset_id": prediction_id,
                "rendition": {
                    "id": None,
                    "width": video_width,
                    "height": video_height,
                },
            }
            video_items.append(item)
        if not video_items:
            logger.error(
                "wavespeed prediction completed without downloadable outputs: "
                f"id={prediction_id}"
            )
        return video_items
    except Exception as e:
        # 产物已经生成并计费，这里的异常只可能来自本地解析。记录后按空结果
        # 返回，让上层跳过该片段，但任务状态本身是确定的，可以继续后续片段。
        logger.error(
            "wavespeed output parsing failed: "
            f"id={prediction_id}, error={type(e).__name__}, "
            f"detail={_redact_request_error(e, api_key)}"
        )

    return []


def _wait_for_wavespeed_prediction(
    *,
    prediction_id: str,
    headers: dict,
    api_key: str,
) -> dict | None:
    """
    轮询同一个 prediction id 直到出现确定结果。

    返回 ``completed`` 的 data；远端明确失败（failed / cancelled / timeout）
    时返回 None，表示该任务已经结束、可以安全地继续后续片段。临时故障按
    线性退避重试同一个 ID，绝不重新提交任务；状态始终无法确认时抛出
    :class:`WaveSpeedUnconfirmedTaskError`，由调用方终止整个生成流程。
    """
    deadline = time.monotonic() + WAVESPEED_RUN_TIMEOUT_SECONDS
    generation_progress.remote("wavespeed", prediction_id)
    consecutive_failures = 0
    while True:
        try:
            response = trace_http_call(
                "GET", requests.get,
                f"{WAVESPEED_API_BASE_URL}/predictions/{prediction_id}/result",
                headers=headers,
                proxies=config.proxy,
                verify=_get_tls_verify(),
                timeout=(30, 60),
            )
            status_code = _wavespeed_status_code(response)
            if status_code in WAVESPEED_RETRYABLE_STATUS_CODES:
                raise requests.exceptions.HTTPError(
                    f"HTTP {status_code}", response=response
                )
            result_body = response.json()
            result_data = (
                result_body.get("data") if isinstance(result_body, dict) else None
            )
            if not isinstance(result_body, dict) or result_body.get("code") != 200:
                # 轮询被明确拒绝（如 4xx）时任务状态仍然未知：任务已经提交，
                # 只是本地查不到结果，同样不能继续提交新的付费任务。
                raise WaveSpeedUnconfirmedTaskError(
                    "wavespeed prediction status is unknown: "
                    f"http_status={status_code}, "
                    f"code={result_body.get('code') if isinstance(result_body, dict) else None}, "
                    f"detail={_redact_secret(str((result_body or {}).get('message') or ''), api_key)}",
                    prediction_id=prediction_id,
                )
            if not isinstance(result_data, dict):
                raise WaveSpeedUnconfirmedTaskError(
                    "wavespeed prediction result payload is malformed",
                    prediction_id=prediction_id,
                )
        except WaveSpeedUnconfirmedTaskError:
            raise
        except Exception as e:
            if not _is_wavespeed_retryable_error(e):
                raise WaveSpeedUnconfirmedTaskError(
                    "wavespeed prediction polling failed and the task state is "
                    f"unknown: error={type(e).__name__}, "
                    f"detail={_redact_request_error(e, api_key)}",
                    prediction_id=prediction_id,
                ) from e
            consecutive_failures += 1
            generation_progress.remote("wavespeed", prediction_id, retrying=True)
            if consecutive_failures > WAVESPEED_MAX_POLL_RETRIES:
                raise WaveSpeedUnconfirmedTaskError(
                    "wavespeed prediction polling failed after "
                    f"{WAVESPEED_MAX_POLL_RETRIES + 1} attempts, the task may "
                    "still be running remotely: "
                    f"error={type(e).__name__}, "
                    f"detail={_redact_request_error(e, api_key)}",
                    prediction_id=prediction_id,
                ) from e
            delay = WAVESPEED_RETRY_BASE_SECONDS * consecutive_failures
            logger.warning(
                "wavespeed prediction polling hit a transient error, retry the "
                f"same task: id={prediction_id}, "
                f"attempt={consecutive_failures}/{WAVESPEED_MAX_POLL_RETRIES}, "
                f"error={type(e).__name__}, retry_in={delay:.1f}s"
            )
            time.sleep(delay)
            continue

        # 拿到一次有效响应就重置计数，只有连续失败才消耗重试额度。
        consecutive_failures = 0
        status = str(result_data.get("status") or "")
        generation_progress.remote("wavespeed", prediction_id, status)
        if status == "completed":
            return result_data
        if status in WAVESPEED_FAILURE_STATUSES:
            logger.error(
                "wavespeed prediction did not produce a video: "
                f"id={prediction_id}, status={status}, "
                f"detail={_redact_secret(str(result_data.get('error') or ''), api_key)}"
            )
            return None
        if time.monotonic() > deadline:
            # 远端任务仍在执行，本地无法确认最终状态，必须停止继续下单。
            raise WaveSpeedUnconfirmedTaskError(
                f"wavespeed prediction is still {status or 'pending'} after "
                f"{WAVESPEED_RUN_TIMEOUT_SECONDS:.0f}s of local waiting",
                prediction_id=prediction_id,
            )
        time.sleep(WAVESPEED_POLL_INTERVAL_SECONDS)


def _save_generated_video_with_retry(
    video_url: str, save_dir: str, provider: str
) -> str:
    """
    下载已经付费生成的产物，失败时优先重试同一个地址。

    重新生成一次远端任务的代价是再付一次费，所以下载抖动必须先在原地址上
    做有限次退避重试，重试耗尽后由调用方报告可恢复的付费任务失败。
    """
    for attempt in range(WAVESPEED_MAX_DOWNLOAD_RETRIES + 1):
        try:
            saved_video_path = save_video(video_url=video_url, save_dir=save_dir)
            if saved_video_path:
                return saved_video_path
            failure_detail = "empty result"
        except Exception as e:
            failure_detail = (
                f"error={type(e).__name__}, "
                f"detail={_redact_request_error(e, video_url)}"
            )
        if attempt >= WAVESPEED_MAX_DOWNLOAD_RETRIES:
            break
        delay = WAVESPEED_RETRY_BASE_SECONDS * (attempt + 1)
        logger.warning(
            "failed to download generated video, retry the same url: "
            f"provider={provider}, "
            f"attempt={attempt + 1}/{WAVESPEED_MAX_DOWNLOAD_RETRIES}, "
            f"{failure_detail}, retry_in={delay:.1f}s"
        )
        time.sleep(delay)
    logger.error(
        "failed to download generated video after "
        f"{WAVESPEED_MAX_DOWNLOAD_RETRIES + 1} attempts: "
        f"provider={provider}, {failure_detail}"
    )
    return ""


def _get_downloaded_video_duration(video_path: str) -> float:
    """Read the usable duration from the downloaded media file."""
    clip = None
    try:
        clip = VideoFileClip(video_path)
        duration = float(clip.duration or 0)
    except Exception as exc:
        raise ValueError(
            f"downloaded video duration could not be measured: {video_path}"
        ) from exc
    finally:
        if clip is not None:
            try:
                clip.close()
            except Exception as close_error:
                logger.warning(
                    "failed to close downloaded video after duration probe: "
                    f"path={video_path}, error={type(close_error).__name__}, "
                    f"detail={close_error}"
                )
    if not math.isfinite(duration) or duration <= 0:
        raise ValueError(
            f"downloaded video duration is not positive and finite: {video_path}"
        )
    return duration


# requests 流式下载期间不产生任何日志。慢速网络下单个 4K 素材要下载数分钟，
# 任务看起来像卡死。超过这个间隔仍未下完时记录已下载大小和速度；间隔内
# 完成的小文件不产生额外日志，避免刷屏。
_DOWNLOAD_HEARTBEAT_SECONDS = 15.0
_BYTES_PER_MEGABYTE = 1024 * 1024


def _describe_download_progress(
    downloaded_bytes: int, declared_size: int, elapsed_seconds: float
) -> str:
    """把下载进度整理成一段日志文字；服务器未声明大小时不给百分比。"""
    downloaded_mb = downloaded_bytes / _BYTES_PER_MEGABYTE
    speed = downloaded_mb / elapsed_seconds if elapsed_seconds > 0 else 0.0
    if declared_size > 0:
        percent = min(100, round(downloaded_bytes * 100 / declared_size))
        return (
            f"{downloaded_mb:.1f} of {declared_size / _BYTES_PER_MEGABYTE:.1f} MB "
            f"({percent}%), {speed:.2f} MB/s"
        )
    return f"{downloaded_mb:.1f} MB, {speed:.2f} MB/s"


def _is_valid_video_file(video_path: str) -> bool:
    """Return whether a video satisfies the cache publication contract."""
    clip = None
    try:
        # Decode the complete stream first. Unlike MoviePy's metadata probe,
        # this validator distinguishes confirmed bad media from an FFmpeg
        # execution failure through MaterialUploadError/MaterialServiceError.
        material_upload._validate_video(video_path)
    except material_upload.MaterialServiceError:
        raise
    except material_upload.MaterialUploadError as exc:
        logger.warning(f"invalid video file: {video_path} => {str(exc)}")
        return False
    except Exception as exc:
        raise material_upload.MaterialServiceError(
            "unexpected failure while validating video content"
        ) from exc

    try:
        clip = VideoFileClip(video_path)
        duration = clip.duration
        fps = clip.fps
        return bool(duration > 0 and fps > 0)
    except Exception as exc:
        # Complete decoding already succeeded. A MoviePy failure at this point
        # is an unavailable metadata probe (for example, its configured FFmpeg
        # executable is missing), not proof that the cached bytes are corrupt.
        raise material_upload.MaterialServiceError(
            "failed to probe video metadata"
        ) from exc
    finally:
        if clip is not None:
            try:
                clip.close()
            except Exception as close_error:
                logger.warning(
                    f"failed to close video clip: {video_path}, "
                    f"error: {str(close_error)}"
                )


def save_video(video_url: str, save_dir: str = "") -> str:
    generation_progress.downloading()
    if not save_dir:
        save_dir = utils.storage_dir("cache_videos")

    os.makedirs(save_dir, exist_ok=True)

    # Query parameters can identify the asset itself (for example,
    # /download?file_id=123). Dropping the query makes unrelated paid videos
    # share one cache entry and silently reuse the first scene. Fragments are
    # not sent in HTTP requests, so they do not affect the downloaded bytes.
    url_hash = utils.md5(video_url.split("#", 1)[0])
    video_id = f"vid-{url_hash}"
    video_path = f"{save_dir}/{video_id}.mp4"

    # A nonempty path can still be a truncated file left by an older release,
    # a manual copy, or storage corruption. Validate it before declaring a hit
    # so the cache can repair itself instead of failing on every later render.
    try:
        cached_stat = os.stat(video_path)
    except FileNotFoundError:
        cached_stat = None
    if cached_stat is not None and cached_stat.st_size > 0:
        generation_progress.verifying()
        try:
            cached_video_is_valid = _is_valid_video_file(video_path)
        except material_upload.MaterialServiceError as exc:
            # Do not destroy the only local copy because the validation service
            # is temporarily unavailable. Reusing the existing nonempty cache
            # preserves the pre-validation behavior and avoids an unrecoverable
            # download attempt when a signed source URL has expired.
            logger.warning(
                f"video cache validation unavailable; preserving existing file: "
                f"{video_path} => {str(exc)}"
            )
            return video_path
        if cached_video_is_valid:
            logger.info(f"video already exists: {video_path}")
            return video_path

        logger.warning(f"discarding invalid cached video: {video_path}")
        try:
            current_stat = os.stat(video_path)
            cached_identity = (
                cached_stat.st_dev,
                cached_stat.st_ino,
                cached_stat.st_size,
                cached_stat.st_mtime_ns,
            )
            current_identity = (
                current_stat.st_dev,
                current_stat.st_ino,
                current_stat.st_size,
                current_stat.st_mtime_ns,
            )
            # Do not delete a valid replacement published by another worker
            # while this process was validating the stale entry.
            if current_identity == cached_identity:
                os.remove(video_path)
        except FileNotFoundError:
            pass

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
    }

    # A nonempty file is treated as a cache hit above. Keep the final path
    # unpublished until the complete download has passed media validation, so a
    # failed download cannot poison this or another concurrent task's cache.
    temp_path = ""
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=f".{video_id}-",
            suffix=".mp4",
            dir=save_dir,
            delete=False,
        ) as temp_file:
            temp_path = temp_file.name
            with trace_http_call(
                "GET", requests.get,
                video_url,
                headers=headers,
                proxies=config.proxy,
                verify=_get_tls_verify(),
                timeout=(60, 240),
                stream=True,
            ) as response:
                response.raise_for_status()
                headers = getattr(response, "headers", {}) or {}
                try:
                    declared_size = int(headers.get("Content-Length", ""))
                except (TypeError, ValueError):
                    declared_size = 0
                if declared_size > MAX_VIDEO_DOWNLOAD_BYTES:
                    raise ValueError("video download exceeds 512 MB limit")

                downloaded_bytes = 0
                started_at = time.monotonic()
                last_report_at = started_at
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    if chunk:
                        downloaded_bytes += len(chunk)
                        if downloaded_bytes > MAX_VIDEO_DOWNLOAD_BYTES:
                            raise ValueError("video download exceeds 512 MB limit")
                        temp_file.write(chunk)
                        now = time.monotonic()
                        if now - last_report_at >= _DOWNLOAD_HEARTBEAT_SECONDS:
                            last_report_at = now
                            generation_progress.downloading(downloaded_bytes, declared_size)
                            # 只记录缓存文件名：下载地址可能带签名或密钥。
                            logger.info(
                                f"downloading video {video_id}.mp4: "
                                + _describe_download_progress(
                                    downloaded_bytes,
                                    declared_size,
                                    now - started_at,
                                )
                            )

        if os.path.getsize(temp_path) == 0:
            return ""

        generation_progress.verifying()
        if not _is_valid_video_file(temp_path):
            return ""

        os.replace(temp_path, video_path)
        temp_path = ""
        return video_path
    finally:
        if temp_path:
            try:
                os.remove(temp_path)
            except FileNotFoundError:
                pass
            except OSError as remove_error:
                logger.warning(
                    f"failed to remove temporary video file: {temp_path}, "
                    f"error: {str(remove_error)}"
                )


# OpenAI 兼容文生图（Issue #1274）通过 /images/generations 协议为脚本关键词
# 生成图片素材，既可指向本地 ComfyUI/SD 网关，也可用于各类 OpenAI 协议中转
# 服务。生成的图片立即渲染成与 local 素材同款"缓慢放大"mp4 片段，对下游
# 剪辑流程完全透明。
OPENAI_IMAGE_ENDPOINT_PATH = "images/generations"
# OpenAI 官方图片接口只接受模型规定的尺寸，不能直接传视频分辨率（如 1080x1920）。
# 留空 openai_image_size 时按画幅取以下兼容默认值；本地网关可显式配置覆盖。
OPENAI_IMAGE_DEFAULT_SIZES = {
    VideoAspect.portrait: "1024x1536",
    VideoAspect.landscape: "1536x1024",
    VideoAspect.square: "1024x1024",
}
# 与 WaveSpeed 保持同一重试口径：429 与 5xx 属于临时故障，做有限次退避重试。
OPENAI_IMAGE_RETRYABLE_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
# 401/403 是当前 key 被明确拒绝。get_api_key 每次调用轮换 key，配置了多个
# key 时重试会自动换 key；只有一个 key 时快速失败，不做无意义重试。
OPENAI_IMAGE_KEY_ERROR_STATUS_CODES = frozenset({401, 403})
OPENAI_IMAGE_MAX_ATTEMPTS = 3
OPENAI_IMAGE_MAX_BYTES = 25 * 1024 * 1024
OPENAI_IMAGE_MAX_PIXELS = 50_000_000
# 串行出图 + 线性退避，兼容中转服务普遍的限流恢复窗口。
OPENAI_IMAGE_RETRY_BACKOFF_SECONDS = (5, 15, 30)
# 同步生成接口可能需要数十秒才返回图片，读超时给足余量。
OPENAI_IMAGE_REQUEST_TIMEOUT = (30, 300)
# A picture drawn with the cast's reference pictures goes to the local image
# server, whose first such request also puts the reference model together.
# Measured: 235 s from request to answer for the first scene with two
# references (54-85 s to assemble, 130 s to draw), too close to 300.
OPENAI_IMAGE_REFERENCES_TIMEOUT = (30, 900)
# 图片已按张计费后的下载重试：优先重试原地址，而不是重新生成同一张图。
OPENAI_IMAGE_MAX_DOWNLOAD_ATTEMPTS = 3
OPENAI_IMAGE_DOWNLOAD_BACKOFF_SECONDS = 2


def is_openai_image_enabled(app_config: dict | None = None) -> bool:
    """
    判断 OpenAI 兼容文生图素材源是否已完成最小配置。

    API Key 允许为空：完全本地的 ComfyUI/SD 网关通常不需要鉴权，为空时
    请求不带 Authorization 头。供任务预检和 WebUI 在消耗 LLM、TTS 额度
    前拦截缺失配置的任务。
    """
    app_config = config.app if app_config is None else app_config
    return bool(
        str(app_config.get("openai_image_base_url", "") or "").strip()
        and str(app_config.get("openai_image_model", "") or "").strip()
    )


#: The model a video (or one redraw) asked for, while its pictures are drawn
#: (``drawing_with``); unset, config.toml's ``openai_image_model``. A context
#: variable rather than an argument: the request is built several calls below
#: where the video's settings are known, on paths a cover, a scene and the
#: whole video share.
_IMAGE_MODEL: contextvars.ContextVar[str] = contextvars.ContextVar(
    "image_model", default="")


@contextlib.contextmanager
def drawing_with(model: Any):
    """Pictures drawn inside are drawn by ``model``; "" or None keeps the
    one already chosen (or config.toml's)."""
    chosen = str(model or "").strip()
    if not chosen:
        yield
        return
    token = _IMAGE_MODEL.set(chosen)
    try:
        yield
    finally:
        _IMAGE_MODEL.reset(token)


def configured_image_model() -> str:
    return str(config.app.get("openai_image_model", "") or "").strip()


#: What the editor calls the local image server's models; any other is shown
#: by its id.
IMAGE_MODEL_LABELS = {
    "qwen-image-edit-2511": "Qwen-Image-Edit 2511",
    "zimage-turbo": "Z-Image Turbo",
    "flux3-klein": "FLUX 3 Klein",
    "google:gemini-nano-banana-2.1": "Google Nano Banana 2.1 (paid)",
    "google:gemini-3-pro-image": "Google Nano Banana Pro (paid)",
    "google:gemini-3.1-flash-image": "Google Nano Banana 2 (paid)",
}


def image_model_options(models: list[str] | None = None) -> list[dict]:
    """``models`` (``image_models`` by default) as ``[{"id", "label"}]``,
    for a dropdown."""
    def label(one):
        if one in IMAGE_MODEL_LABELS:
            return IMAGE_MODEL_LABELS[one]
        if is_google_model(one):
            return f"Google {one[len(GOOGLE_MODEL_PREFIX):]} (paid)"
        return one

    listed = image_models() if models is None else models
    return [{"id": one, "label": label(one)} for one in listed]


def local_image_model_options() -> list[dict]:
    """Only the image server's models (Google is its own picture source in
    the new-video form)."""
    return image_model_options(_local_image_models(2.0))


#: ``(when, base url, models)`` of the last answer: the editor asks each time
#: it loads a video, and the image server's list changes only on a restart.
_MODELS_SEEN: list = [0.0, "", []]
MODELS_KEPT_SECONDS = 60


def image_models(timeout: float = 2.0) -> list[str]:
    """The models the editor offers: config.toml's first, then what the
    image server's ``/health`` lists (``models`` and ``alsoDraws``), then
    Google's (``google_image_models``) when there is a Gemini API key."""
    from app.services import flux3_image

    local = _local_image_models(timeout)
    local += [one for one in flux3_image.models() if one not in local]
    return local + [one for one in google_image_models() if one not in local]


def _local_image_models(timeout: float) -> list[str]:
    """Config.toml's model and the image server's. Only config.toml's when
    the server does not answer (not kept, so it is asked again next time)."""
    configured = configured_image_model()
    found = [configured] if configured else []
    base_url = str(config.app.get("openai_image_base_url", "") or "").strip()
    if not base_url:
        return found
    when, seen_url, seen = _MODELS_SEEN
    if seen_url == base_url and time.time() - when < MODELS_KEPT_SECONDS:
        return found + [one for one in seen if one not in found]
    root = re.sub(r"/v1/?$", "", base_url.rstrip("/"))
    try:
        answer = requests.get(f"{root}/health", timeout=timeout).json()
    except Exception:  # noqa: BLE001 - an offline server offers what config says
        return found
    if not isinstance(answer, dict):
        return found
    listed = []
    for key in ("models", "alsoDraws"):
        for one in answer.get(key) or []:
            if isinstance(one, str) and one.strip() and one.strip() not in listed:
                listed.append(one.strip())
    _MODELS_SEEN[:] = [time.time(), base_url, listed]
    return found + [one for one in listed if one not in found]


def _openai_image_endpoint() -> tuple[str, str]:
    """
    读取文生图端点与模型名，缺失时抛出带配置指引的错误。

    这里不替用户填默认值。``openai_image_base_url`` 可以指向任何服务，包括
    计费中转；“必须显式配置”是上游有意的约定，并由
    test_settings_providers.py::test_keyless_image_gateway_needs_explicit_endpoint_and_model
    固定。config.example.toml 已经写好指向本机 genserver 的默认值，因此全新
    安装开箱可用；旧配置缺少这两项时按原样报错，并说明要填什么。
    """
    base_url = (
        str(config.app.get("openai_image_base_url", "") or "").strip().rstrip("/")
    )
    model = _IMAGE_MODEL.get() or configured_image_model()
    if not base_url:
        raise ValueError(
            "\n\n##### openai_image_base_url is not set #####\n\n"
            f"Please set it in the config.toml file: {config.config_file}\n"
        )
    if not model:
        raise ValueError(
            "\n\n##### openai_image_model is not set #####\n\n"
            f"Please set it in the config.toml file: {config.config_file}\n"
        )
    return f"{base_url}/{OPENAI_IMAGE_ENDPOINT_PATH}", model


def _openai_image_size(video_aspect: VideoAspect) -> str:
    """
    解析请求的图片 size。

    OpenAI 官方接口只接受模型规定的尺寸（如 1024x1536），直接传视频分辨率
    （如 1080x1920）会返回 400。默认按画幅取兼容尺寸；``openai_image_size``
    可显式配置覆盖，供支持任意分辨率的本地网关（如 SD WebUI）使用。
    """
    configured = str(config.app.get("openai_image_size", "") or "").strip()
    if configured:
        return configured
    return OPENAI_IMAGE_DEFAULT_SIZES.get(VideoAspect(video_aspect), "1024x1024")


def _openai_image_prompt(
    search_term: str, prompt_template: str = "", *, alone: bool = False,
    nobody: bool = False,
) -> str:
    """
    把脚本关键词包装成最终提示词。

    可选配置 ``openai_image_prompt_template`` 支持 ``{term}`` 占位符，
    用于统一附加风格修饰（如画质、构图、镜头语言），提升图文匹配度：

    .. code-block:: toml

        openai_image_prompt_template = "cinematic photo of {term}, photorealistic"

    留空或不含占位符时退回关键词原文，行为与旧版本完全一致。占位符
    替换失败（如模板误写了格式化语法）也回退原文，不让配置错误中断
    整个生成任务。

    ``prompt_template`` 不为空时优先于配置。任务自己记下的风格必须盖得过
    "现在"的全局设置：审片时重生成一张图跑在另一个进程里，那份配置可能
    早已不是出片时的那一份，用漫画风出的片子会补出一张油画。

    A preset's sentences about what the picture shows (Claymation's water and
    sky, ``ImageStyle.if_shown``) follow when the term mentions it, unless
    ``alone``: one subject on a plain background, a cast member's picture.
    ``nobody``: a picture that shows no one (a cast place or thing), drawn
    without the preset's sentence about people (``ImageStyle.of_people``).
    """
    template = image_style_model.current_template(
        str(prompt_template or "").strip()
        or str(config.app.get("openai_image_prompt_template", "") or "").strip()
    )
    if not template or "{term}" not in template:
        return search_term
    shown = "" if alone else image_style_model.shown_sentences(template, search_term)
    if nobody:
        template = image_style_model.for_nobody(template)
    # A template that goes on with a sentence after the term ("{term}.
    # Claymation stop-motion style: ...") takes the term without its own full
    # stop, or the prompt would read "... at sunset.. Claymation".
    term = search_term.rstrip(" .") if "{term}." in template else search_term
    try:
        prompt = template.replace("{term}", term)
    except Exception:
        return search_term
    return f"{prompt.rstrip(' .')}. {shown}" if shown else prompt


def _restyle_instruction(prompt_template: str = "") -> str:
    """"同一张图，换成我的画风"时交给改图模型的那句话。

    改图模型看得见照片本身，所以这句话不描述画面——画面就是那张照片——只
    说要换成什么画风。画风取自这次出图的模板，去掉 ``{term}`` 剩下的那部分
    （"comic book art, bold ink outlines, ..."）。这一段的画面提示词在这里
    完全不用：它描述的往往不是用户挑的这张照片，掺进去只会把画面带偏。

    没有画风可说的时候直接报错，不退回成别的画法。

    The instruction for an editing model. It is shown the photograph itself,
    so the sentence names only the style, taken from the style template with
    its ``{term}`` removed. The scene's own picture prompt is not used.
    """
    template = image_style_model.current_template(
        str(prompt_template or "").strip()
        or str(config.app.get("openai_image_prompt_template", "") or "").strip()
    )
    words = [part.strip() for part in template.replace("{term}", "").split(",")]
    # A template written as sentences ("{term}. Claymation stop-motion style:
    # ...") leaves its full stop in front once the term is gone.
    style = ", ".join(part for part in words if part).lstrip(" .,:;").rstrip(" .")
    if not style:
        raise ValueError(
            "there is no style to redraw the photo in: the image style template "
            "is empty. Pick an image style and try again."
        )
    return (
        f"Redraw this exact image in this style: {style}. "
        "Keep the same composition, subjects and poses."
    )


#: Per kind of cast member, what the reference model must keep from its picture.
#: Glasses are named only for somebody who wears them (``_WEARS_GLASSES``).
#: Measured both ways: "the face, hair, body and clothes" kept a coat and a
#: haircut and dropped a member's round glasses; and with glasses named for
#: everybody, a prompt that only names its cast (``@noe``, no description
#: beside it) drew them on a man who has none, in four pictures of four, even
#: when the sentence said "only if Picture 1 shows them". Not named, none of
#: three pictures had them.
_KEPT_FROM_PICTURE = {
    "character": "looks exactly as in Picture {n}: the same face, hair, body and "
                 "clothes, and whatever else Picture {n} shows them wearing",
    "with glasses": "looks exactly as in Picture {n}: the same face, hair, glasses "
                    "or other accessories, body and clothes",
    "thing": "looks exactly as in Picture {n}: the same shape, colours, "
             "materials and details",
}


#: A member whose description says they wear glasses.
_WEARS_GLASSES = re.compile(r"\b(?:glasses|spectacles|eyeglasses|monocle)\b", re.IGNORECASE)

#: A cast member is drawn from a picture where they fill the frame, and came
#: back in scenes a head taller than everyone near them, or a giant beside the
#: little reapers of a field's picture. Said at the end of every scene drawn
#: with the cast; with it, Ruth and the reapers came out of one size.
_SAME_SCALE = (
    "Everyone is to the same scale as everyone else and as the place: "
    "grown-ups are about as tall as one another, and nobody is bigger than "
    "the doors, walls and plants around them would allow."
)


def _with_references_prompt(prompt: str, references: list) -> str:
    """What the model that draws with references is asked: the scene, with the
    cast's pictures.

    Qwen-Image-Edit is shown each picture as "Picture N:" ahead of the prompt,
    so the prompt says who each one is, that this is a new picture and not a
    copy of them, and that how they look comes from the pictures. The scene's
    own prompt was written before the cast existed and may describe somebody
    differently ("a young woman with red hair"); where the two disagree, the
    pictures win. Not gendered: "Maria has exactly the face of Picture 1"
    needs no pronoun.
    """
    who, kept = [], []
    for number, one in enumerate(references, start=1):
        name = str(one.get("name") or f"the one in Picture {number}")
        kind = str(one.get("kind") or "character")
        if kind == "place":
            who.append(f"Picture {number} is {name}, a place.")
            # Not "the same buildings": measured, a shop interior came back
            # opening onto a street of buildings.
            kept.append(
                f"the scene takes place in {name}, which looks exactly as "
                f"Picture {number} shows it"
            )
        else:
            who.append(f"Picture {number} is {name}.")
            if kind == "character" and _WEARS_GLASSES.search(
                    str(one.get("description") or "")):
                kind = "with glasses"
            kept.append(
                f"{name} " + _KEPT_FROM_PICTURE.get(kind, _KEPT_FROM_PICTURE["thing"])
                .format(n=number)
            )
    scene = str(prompt or "").strip().rstrip(".")
    return (
        " ".join(who)
        + f" Draw a new picture of this scene, not a copy of the pictures: {scene}. "
        + "In it, " + "; ".join(kept) + ". "
        + "Where the words and the pictures disagree about how they look, follow "
        "the pictures. Pose them, frame them and light them as the scene says. "
        + _SAME_SCALE
    )


def _drew_with_references(response: Any, count: int) -> bool:
    """Whether the image server says it drew with the ``count`` references it
    was sent. The local image server says so (``references``); one from before
    references existed drew a plain picture and says nothing."""
    body = _response_json_safely(response)
    return isinstance(body, dict) and body.get("references") == count


def _response_json_safely(response: Any) -> Any:
    """读取响应 JSON；测试替身或异常响应解析失败时返回 None。"""
    try:
        return response.json()
    except Exception:
        return None


def _openai_image_response_message(body: Any) -> str:
    """
    从 OpenAI 兼容响应中提取可读错误描述。

    标准格式是 ``{"error": {"message": ...}}``，中转服务常退化为
    ``{"message": ...}`` 或直接给一个字符串。都取不到时返回空串，由调用方
    决定是否回退到响应正文。
    """
    if not isinstance(body, dict):
        return str(body or "")[:300]
    error = body.get("error")
    if isinstance(error, dict):
        return str(error.get("message") or "")[:300]
    if error is not None:
        return str(error)[:300]
    return str(body.get("message") or "")[:300]


def _openai_image_http_failure(response: Any, status: int, api_key: str) -> str:
    """把 HTTP 错误响应整理成一条脱敏后的日志可读描述。"""
    message = _openai_image_response_message(_response_json_safely(response))
    if not message:
        message = str(getattr(response, "text", "") or "")[:300]
    return f"HTTP {status}: {_redact_secret(message, api_key)}"


def _openai_image_download_bytes(
    image_url: str,
    api_key: str,
) -> tuple[bytes | None, str]:
    """
    下载已生成图片的临时 URL。

    图片已经按张计费，下载失败时优先重试原地址，而不是回退到重新生成，
    避免为同一张图重复付费。全部重试失败时抛错，阻止外层购买下一张图。
    """
    failure_detail = "no download attempt was made"
    for attempt in range(1, OPENAI_IMAGE_MAX_DOWNLOAD_ATTEMPTS + 1):
        response = None
        try:
            response = trace_http_call(
                "GET", requests.get,
                image_url,
                headers={
                    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/115.0.0.0 Safari/537.36"
                },
                proxies=config.proxy,
                verify=_get_tls_verify(),
                timeout=(30, 120),
                stream=True,
            )
            if response.status_code == 200:
                try:
                    declared_size = int(response.headers.get("Content-Length", 0))
                except (TypeError, ValueError):
                    declared_size = 0
                if declared_size > OPENAI_IMAGE_MAX_BYTES:
                    return None, "generated image exceeds the 25 MB download limit"
                image_bytes = bytearray()
                for chunk in response.iter_content(chunk_size=64 * 1024):
                    if not chunk:
                        continue
                    if len(image_bytes) + len(chunk) > OPENAI_IMAGE_MAX_BYTES:
                        return None, "generated image exceeds the 25 MB download limit"
                    image_bytes.extend(chunk)
                if image_bytes:
                    return bytes(image_bytes), ""
                failure_detail = "generated image download was empty"
            else:
                failure_detail = f"HTTP {response.status_code} while downloading image"
        except Exception as e:
            failure_detail = (
                f"error={type(e).__name__}, "
                f"detail={_redact_request_error(e, api_key, image_url)}"
            )
        finally:
            if response is not None:
                try:
                    response.close()
                except Exception as exc:
                    logger.warning(
                        "failed to close generated image download response: "
                        f"error={type(exc).__name__}"
                    )
        if attempt < OPENAI_IMAGE_MAX_DOWNLOAD_ATTEMPTS:
            logger.warning(
                "generated image download failed, retrying the same url: "
                f"attempt={attempt}/{OPENAI_IMAGE_MAX_DOWNLOAD_ATTEMPTS}, "
                f"{failure_detail}"
            )
            time.sleep(OPENAI_IMAGE_DOWNLOAD_BACKOFF_SECONDS)
    raise OpenAIImagePaidResultError(
        "generated image could not be downloaded after retries"
    )


def _parse_openai_image_response(
    response: Any,
    api_key: str,
) -> tuple[bytes | None, str]:
    """
    解析 /images/generations 响应，取回 url 或 b64_json 图片数据。

    解析失败属于明确的业务拒绝（如内容策略）或异常响应格式，直接返回
    错误描述，不做退避重试——重发同样的请求只会得到同样的结果。
    """
    body = _response_json_safely(response)
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list) or not data:
        return None, _redact_secret(_openai_image_response_message(body), api_key)

    entry = data[0]
    if not isinstance(entry, dict):
        return None, "invalid image data entry"

    b64_payload = entry.get("b64_json")
    if b64_payload:
        if (
            not isinstance(b64_payload, str)
            or len(b64_payload) > 4 * ((OPENAI_IMAGE_MAX_BYTES + 2) // 3)
        ):
            return None, "generated image exceeds the 25 MB response limit"
        try:
            image_bytes = base64.b64decode(b64_payload)
        except Exception as e:
            return None, f"invalid b64_json payload: {type(e).__name__}"
        if len(image_bytes) > OPENAI_IMAGE_MAX_BYTES:
            return None, "generated image exceeds the 25 MB response limit"
        return image_bytes, ""

    image_url = entry.get("url")
    if isinstance(image_url, str) and image_url.startswith(("http://", "https://")):
        return _openai_image_download_bytes(image_url, api_key)

    return None, "image response has neither url nor b64_json"


#: A model the editor offers that Google draws, not the image server:
#: ``google:<Gemini API model id>``. Google charges for every picture.
GOOGLE_MODEL_PREFIX = "google:"
#: Google's image models offered when ``google_image_api_key`` is set and
#: ``google_image_models`` does not list others. Imagen was shut down in
#: August 2026; these are the "Nano Banana" Gemini models, which also draw
#: with reference pictures (the cast).
GOOGLE_IMAGE_MODELS = ("gemini-nano-banana-2.1", "gemini-3-pro-image",
                       "gemini-3.1-flash-image")
#: The aspect ratios Google's image models draw; a size is sent as the nearest.
GOOGLE_ASPECTS = ("1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16",
                  "16:9", "21:9")


#: The resolution Google draws at. Said, not left to Google's default (also
#: 1K today): a larger one costs more per picture, and a video is made at
#: 1080p at most. ``google_image_size`` in config.toml picks 2K or 4K.
GOOGLE_IMAGE_SIZE = "1K"
GOOGLE_IMAGE_SIZES = ("1K", "2K", "4K")


def google_image_size() -> str:
    wanted = str(config.app.get("google_image_size", "") or "").strip().upper()
    return wanted if wanted in GOOGLE_IMAGE_SIZES else GOOGLE_IMAGE_SIZE


def is_google_model(model: Any) -> bool:
    return str(model or "").startswith(GOOGLE_MODEL_PREFIX)


def google_image_key() -> str:
    """The Gemini API key that draws pictures: its own setting, apart from
    the voices' ``gemini_api_key``."""
    return str(config.app.get("google_image_api_key", "") or "").strip()


def google_image_models() -> list[str]:
    """``google:<id>`` for each of Google's models the editor offers; none
    without a ``google_image_api_key``."""
    if not google_image_key():
        return []
    return all_google_image_models()


def all_google_image_models() -> list[str]:
    """Google's models, key or not (the new-video form lists them and says
    the key is missing when one is picked)."""
    listed = config.app.get("google_image_models") or GOOGLE_IMAGE_MODELS
    if isinstance(listed, str):
        listed = [one for one in listed.replace(",", " ").split()]
    return [GOOGLE_MODEL_PREFIX + str(one).strip() for one in listed
            if str(one).strip()]


def _google_aspect(size: Any) -> str:
    try:
        width, height = (int(part) for part in str(size).lower().split("x"))
        wanted = width / height
    except (ValueError, ZeroDivisionError):
        return "1:1"

    def apart(ratio: str) -> float:
        across, down = (int(part) for part in ratio.split(":"))
        return abs(math.log(wanted) - math.log(across / down))

    return min(GOOGLE_ASPECTS, key=apart)


def _request_google_image(payload: dict) -> tuple[bytes | None, str]:
    """The same request as ``_request_openai_image``'s, drawn by Google's
    Gemini API (``google_image_api_key``): the prompt, the cast's pictures
    (``references``) or a photo (``image``) shown with it, at the aspect
    ratio nearest ``size``. ``(picture bytes, "")`` or ``(None, why)``.

    Billing as for the image endpoint: a request Google may have received and
    charged for but did not answer is not sent again
    (``OpenAIImageUnconfirmedError``); a refusal it answered (429, 5xx) is."""
    from google import genai
    from google.genai import errors as genai_errors
    from google.genai import types

    api_key = google_image_key()
    if not api_key:
        return None, ("Google's image models need their API key: Settings › "
                      "Google Gemini pictures (google_image_api_key)")
    model = str(payload.get("model") or "")[len(GOOGLE_MODEL_PREFIX):]
    prompt = str(payload.get("prompt") or "")
    pictures = list(payload.get("references") or [])
    photo = str(payload.get("image") or "").strip()
    if photo:
        pictures.append(photo)
        if payload.get("follow") != "picture":
            # The image server is told how much of the photo to keep; Google
            # is told in words.
            prompt = ("Draw a new picture from Picture 1, a photo: keep its "
                      f"composition, subjects and proportions. {prompt}")
    contents = [
        types.Part.from_bytes(data=base64.b64decode(one), mime_type=_image_mime(one))
        for one in pictures
    ] + [prompt]
    asked = types.GenerateContentConfig(
        response_modalities=["IMAGE"],
        image_config=types.ImageConfig(
            aspect_ratio=_google_aspect(payload.get("size")),
            image_size=google_image_size()),
    )
    failure = "no request attempt was made"
    for attempt in range(1, OPENAI_IMAGE_MAX_ATTEMPTS + 1):
        try:
            with genai.Client(api_key=api_key) as client:
                response = client.models.generate_content(
                    model=model, contents=contents, config=asked)
        except genai_errors.APIError as exc:
            code = int(getattr(exc, "code", 0) or 0)
            failure = f"Google refused the picture ({code}): {getattr(exc, 'message', exc)}"
            if code in (429, 500, 502, 503, 504) and attempt < OPENAI_IMAGE_MAX_ATTEMPTS:
                time.sleep(OPENAI_IMAGE_RETRY_BACKOFF_SECONDS[
                    min(attempt - 1, len(OPENAI_IMAGE_RETRY_BACKOFF_SECONDS) - 1)])
                continue
            return None, failure
        except Exception as exc:  # noqa: BLE001 - see the docstring
            raise OpenAIImageUnconfirmedError(
                "unconfirmed Google image request (no retry to avoid double "
                f"billing): {type(exc).__name__}: {str(exc).replace(api_key, '***')}"
            ) from exc
        for candidate in getattr(response, "candidates", None) or []:
            content = getattr(candidate, "content", None)
            for part in getattr(content, "parts", None) or []:
                data = getattr(getattr(part, "inline_data", None), "data", None)
                if data:
                    return bytes(data), ""
        said = ""
        try:
            said = (response.text or "").strip()
        except Exception:  # noqa: BLE001 - no text either
            pass
        blocked = getattr(getattr(response, "prompt_feedback", None), "block_reason", None)
        reasons = [str(getattr(one, "finish_reason", "") or "")
                   for one in getattr(response, "candidates", None) or []]
        return None, ("Google drew no picture"
                      + (f" (blocked: {blocked})" if blocked else "")
                      + (f" (finished: {', '.join(reasons)})" if any(reasons) else "")
                      + (f": {said[:300]}" if said else ""))
    return None, failure


def _image_mime(b64: str) -> str:
    head = base64.b64decode(b64[:16] + "=" * (-len(b64[:16]) % 4))
    if head.startswith(b"\xff\xd8"):
        return "image/jpeg"
    if head.startswith(b"RIFF"):
        return "image/webp"
    return "image/png"


def _request_openai_image(endpoint: str, payload: dict) -> tuple[bytes | None, str]:
    """
    A model of Google's (``google:...``) is drawn by Google instead
    (``_request_google_image``).

    调用 OpenAI 兼容 /images/generations 接口，带退避重试与 key 轮换。

    429/5xx 按临时故障退避重试；401/403 只有在配置了多个 key 时才重试
    （借助 get_api_key 的轮换机制换 key）；其余 4xx 是明确拒绝，快速失败
    交给上层跳过该关键词。

    计费安全：POST 的读超时与连接中断视为"未确认"状态——服务端可能已经
    生成并扣费，只是响应没有返回，自动重新提交可能造成重复生成和重复
    计费，因此抛出专用异常终止本地任务。只有连接阶段超时（ConnectTimeout，
    请求确定没有送达服务端）才确认没有创建生成任务，可以安全重试。

    API Key 允许为空：完全本地的 ComfyUI/SD 网关通常不需要鉴权，为空时
    不发送 Authorization 头。
    """
    if is_google_model(payload.get("model")):
        return _request_google_image(payload)
    from app.services import flux3_image

    if flux3_image.is_flux3_model(payload.get("model")):
        return flux3_image.request(payload)
    # The two local servers do not fit in memory together.
    flux3_image.release()
    api_keys = config.app.get("openai_image_api_keys")
    if isinstance(api_keys, (list, tuple)):
        configured_keys = [k for k in api_keys if str(k or "").strip()]
    elif str(api_keys or "").strip():
        configured_keys = [api_keys]
    else:
        configured_keys = []

    failure_detail = "no request attempt was made"
    for attempt in range(1, OPENAI_IMAGE_MAX_ATTEMPTS + 1):
        api_key = get_api_key("openai_image_api_keys") if configured_keys else ""
        headers = {}
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        retryable = False
        try:
            response = trace_http_call(
                "POST", requests.post,
                endpoint,
                json=payload,
                headers=headers,
                proxies=config.proxy,
                verify=_get_tls_verify(),
                timeout=(
                    OPENAI_IMAGE_REFERENCES_TIMEOUT
                    if payload.get("references")
                    else OPENAI_IMAGE_REQUEST_TIMEOUT
                ),
                allow_redirects=False,
            )
        except requests.exceptions.ConnectTimeout as e:
            # 连接阶段超时：请求确定没有送达服务端，没有创建生成任务，
            # 可以安全重试。
            failure_detail = (
                f"connect timeout: detail={_redact_request_error(e, api_key)}"
            )
            retryable = True
        except Exception as e:
            # 读超时/连接中断等属于"未确认"状态：服务端可能已经受理并扣费，
            # 自动重新提交或处理后续关键词都可能重复计费，必须终止本地任务。
            raise OpenAIImageUnconfirmedError(
                "unconfirmed image request (no retry to avoid double billing): "
                f"{type(e).__name__}, detail={_redact_request_error(e, api_key)}"
            ) from e
        else:
            status = int(getattr(response, "status_code", 200) or 200)
            if 300 <= status < 400:
                response.close()
                raise OpenAIImageUnconfirmedError(
                    "image submission returned a redirect; no redirected request "
                    "or retry was sent because the paid outcome is unconfirmed"
                )
            if status in OPENAI_IMAGE_KEY_ERROR_STATUS_CODES:
                failure_detail = _openai_image_http_failure(response, status, api_key)
                # 只有多 key 配置下，重试才可能轮换到可用 key。
                retryable = len(configured_keys) > 1
            elif status in OPENAI_IMAGE_RETRYABLE_STATUS_CODES:
                failure_detail = _openai_image_http_failure(response, status, api_key)
                retryable = True
            elif status >= 400:
                return None, _openai_image_http_failure(response, status, api_key)
            else:
                image_bytes, parse_error = _parse_openai_image_response(
                    response, api_key
                )
                sent = payload.get("references") or []
                if image_bytes is not None and sent and not _drew_with_references(
                    response, len(sent)
                ):
                    # A plain picture where the cast was asked for is the
                    # failure this whole feature exists to prevent, and it
                    # would look like success. Not retried: it will not change.
                    return None, (
                        "the image server drew a plain picture and ignored the "
                        "reference pictures: it does not know them. It is not "
                        "the local image server, or it was started before it "
                        "could draw with references; start it again"
                    )
                if image_bytes is not None:
                    return image_bytes, ""
                failure_detail = parse_error

        if retryable and attempt < OPENAI_IMAGE_MAX_ATTEMPTS:
            backoff_seconds = OPENAI_IMAGE_RETRY_BACKOFF_SECONDS[
                min(attempt - 1, len(OPENAI_IMAGE_RETRY_BACKOFF_SECONDS) - 1)
            ]
            logger.warning(
                "openai image request failed, retrying: "
                f"attempt={attempt}/{OPENAI_IMAGE_MAX_ATTEMPTS}, "
                f"next_retry_in={backoff_seconds}s, detail={failure_detail}"
            )
            time.sleep(backoff_seconds)
            continue
        return None, failure_detail

    return None, failure_detail


def _save_openai_image_file(
    image_bytes: bytes,
    save_dir: str,
) -> tuple[str, int, int]:
    """
    把生成结果规范成 PNG 落盘，返回 (路径, 宽, 高)。

    统一转成 PNG 可以规避两类问题：中转服务返回 WebP/JPEG 却没有可靠
    扩展名，以及携带异常元数据的图片让 MoviePy 解析失败（与 local 素材
    的净化逻辑呼应，这里在落盘阶段就完成规范化）。
    """
    if not save_dir:
        save_dir = utils.storage_dir("cache_images", create=True)
    elif not os.path.isdir(save_dir):
        os.makedirs(save_dir, exist_ok=True)

    image_path = os.path.join(save_dir, f"openai-image-{uuid.uuid4().hex[:12]}.png")
    if len(image_bytes) > OPENAI_IMAGE_MAX_BYTES:
        raise _OpenAIImageDecodeError("generated image exceeds the 25 MB limit")

    # 图片解码失败可以降级为“跳过当前关键词”，但目录权限、磁盘空间和文件
    # 写入失败必须继续抛出，否则按需生成循环会在本地无法保存文件时继续创建
    # 后续付费任务。Image.open 只读取内存字节，因此这里的 OSError 属于格式
    # 识别失败；image.load 的 OSError 则对应截断或损坏的图片数据。
    image = None
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(io.BytesIO(image_bytes))
            if image.width * image.height > OPENAI_IMAGE_MAX_PIXELS:
                raise ValueError("generated image exceeds the 50 million pixel limit")
            image.load()
    except (
        Image.DecompressionBombWarning,
        Image.DecompressionBombError,
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        ValueError,
    ) as exc:
        if image is not None:
            image.close()
        raise _OpenAIImageDecodeError(f"{type(exc).__name__}: {exc}") from exc

    with image:
        if image.mode not in ("RGB", "RGBA", "L", "LA", "P"):
            image = image.convert("RGB")
        # save 不放进解码异常保护区：写入错误表示运行环境持续不可用，应立即
        # 终止整个任务，避免后续关键词继续产生无法落盘的付费图片。
        image.save(image_path, format="PNG")
        width, height = image.size
    return image_path, width, height


# 这一次失败的原话。素材源按约定返回空列表（上层跳过这个关键词继续），
# 原话就只剩在日志里——用户看到的是"没出图"，看不到"为什么"。
#
# 曾经写成 thread-local，那是错的：出图那一步跑在 ``ThreadPoolExecutor`` 的
# 工作线程里（见下面取素材那两处），而读它的是排队那条线程，于是永远读到空
# 字符串，界面上还是只有"没出图"。
#
# 所以是一个带锁的全局，外加一个时间戳。代价说清楚：两条片子同时在出图的时
# 候，理论上会读到另一条的那句话。那是一行提示文字读错，而不是数据出错，比
# "永远不告诉用户为什么"便宜得多。
_LAST_FAILURE_LOCK = threading.Lock()
_LAST_FAILURE: dict = {"source": "", "detail": "", "when": 0.0}

# 超过这么久的原话就不要再贴到新的错误上去了：那大概是上一轮的事。
FAILURE_MEMORY_SECONDS = 120.0


def remember_failure(source: str, detail: str) -> None:
    """记下某个素材源这一次失败的原话。``detail`` 为空表示"重新开始"。"""
    # 一行、不太长：这段文字要进界面。CUDA 的报错后面跟着三行链接和提示，
    # 真正有用的那半句在最前面。
    said = " ".join(str(detail or "").split())[:240]
    with _LAST_FAILURE_LOCK:
        _LAST_FAILURE["source"] = str(source or "")
        _LAST_FAILURE["detail"] = said
        _LAST_FAILURE["when"] = time.monotonic() if said else 0.0


def last_failure(source: str = "") -> str:
    """那个素材源刚刚失败的原话，没有就是空字符串。"""
    with _LAST_FAILURE_LOCK:
        detail = str(_LAST_FAILURE["detail"])
        if not detail:
            return ""
        if source and _LAST_FAILURE["source"] != source:
            return ""
        if time.monotonic() - float(_LAST_FAILURE["when"]) > FAILURE_MEMORY_SECONDS:
            return ""
        return detail


def generate_images_openai(
    search_term: str,
    minimum_duration: int,
    video_aspect: VideoAspect = VideoAspect.portrait,
    save_dir: str = "",
    prompt_template: str = "",
    reference_image: str = "",
    reference_strength: float | None = None,
    reference_follow: str = "",
    references: list | None = None,
) -> List[MaterialInfo]:
    """
    用 OpenAI 兼容文生图接口为一个脚本关键词生成一张图片并保存到本地。

    ``references`` are the cast members this scene shows
    (``cast.references_for``: ``{"name", "kind", "b64"}`` each). With them
    the picture is drawn by the model that keeps what reference pictures show,
    so the same people, places and things look the same in every scene.

    与 generate_videos_wavespeed 保持同一签名和空列表失败约定。图片没有
    原生时长，``duration`` 记录目标片段时长（秒），供按需下载流程核算
    是否已经凑够配音时长。API 返回的实际尺寸可能与请求不一致，这里以
    图片真实尺寸写入 rendition，不依赖请求参数。

    ``reference_image`` 是一张底图（base64），有它的时候这次出图是"照着这张
    重画"：构图、比例、年代跟着照片走，画风仍然跟着提示词走。``reference_
    strength`` 是能改多少（1 等于完全不看它）。两个都不传时这个函数和以前
    完全一样——一个多余的字段都不会出现在请求里，所以不支持底图的服务端
    看到的东西没有任何变化。

    ``reference_image`` is a starting picture, as base64: with one, this is a
    redraw of that photograph rather than a fresh picture, keeping its
    composition while the style still follows the prompt. Without one, not a
    single extra field appears in the request, so an endpoint that cannot do
    this sees exactly what it saw before.
    """
    aspect = VideoAspect(video_aspect)
    clip_duration = max(int(minimum_duration), 1)
    endpoint, model = _openai_image_endpoint()
    image_size = _openai_image_size(aspect)
    payload = {
        "model": model,
        "prompt": _openai_image_prompt(search_term, prompt_template),
        "n": 1,
        "size": image_size,
    }
    starting_from = str(reference_image or "").strip()
    if starting_from:
        payload["image"] = starting_from
        # 两种照着画的办法只能选一种。``follow`` 是"同一张图，换成我的画风"：
        # 服务端只看照片的轮廓，从头画，所以没有"保留多少"这回事。
        following = str(reference_follow or "").strip()
        if following:
            payload["follow"] = following
            if following == "picture":
                # 改图模型：提示词是一句"把这张图换成某某画风"，不是画面描述。
                payload["prompt"] = _restyle_instruction(prompt_template)
        elif reference_strength is not None:
            payload["strength"] = float(reference_strength)
    with_cast = [one for one in references or [] if str(one.get("b64") or "")]
    if with_cast:
        if starting_from:
            raise ValueError(
                "a picture is drawn from a photo or with the cast, not both"
            )
        payload["references"] = [one["b64"] for one in with_cast]
        payload["prompt"] = _with_references_prompt(payload["prompt"], with_cast)
    logger.info(
        f"generating image via openai-compatible endpoint: model={model}, "
        f"term={search_term!r}, size={image_size}"
        + (
            f", from a reference photo ({len(starting_from) // 1024} KB, "
            f"strength={reference_strength})"
            if starting_from
            else ""
        )
        + (
            ", with the cast: " + ", ".join(str(one.get("name")) for one in with_cast)
            if with_cast
            else ""
        )
    )
    generation_progress.submitting("openai_image")
    remember_failure("openai_image", "")
    image_bytes, failure_detail = _request_openai_image(endpoint, payload)
    if image_bytes is None:
        logger.error(
            f"openai image generation failed: term={search_term!r}, "
            f"detail={failure_detail}"
        )
        # 原话留给上层：这一句是用户唯一能看到的东西。
        remember_failure("openai_image", failure_detail)
        return []

    try:
        image_path, width, height = _save_openai_image_file(image_bytes, save_dir)
    except _OpenAIImageDecodeError as e:
        # 兼容层可能返回 200 但 body 不是图片（如伪装成 JSON 的 HTML 错误页、
        # 网关的降级提示页）。图片无法解码属于"该次生成已失败"，按素材源
        # 约定返回空列表让上层跳过该关键词继续，而不是让异常中断整个任务。
        logger.error(
            "openai image response is not a decodable image, skipping term: "
            f"term={search_term!r}, error={type(e).__name__}, detail={e}"
        )
        remember_failure(
            "openai_image", f"the answer was not a picture this can read: {e}"
        )
        return []
    item = MaterialInfo()
    item.provider = "openai_image"
    item.url = image_path
    item.duration = clip_duration
    item.source_info = {
        "provider": "openai_image",
        "search_term": search_term,
        "rendition": {
            "id": None,
            "width": width,
            "height": height,
        },
    }
    return [item]


def generate_images_codex(
    search_term: str,
    minimum_duration: int,
    video_aspect: VideoAspect = VideoAspect.portrait,
    save_dir: str = "",
    *,
    context=None,
) -> List[MaterialInfo]:
    """Obtain one Codex image using the existing PNG material representation."""
    aspect = VideoAspect(video_aspect)
    if minimum_duration <= 0:
        return []
    try:
        context = context if context is not None else codex_image.capture_context()
        codex_image.assert_current(context)
        # Independent of the OpenAI-compatible provider's template and settings.
        prompt = (
            f"Create one image depicting: {search_term}. "
            f"Compose the image for a {aspect.value} video frame."
        )
        generation_progress.submitting("codex_image")
        image_bytes = codex_image.generate_image(prompt, context)
        codex_image.assert_current(context)
        try:
            image_path, width, height = _save_openai_image_file(image_bytes, save_dir)
        except _OpenAIImageDecodeError:
            raise codex_image.CodexImageError("codex.image.invalid_result") from None
        except OSError:
            raise codex_image.CodexImageError("codex.image.save_failed") from None
        codex_image.assert_current(context)
    except codex_image.CodexImageError as error:
        raise CodexImageMaterialError(error) from None
    item = MaterialInfo()
    item.provider = "codex_image"
    item.url = image_path
    item.duration = max(int(minimum_duration), 1)
    item.source_info = {
        "provider": "codex_image",
        "search_term": search_term,
        "rendition": {"id": None, "width": width, "height": height},
    }
    return [item]


# =============================================================================
# YouTube thumbnail
#
# 封面和场景素材走的是同一个文生图端点，但它不是素材：它不进时间线，不需要
# 烘成 mp4，而且它的尺寸由"要发到哪里"决定，不由配置决定。
# =============================================================================

#: 成品封面的像素尺寸。1280x720 是 YouTube 自己给 16:9 封面的推荐值；竖版和
#: 方版按成片尺寸走，这样封面和片子是同一个画幅，传上去不会被裁。
YOUTUBE_THUMBNAIL_PIXELS = {
    VideoAspect.landscape: (1280, 720),
    VideoAspect.portrait: (1080, 1920),
    VideoAspect.square: (1080, 1080),
}
#: 向模型请求的尺寸。OpenAI 官方接口只接受模型规定的那几个尺寸，所以这里
#: 请求最接近的那一个，再裁到上面的成品尺寸。
YOUTUBE_THUMBNAIL_REQUEST_SIZES = {
    VideoAspect.landscape: "1536x1024",
    VideoAspect.portrait: "1024x1536",
    VideoAspect.square: "1024x1024",
}


class ThumbnailImageError(RuntimeError):
    """封面没生成出来。失败一律点名，不静默换源，也不留下半张图。"""


def generate_thumbnail_image(
    prompt: str,
    video_aspect: VideoAspect,
    target_path: str,
) -> tuple[int, int]:
    """按画幅生成一张封面，裁到成品尺寸后写到 ``target_path``。

    为什么不复用 ``generate_images_openai``
    --------------------------------------
    那个函数的尺寸可以被 ``openai_image_size`` 全局覆盖，因为它服务的是场景
    素材：本地网关支持任意分辨率时，用户会把它设成成片尺寸。但封面的形状是
    由"这条片子是 9:16 还是 16:9"决定的——拿一个为竖版素材配的 1024x1536 去
    出一张 16:9 的封面，传到 YouTube 会被两边裁掉，而主体通常正在那里。

    所以这里按画幅取尺寸，不读那项配置；端点、模型、鉴权和解码保护仍然和
    素材共用同一条路径。

    The size comes from the aspect ratio, not from ``openai_image_size``: that
    setting exists for scene materials and may be portrait while the video is
    landscape, which YouTube would crop from both sides.
    """
    aspect = VideoAspect(video_aspect)
    text = str(prompt or "").strip()
    if not text:
        raise ThumbnailImageError("no thumbnail description to draw from")

    endpoint, model = _openai_image_endpoint()
    payload = {
        "model": model,
        "prompt": text,
        "n": 1,
        "size": YOUTUBE_THUMBNAIL_REQUEST_SIZES[aspect],
    }
    logger.info(
        f"generating a {aspect.value} youtube thumbnail: model={model}, "
        f"size={payload['size']}"
    )
    generation_progress.submitting("openai_image")
    # 两种失败都要接住。``_request_openai_image`` 重试到头是**返回**
    # ``(None, detail)``，而"请求可能已经送达但没拿回结果"（连接被拒、读超时、
    # 重定向）是**抛** ``OpenAIImagePaidResultError``——它为素材那条循环而设,
    # 目的是立刻停住后面的付费请求。封面只出一张图,没有后续请求要停,所以
    # 这里把它翻译成一句点名的失败。
    #
    # 不接住的代价是具体的：出图服务没开着时它会穿过 FastAPI 变成一个没有
    # 响应体的 500,编辑器拿不到任何可显示的文案,按钮按下去像什么都没发生。
    try:
        image_bytes, failure_detail = _request_openai_image(endpoint, payload)
    except OpenAIImagePaidResultError as exc:
        # 本地装机最常见的失败是"出图服务根本没开着"。那条原始文案讲的是
        # 重复计费的风险，对着一个本机端口说这些毫无意义，而真正该说的
        # ——哪个地址没人应答——反而埋在一段 urllib3 的栈里。
        cause = exc.__cause__
        if isinstance(
            cause,
            (requests.exceptions.ConnectionError, requests.exceptions.ConnectTimeout),
        ):
            raise ThumbnailImageError(
                f"the image service at {endpoint} is not answering; start it and "
                "try again"
            ) from exc
        raise ThumbnailImageError(str(exc)) from exc
    if image_bytes is None:
        raise ThumbnailImageError(failure_detail or "the image endpoint failed")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            image = Image.open(io.BytesIO(image_bytes))
            if image.width * image.height > OPENAI_IMAGE_MAX_PIXELS:
                raise ValueError("the generated image is too large")
            image.load()
    except Exception as exc:
        # 兼容层可能返回 200 但 body 不是图片（伪装成 JSON 的 HTML 错误页、
        # 网关的降级提示页）。这里点名"返回的不是一张图"，而不是让一个
        # PIL 异常透给界面。
        raise ThumbnailImageError(
            f"the image endpoint did not return a usable image: "
            f"{type(exc).__name__}: {exc}"
        ) from exc

    with image:
        return _write_thumbnail(image, aspect, target_path)


def _write_thumbnail(
    image: Image.Image, aspect: VideoAspect, target_path: str
) -> tuple[int, int]:
    """把一张图裁成封面的画幅并落盘，返回成品尺寸。

    画出来的封面和从片中取的那一帧走同一条路径：两者都必须是精确的画幅，
    否则 YouTube 会自己裁一次，而它裁掉的往往正是主体。
    """
    width, height = YOUTUBE_THUMBNAIL_PIXELS[VideoAspect(aspect)]
    frame = image.convert("RGB")
    # ``fit`` 按目标比例居中裁切再缩放：来源的尺寸不一定正好是目标比例
    # （模型给回的尺寸可能和请求的不同，片中那一帧则带着成片的画幅）。
    frame = ImageOps.fit(frame, (width, height), method=Image.LANCZOS)
    directory = os.path.dirname(target_path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    # 先写临时文件再替换：封面是固定文件名，直接写的话一次失败就把上一张
    # 可用的封面毁掉了。
    staging = f"{target_path}.{uuid.uuid4().hex[:8]}.part"
    try:
        frame.save(staging, format="PNG")
        os.replace(staging, target_path)
    except OSError as exc:
        if os.path.exists(staging):
            try:
                os.remove(staging)
            except OSError:
                pass
        raise ThumbnailImageError(f"cannot save the thumbnail: {exc}") from exc
    return width, height


def thumbnail_from_material(
    source_path: str,
    video_aspect: VideoAspect,
    target_path: str,
    *,
    at: float = 0.0,
) -> tuple[int, int]:
    """拿片子里已经有的一张画面当封面。

    Why this is usually the right answer
    ------------------------------------
    封面本来就该是"这条片子里的一个画面"。这些图已经在磁盘上了：不用再跑一次
    文生图，不用等本机那几分钟，也不会出现一张和成片对不上的封面——而重新
    生成一张最容易出的毛病恰恰是这个。

    素材多半是 mp4：图片在出图那一刻就被烘成了带运镜的片段
    (``render_image_zoom_video``)，所以这里要从片段里取一帧，而不是去找原图。
    默认取第 0 秒：zoom 是从 1.0 倍开始往里推的，所以第一帧是这张图最完整的
    样子。``at`` 可以指定别的时间。
    """
    aspect = VideoAspect(video_aspect)
    if not source_path or not os.path.isfile(source_path):
        raise ThumbnailImageError("that scene's picture is missing from disk")

    # 延迟导入：video 会拉起 moviepy 和 numpy。封面这条路很少走，不该让
    # 每一次 import material 都付这个代价。
    from app.services import video as video_service

    kind = "image" if _is_image_material(source_path) else "video"
    clip = None
    try:
        if kind == "image":
            clip, _resolved = video_service._open_image_clip_with_fallback(source_path)
            raw = clip.get_frame(0)
        else:
            clip = video_service._open_video_clip_quietly(source_path)
            duration = float(getattr(clip, "duration", 0.0) or 0.0)
            # 取帧的时间点要落在片段里面。超出末尾时 moviepy 会读到空帧，
            # 那会变成一张全黑的封面——而全黑的封面看起来就像这个功能坏了。
            moment = max(0.0, float(at))
            if duration > 0:
                moment = min(moment, max(0.0, duration - 0.05))
            raw = clip.get_frame(moment)
    except Exception as exc:
        raise ThumbnailImageError(
            f"cannot read a picture out of {os.path.basename(source_path)}: {exc}"
        ) from exc
    finally:
        if clip is not None:
            video_service.close_clip(clip)

    try:
        frame = Image.fromarray(raw)
    except Exception as exc:
        raise ThumbnailImageError(
            f"that scene's picture could not be read as an image: {exc}"
        ) from exc
    with frame:
        return _write_thumbnail(frame, aspect, target_path)


def _is_image_material(path: str) -> bool:
    return os.path.splitext(path)[1].lower() in {
        ".png",
        ".jpg",
        ".jpeg",
        ".webp",
        ".bmp",
    }


def _render_openai_image_video(
    image_path: str, clip_duration: int, image_motion: ImageMotion = ImageMotion.zoom
) -> str:
    """
    把生成的图片渲染成 mp4 片段，复用 local 素材的"图片 → 动态片段"管线。

    渲染失败返回空字符串，由调用方停止后续付费请求。
    """
    try:
        return video.render_image_zoom_video(
            image_path, clip_duration, image_motion=image_motion
        )
    except Exception as e:
        logger.error(
            "failed to render generated image as a video clip: "
            f"image={image_path}, error={type(e).__name__}, detail={e}"
        )
        return ""


def _terms_to_cover(
    search_terms: List[str], required_duration: float, max_clip_duration: int
) -> Iterator[str]:
    """按顺序吐出关键词；一轮不够铺满旁白时从头再来一轮。

    产出总数封顶在"铺满旁白所需的张数"，也就是
    ``ceil(旁白时长 / 单段时长)``。调用方仍然在累计到足够时长时就 break,
    所以这里只是把上限放开到真正需要的张数,不会凭空多生成。

    ``max_clip_duration`` 读不出来时按 1 秒算：宁可多绕几轮由调用方的
    时长判断收住，也不要除零。
    """
    terms = [term for term in (search_terms or []) if str(term).strip()]
    if not terms:
        return
    try:
        hold = max(1.0, float(max_clip_duration))
    except (TypeError, ValueError):
        hold = 1.0
    try:
        needed = max(1, math.ceil(float(required_duration) / hold))
    except (TypeError, ValueError, ZeroDivisionError):
        needed = len(terms)
    if needed > len(terms):
        logger.info(
            f"{len(terms)} keywords hold {len(terms) * hold:.0f}s but the "
            f"narration needs {required_duration:.0f}s; generating "
            f"{needed} pictures by cycling the keywords"
        )
    for position in range(max(needed, len(terms))):
        yield terms[position % len(terms)]


def _clips_already_paid_for(
    task_id: str,
    material_directory: str,
    provider: str,
    max_clip_duration: int,
    image_motion: ImageMotion,
) -> tuple[list[str], list[dict[str, Any]], float]:
    """这个任务上一轮已经生成并渲好的片段，接着用而不是重新买一遍。

    文生图按张计费。一个任务跑到第 29 张时连接被掐断，那 29 张已经付过钱、
    已经渲成 mp4、已经写进任务清单——重跑一次素材阶段就把这 29 笔重新付了
    一遍，而且得到的还是另外 29 张不一样的图。

    靠文件名认人，不靠清单里的数字：片段名是"图片内容 + 时长 + 运镜"的内容
    寻址（见 ``video.image_clip_suffix``），所以时长或运镜一改，上一轮的片段
    就对不上后缀，会被整批放过去重新生成——这正是想要的，用那批片段拼出来的
    成片节奏已经不是用户现在要的了。

    画风（``prompt_template``）没有进文件名，所以改画风后接着跑会留着旧画风
    的图。这里不去管它：换画风会开一条新任务（新的 task_id、新的目录），能走
    到这个函数的只有"接着把这条任务没出完的图出完"。

    Text-to-image bills per picture. A task cut off at its 29th picture has
    already paid for those 29, rendered them to mp4 and recorded them in the
    manifest; re-running the materials stage from scratch pays all 29 again
    and gets 29 *different* pictures for the money.

    Recognition is by filename, not by the manifest's numbers: a clip name
    content-addresses the image, the duration and the motion, so changing the
    hold or the motion makes the whole batch stop matching and be generated
    again — which is what should happen, because a video cut from those clips
    no longer has the rhythm the user asked for.
    """
    try:
        recorded = task_artifacts.read_script_data(task_id).get("material_sources")
    except Exception as exc:
        logger.warning(
            "cannot read the earlier material records, generating from the "
            f"first keyword: task_id={task_id}, error={type(exc).__name__}, "
            f"detail={exc}"
        )
        return [], [], 0.0
    if not isinstance(recorded, list) or not recorded:
        return [], [], 0.0

    suffix = video.image_clip_suffix(max_clip_duration, image_motion)
    paths: list[str] = []
    sources: list[dict[str, Any]] = []
    seen: set[str] = set()
    total = 0.0
    for record in recorded:
        if not isinstance(record, dict):
            continue
        if str(record.get("provider") or "") != provider:
            continue
        name = str(record.get("local_file") or "")
        if not name or not name.endswith(suffix):
            continue
        clip = os.path.join(material_directory, os.path.basename(name))
        key = os.path.normcase(os.path.abspath(clip))
        if key in seen:
            continue
        if not video.rendered_clip_is_usable(clip):
            # 文件被删了或者当时没写完。缺的那一张照常重新生成，但不能因为
            # 一张坏片就把其余完好的片段也一起丢掉重买。
            logger.info(f"an earlier clip is gone or unusable, skipping: {name}")
            continue
        seen.add(key)
        paths.append(clip)
        sources.append(record)
        try:
            held = float(record.get("duration") or 0.0)
        except (TypeError, ValueError):
            held = 0.0
        total += min(float(max_clip_duration), held) if held > 0 else 0.0

    if paths:
        logger.info(
            f"continuing where the earlier run stopped: {len(paths)} picture(s) "
            f"already generated and rendered for this task cover "
            f"{total:.0f}s; they are not generated or paid for again"
        )
    return paths, sources, total


def _download_videos_openai_image_on_demand(
    *,
    task_id: str,
    search_terms: List[str],
    video_aspect: VideoAspect,
    audio_duration: float,
    max_clip_duration: int,
    material_directory: str,
    image_motion: ImageMotion = ImageMotion.zoom,
    image_generator: Callable[..., List[MaterialInfo]] | None = None,
    provider: str = "openai_image",
    codex_image_context=None,
    prompt_template: str = "",
    continue_unfinished: bool = False,
    reference_image: str = "",
    reference_strength: float | None = None,
    reference_follow: str = "",
    cast_references: list | None = None,
) -> List[str]:
    """
    按脚本片段顺序逐张生成 OpenAI 兼容文生图素材，凑够所需总时长立即停止。

    与 WaveSpeed 按需生成同一付费安全语义：文生图按张计费，先全量生成再
    挑选会为用不到的画面付费。每张图片生成后立即渲染成 mp4 片段并累计
    有效时长（与库存流程一致，按片段时长封顶），累计达到所需配音时长后
    不再发起新的付费请求。明确拒绝的单张图片可跳过；请求结果不明、付费
    结果下载失败或本地渲染失败时必须终止任务，避免后续关键词再次计费。
    """
    # 直接调用素材服务也要在付费请求前校验，不能生成后才发现效果参数无效。
    image_motion = ImageMotion(image_motion)
    if not material_directory:
        # 生成图片按任务计费且不可复用，默认落在任务目录便于追溯。
        material_directory = utils.task_dir(task_id)

    video_paths: List[str] = []
    material_sources: list[dict[str, Any]] = []
    total_duration = 0.0

    # 非正数配音时长会让"累计达到所需时长"的判断失去意义，直接空手返回，
    # 避免为不可能凑够的任务持续按张付费（与 Seedance 预检语义一致）。
    try:
        required_duration = float(audio_duration)
    except (TypeError, ValueError):
        required_duration = 0.0
    if required_duration <= 0:
        logger.warning(
            "skip openai image generation because required audio duration is "
            f"not positive: duration={audio_duration}"
        )
        _persist_material_sources(task_id, material_sources)
        return video_paths

    # 上一轮已经买下并渲好的片段先接上，剩下的缺口才去发付费请求。
    #
    # 只有"把这条任务铺满旁白"的那一趟才接。默认必须是关的：编辑器里重生成
    # 一张图走的是同一个函数（见 ``scene_editor._produce_material``），而它要
    # 的是"照我刚填的提示词重画一张"。那一趟的 ``audio_duration`` 只有一段
    # 片长,任务目录里随便哪一张旧图都"够"——于是用户改了提示词,拿回来的却是
    # 片子里已经在用的那张微波炉。
    #
    # Only the pass that fills a whole narration picks up earlier clips. The
    # default must be off: regenerating one picture in the editor goes through
    # this same function, and it asks for a fresh picture from the prompt just
    # typed. That call's ``audio_duration`` is a single clip, so any old
    # picture in the task folder already "covers" it — which is how a changed
    # prompt came back as the microwave the video was already using.
    done_paths, done_sources, done_duration = (
        _clips_already_paid_for(
            task_id, material_directory, provider, max_clip_duration, image_motion
        )
        if continue_unfinished
        else ([], [], 0.0)
    )
    video_paths.extend(done_paths)
    material_sources.extend(done_sources)
    total_duration += done_duration
    if total_duration >= required_duration:
        logger.success(
            f"the {len(video_paths)} picture(s) this task already generated "
            f"cover the narration ({total_duration:.1f}s of "
            f"{required_duration:.1f}s); nothing left to generate"
        )
        _persist_material_sources(task_id, material_sources)
        return video_paths

    if image_generator is None:
        image_generator = generate_images_openai
    generation_options = {}
    # Codex 那条路自己拼提示词（见 ``generate_images_codex``），从来不吃这个
    # 模板，所以只有 OpenAI 兼容那条传。为空时一个参数都不多传，注入假生成
    # 器的调用方看到的签名和以前完全一样。
    if prompt_template and provider != "codex_image":
        generation_options["prompt_template"] = prompt_template
    # 底图同理：只有 OpenAI 兼容那条路认它。给了底图却用着不认它的源时要
    # 说出来，不能默默画一张没有底图的图——用户按的那个按钮叫"照这张重画"。
    starting_from = str(reference_image or "").strip()
    if starting_from:
        if provider != "openai_image":
            raise ValueError(
                f"video source {provider!r} cannot draw from a reference photo; "
                f"only openai_image can"
            )
        generation_options["reference_image"] = starting_from
        if reference_strength is not None:
            generation_options["reference_strength"] = float(reference_strength)
        if str(reference_follow or "").strip():
            generation_options["reference_follow"] = str(reference_follow).strip()
    # The cast's pictures, the same way: only the local image server draws
    # with them, and a source that cannot must say so rather than draw a
    # stranger where the scene's character should be.
    if cast_references:
        if provider != "openai_image":
            raise ValueError(
                f"video source {provider!r} cannot draw with the cast's pictures; "
                f"only openai_image can"
            )
        generation_options["references"] = list(cast_references)
    if provider == "codex_image":
        try:
            codex_image_context = (
                codex_image_context
                if codex_image_context is not None
                else codex_image.capture_context()
            )
            codex_image.assert_current(codex_image_context)
        except codex_image.CodexImageError as error:
            raise CodexImageMaterialError(error) from None
        generation_options["context"] = codex_image_context

    # 关键词用完但旁白还没铺满时再绕一圈。
    #
    # 12 个关键词、每段 2 秒只有 24 秒画面，而旁白有 72 秒。以前这里到这
    # 就收工，缺口留给渲染器循环播放——于是成片从第 13 段起全是前面画面的
    # 重播。需要几张图应该由"旁白多长、一张图停多久"决定，而不是由模型
    # 一次吐了几个关键词决定。
    #
    # 同一个关键词再生成一次得到的是另一张图（随机种子不同），所以补出来
    # 的是新画面，不是同一张图播两遍。
    #
    # How many pictures are needed follows from the narration length and how
    # long one picture holds, not from how many keywords the model happened
    # to return. Twelve keywords at two seconds cover 24s of a 72s narration;
    # the renderer used to paper over the rest by replaying earlier pictures.
    # Generating from the same keyword again yields a different image, so the
    # gap is filled with new pictures rather than repeats.
    #
    # 这会比以前多发若干次付费请求，上限是"铺满旁白所需的张数"——也就是
    # 本来就该生成的张数，不会超出。
    # 已经出完的那几张对应的关键词要跳过：一次产出一张图，第 N 张图就是第
    # N 个关键词，所以从第 len(video_paths)+1 个关键词接着往下走。
    # One picture comes out per keyword, so the Nth picture is the Nth keyword
    # and a resumed run picks the keywords up after the ones already answered.
    for search_term in itertools.islice(
        _terms_to_cover(search_terms, required_duration, max_clip_duration),
        len(video_paths),
        None,
    ):
        try:
            items = image_generator(
                search_term=search_term,
                minimum_duration=max_clip_duration,
                video_aspect=video_aspect,
                save_dir=material_directory,
                **generation_options,
            )
        except OpenAIImagePaidResultError:
            _persist_material_sources(task_id, material_sources)
            raise
        for item in items:
            video_file = _render_openai_image_video(
                item.url, max_clip_duration, image_motion=image_motion
            )
            if not video_file:
                _persist_material_sources(task_id, material_sources)
                if provider == "codex_image":
                    raise CodexImageMaterialError(
                        codex_image.CodexImageError("codex.image.render_failed")
                    )
                raise OpenAIImagePaidResultError(
                    "generated image could not be rendered locally"
                )
            if provider == "codex_image":
                try:
                    codex_image.assert_current(codex_image_context)
                except codex_image.CodexImageError as error:
                    _persist_material_sources(task_id, material_sources)
                    raise CodexImageMaterialError(error) from None
            logger.info(f"image material rendered: {video_file}")
            video_paths.append(video_file)
            try:
                material_sources.append(_material_source_record(item, video_file))
            except Exception as source_error:
                # 与库存源一致：来源记录异常不能把已经付费生成并成功渲染的
                # 素材当作失败，更不能阻断视频生成。
                logger.warning(
                    "failed to prepare generated material source record: "
                    f"provider={provider}, "
                    f"error={type(source_error).__name__}, detail={source_error}"
                )
            total_duration += min(max_clip_duration, item.duration)
            # 与 WaveSpeed 相同用 >= 判断：恰好凑够时再生成一张就多付一次费。
            # 内外两处判断必须保持同一语义。
            if total_duration >= required_duration:
                break
        if total_duration >= required_duration:
            logger.info(
                "generated image materials cover the required duration, stop "
                f"generating more images: generated={total_duration:.1f}s, "
                f"required={required_duration:.1f}s"
            )
            break

    logger.success(f"generated and rendered {len(video_paths)} image materials")
    _persist_material_sources(task_id, material_sources)
    return video_paths


def _search_videos_with_cache(
    provider: str,
    search_videos: Callable[..., List[MaterialInfo]],
    search_term: str,
    minimum_duration: int,
    video_aspect: VideoAspect,
) -> List[MaterialInfo]:
    """
    统一处理三个在线素材源的 24 小时搜索缓存。

    缓存只包裹搜索 API，不改变后续视频下载与去重逻辑。远端返回空列表时不写
    缓存，因为现有 provider 接口使用空列表同时表示“没有结果”和“请求失败”；
    在两者尚未拆分为明确结果类型前，宁可下次重试，也不能把临时故障缓存一天。
    """
    cache_args = {
        "provider": provider,
        "search_term": search_term,
        "minimum_duration": minimum_duration,
        "video_aspect": video_aspect,
    }

    def load_cache_safely() -> List[MaterialInfo] | None:
        try:
            return material_cache.load_material_search_cache(**cache_args)
        except Exception as exc:
            # 缓存是可选优化，任何缓存实现异常都必须按未命中处理，不能阻断
            # Pexels、Pixabay 或 Coverr 的正常远端搜索。
            logger.warning(
                "material search cache read failed, continue with remote search: "
                f"provider={provider}, error={type(exc).__name__}, detail={exc}"
            )
            return None

    def load_matching_cache() -> tuple[List[MaterialInfo] | None, int]:
        cached_items = load_cache_safely()
        if cached_items is None:
            return None, 0

        filtered_cached_items = _filter_materials_by_aspect(
            cached_items,
            video_aspect,
        )
        ignored_count = len(cached_items) - len(filtered_cached_items)
        if ignored_count:
            # 旧版本缓存可能混入其它方向的素材。即使仍有少量可用条目，也要刷新
            # 完整候选集，否则在缓存有效期内会反复使用同一批少量视频。
            return None, ignored_count
        return filtered_cached_items, 0

    cached_items, ignored_count = load_matching_cache()
    if cached_items is not None:
        return cached_items
    if ignored_count:
        logger.info(
            "material search cache contains mismatched orientations, "
            f"refresh from provider: provider={provider}, term={search_term!r}, "
            f"ignored={ignored_count}"
        )

    cache_lock = material_cache.get_material_search_cache_lock(**cache_args)
    with cache_lock:
        # 等待相同搜索条件的线程完成后再次读取，避免多个 API 任务在首次缓存
        # 未命中时同时请求远端，降低第三方接口限流和风控触发概率。
        cached_items, _ = load_matching_cache()
        if cached_items is not None:
            return cached_items

        items = search_videos(
            search_term=search_term,
            minimum_duration=minimum_duration,
            video_aspect=video_aspect,
        )
        # Provider 正常会写入当前关键词，但测试替身、第三方扩展或旧实现可能
        # 遗漏或携带错误值。缓存读取会根据缓存键恢复该字段，因此远端结果也在
        # 同一入口校正，保证首次搜索与缓存命中的任务来源记录保持一致。
        for item in items:
            if isinstance(item.source_info, dict):
                item.source_info = dict(item.source_info)
                item.source_info["search_term"] = search_term
        if items:
            try:
                material_cache.save_material_search_cache(
                    **cache_args,
                    items=items,
                )
            except Exception as exc:
                logger.warning(
                    "material search cache write failed, use remote results: "
                    f"provider={provider}, error={type(exc).__name__}, detail={exc}"
                )
        return items


def _search_terms_in_parallel(
    search_terms: List[str],
    search_videos: Callable[[str, int, VideoAspect], List[MaterialInfo]],
    minimum_duration: int,
    video_aspect: VideoAspect,
) -> list[tuple[str, List[MaterialInfo]]]:
    """并行搜索关键词，失败的关键词返回空结果，不阻断其它素材。"""
    if not search_terms:
        return []

    workers = min(_get_material_concurrency(), len(search_terms))
    if workers == 1:
        results = []
        for search_term in search_terms:
            try:
                items = search_videos(
                    search_term=search_term,
                    minimum_duration=minimum_duration,
                    video_aspect=video_aspect,
                )
            except Exception as exc:
                logger.error(
                    "failed to search material videos: "
                    f"search_term={search_term!r}, "
                    f"error={type(exc).__name__}, detail={exc}"
                )
                items = []
            logger.info(f"found {len(items)} videos for '{search_term}'")
            results.append((search_term, items))
        return results

    futures = {}
    with ThreadPoolExecutor(
        max_workers=workers,
        thread_name_prefix="material-search",
    ) as executor:
        for search_term in search_terms:
            futures[executor.submit(
                copy_context().run,
                logging_utils.bind_log_scope(search_videos),
                search_term,
                minimum_duration,
                video_aspect,
            )] = search_term

        results = []
        for future in futures:
            search_term = futures[future]
            try:
                items = future.result()
            except Exception as exc:
                logger.error(
                    "failed to search material videos: "
                    f"search_term={search_term!r}, "
                    f"error={type(exc).__name__}, detail={exc}"
                )
                items = []
            logger.info(f"found {len(items)} videos for '{search_term}'")
            results.append((search_term, items))
        return results


def _report_material_downloaded(
    position: int,
    total: int,
    item: MaterialInfo,
    saved_video_path: str,
    on_downloaded: Callable[[MaterialInfo], None] | None,
) -> None:
    """
    记录一个素材已下载完成，并通知调用方更新进度。

    始终在发起下载的线程里调用，逐文件日志和进度更新不依赖下载并发数。
    """
    description = os.path.basename(saved_video_path)
    try:
        size_mb = os.path.getsize(saved_video_path) / _BYTES_PER_MEGABYTE
        description += f" ({size_mb:.1f} MB)"
    except OSError:
        # 文件大小只是辅助信息，读不到时不影响下载结果。
        pass
    logger.info(f"downloaded material {position}/{total}: {description}")
    if on_downloaded is None:
        return
    try:
        on_downloaded(item)
    except Exception as exc:
        # 进度只是展示信息。回调失败（例如状态后端暂时不可用）不能让已经
        # 成功下载的素材作废，更不能中断整个任务。
        logger.warning(
            "failed to report material download progress: "
            f"error={type(exc).__name__}, detail={exc}"
        )


def _covered_duration_reporter(
    progress_callback: Callable[[float], None] | None,
    required_duration: float,
    max_clip_duration: int,
) -> Callable[[MaterialInfo], None] | None:
    """
    生成逐素材回调：把“已覆盖的配音时长”换算成 0~1 的下载进度。

    口径与下载循环的停止条件一致——每个素材最多贡献一个片段时长，覆盖到
    所需时长即完成，因此超出部分封顶为 1.0。没有进度回调时返回 None。
    """
    if progress_callback is None:
        return None
    covered_duration = 0.0

    def report(item: MaterialInfo) -> None:
        nonlocal covered_duration
        covered_duration += min(max_clip_duration, item.duration)
        fraction = 1.0
        if required_duration > 0:
            fraction = min(1.0, covered_duration / required_duration)
        progress_callback(fraction)

    return report


def _download_materials_in_parallel(
    materials: List[tuple[str, MaterialInfo]],
    material_directory: str,
    on_downloaded: Callable[[MaterialInfo], None] | None = None,
) -> list[tuple[str, MaterialInfo, str]]:
    """
    并行下载一轮素材，保留调用方传入的候选顺序。

    每个素材下载成功后记录一条日志并调用 ``on_downloaded``，调用方据此更新
    任务进度。回调和日志都发生在调用本函数的线程里。
    """
    if not materials:
        return []

    total = len(materials)
    workers = min(_get_material_concurrency(), total)
    if workers == 1:
        downloaded = []
        for position, (search_term, item) in enumerate(materials, start=1):
            try:
                saved_video_path = save_video(
                    video_url=item.url,
                    save_dir=material_directory,
                )
            except Exception as exc:
                logger.error(
                    "failed to download material video: "
                    f"provider={item.provider}, "
                    f"error={type(exc).__name__}, "
                    f"detail={_redact_request_error(exc, item.url)}"
                )
                continue
            if saved_video_path:
                downloaded.append((search_term, item, saved_video_path))
                _report_material_downloaded(
                    position, total, item, saved_video_path, on_downloaded
                )
        return downloaded

    futures = {}
    with ThreadPoolExecutor(
        max_workers=workers,
        thread_name_prefix="material-download",
    ) as executor:
        for search_term, item in materials:
            futures[executor.submit(
                copy_context().run,
                logging_utils.bind_log_scope(save_video),
                item.url,
                material_directory,
            )] = (search_term, item)

        downloaded = []
        for position, future in enumerate(futures, start=1):
            search_term, item = futures[future]
            try:
                saved_video_path = future.result()
            except Exception as exc:
                logger.error(
                    "failed to download material video: "
                    f"provider={item.provider}, "
                    f"error={type(exc).__name__}, "
                    f"detail={_redact_request_error(exc, item.url)}"
                )
                continue
            if saved_video_path:
                downloaded.append((search_term, item, saved_video_path))
                _report_material_downloaded(
                    position, total, item, saved_video_path, on_downloaded
                )
        return downloaded


def _select_materials_until_duration(
    materials: List[tuple[str, MaterialInfo]],
    max_clip_duration: int,
    audio_duration: float,
    current_duration: float = 0.0,
) -> List[tuple[str, MaterialInfo]]:
    """
    按候选顺序选取一轮素材，避免并发时下载已经超过配音时长的候选。

    返回 ``materials`` 的前缀子集：从第一个候选开始累加，累加时长首次
    超过配音时长时停止（含超出的那一个）。调用方据此前缀属性判断哪些
    候选在本轮被实际尝试。
    """
    selected = []
    total_duration = current_duration
    for material in materials:
        selected.append(material)
        total_duration += min(max_clip_duration, material[1].duration)
        if total_duration > audio_duration:
            break
    return selected


def download_videos(
    task_id: str,
    search_terms: List[str],
    source: str = "pexels",
    video_aspect: VideoAspect = VideoAspect.portrait,
    video_concat_mode: VideoConcatMode = VideoConcatMode.random,
    audio_duration: float = 0.0,
    max_clip_duration: int = 5,
    match_script_order: bool = False,
    progress_callback: Callable[[float], None] | None = None,
    image_motion: ImageMotion = ImageMotion.zoom,
    jalapeno_video_endpoint: volcengine_seedance.SeedanceEndpoint | None = None,
    codex_image_context=None,
    image_prompt_template: str = "",
    continue_unfinished: bool = False,
    reference_image: str = "",
    reference_strength: float | None = None,
    reference_follow: str = "",
    cast_references: list | None = None,
) -> List[str]:
    """
    搜索并下载覆盖配音时长所需的素材，返回本地文件路径。

    ``cast_references`` are the pictures of the cast members one scene shows
    (``cast.references_for``). Like ``reference_image`` they belong to a call
    that draws one picture, from the editor.

    ``continue_unfinished`` 只有出片流水线的素材阶段会打开：它表示"这是
    把这条任务铺满旁白的那一趟，上一趟已经买下的画面接着用"。编辑器里
    重生成单张图不能打开它，否则用户改了提示词还是拿回那张旧图。

    ``image_prompt_template`` 只对文生图的素材源有意义：任务记下的画风模板
    要能盖过 config.toml "现在"的值。留空就按配置来，与以前一致。

    ``progress_callback`` 可选：库存素材（Pexels、Pixabay、Coverr）每下完一个
    文件就以 0~1 的完成比例调用一次，供任务层推进进度条。按需生成的付费
    素材源不报告下载进度。

    ``reference_image``/``reference_strength`` 只对 OpenAI 兼容的文生图源有
    意义：照着一张真实照片重画这一张（见 ``generate_images_openai``）。它是
    编辑器里"照一张照片重画"那个按钮的那一半，所以只会在一次只出一张图的
    调用里出现——铺满整条旁白的那一趟没有"哪一张的底图"这回事。
    """
    provider = "pexels"
    remote_search_videos = search_videos_pexels
    if source == "pixabay":
        provider = "pixabay"
        remote_search_videos = search_videos_pixabay
    elif source == "coverr":
        provider = "coverr"
        remote_search_videos = search_videos_coverr

    def search_videos(
        search_term: str,
        minimum_duration: int,
        video_aspect: VideoAspect,
    ) -> List[MaterialInfo]:
        return _search_videos_with_cache(
            provider=provider,
            search_videos=remote_search_videos,
            search_term=search_term,
            minimum_duration=minimum_duration,
            video_aspect=video_aspect,
        )

    material_directory = config.app.get("material_directory", "").strip()
    if material_directory == "task":
        material_directory = utils.task_dir(task_id)
    elif material_directory and not os.path.isdir(material_directory):
        material_directory = ""

    if source == "infistar":
        return _download_videos_infistar_on_demand(
            task_id=task_id, search_terms=search_terms, video_aspect=video_aspect,
            audio_duration=audio_duration, max_clip_duration=max_clip_duration,
        )
    if source == "wavespeed":
        # AI 生成按条计费，不能沿用库存源"先为全部关键词取回候选、再挑选"
        # 的流程，否则会为用不到的片段付费。生成源改为逐段按需生成，凑够
        # 所需时长立即停止；也不参与 24 小时搜索缓存——产物 URL 是会过期
        # 的签名地址，且复用缓存会让不同任务反复得到同一段生成视频。
        return _download_videos_wavespeed_on_demand(
            task_id=task_id,
            search_terms=search_terms,
            video_aspect=video_aspect,
            audio_duration=audio_duration,
            max_clip_duration=max_clip_duration,
            material_directory=material_directory,
        )
    if source in {"volcengine_seedance", "jalapeno"}:
        # 与 WaveSpeed 相同，方舟官方接口会创建异步付费任务。必须按需逐段
        # 生成，只购买当前配音时长真正需要的素材。
        return _download_videos_seedance_on_demand(
            task_id=task_id,
            search_terms=search_terms,
            video_aspect=video_aspect,
            audio_duration=audio_duration,
            max_clip_duration=max_clip_duration,
            material_directory=material_directory,
            source=source,
            endpoint_snapshot=jalapeno_video_endpoint,
        )
    if source == "ofox":
        # 与 WaveSpeed/方舟相同的按需付费语义：OFox 网关的 /v1/videos 会创建
        # 异步付费任务，必须逐段生成、凑够所需时长立即停止；产物地址是会过
        # 期的临时直链，也不参与 24 小时搜索缓存。
        return _download_videos_ofox_on_demand(
            task_id=task_id,
            search_terms=search_terms,
            video_aspect=video_aspect,
            audio_duration=audio_duration,
            max_clip_duration=max_clip_duration,
            material_directory=material_directory,
        )
    if source == "muapi":
        # MuAPI 的模型端点会创建异步付费任务。逐段提交并在覆盖配音时长后
        # 停止，避免把未使用的脚本关键词也发送到远端。
        return _download_videos_muapi_on_demand(
            task_id=task_id,
            search_terms=search_terms,
            video_aspect=video_aspect,
            audio_duration=audio_duration,
            max_clip_duration=max_clip_duration,
            material_directory=material_directory,
        )
    if source == "metaso_minimax":
        # 秘塔 MiniMax 同样按远端异步任务计费。它与火山方舟的请求体相似，
        # 但任务查询路径和响应结构不同，因此只共享本地按需生成语义，不复用
        # 供应商客户端，避免协议差异渗入素材编排层。
        return _download_videos_metaso_minimax_on_demand(
            task_id=task_id,
            search_terms=search_terms,
            video_aspect=video_aspect,
            audio_duration=audio_duration,
            max_clip_duration=max_clip_duration,
            material_directory=material_directory,
        )
    if source in GENERATED_IMAGE_SOURCES:
        # 与 WaveSpeed 相同的按需付费语义：文生图按张计费，逐段生成、凑够
        # 所需时长立即停止。生成结果是一次性的本地图片文件，也不参与 24
        # 小时搜索缓存——缓存会让不同任务反复拿到同一张图。
        image_options = {}
        if source == "codex_image":
            image_options = {
                "image_generator": generate_images_codex,
                "provider": source,
                "codex_image_context": codex_image_context,
            }
        return _download_videos_openai_image_on_demand(
            task_id=task_id,
            search_terms=search_terms,
            video_aspect=video_aspect,
            audio_duration=audio_duration,
            max_clip_duration=max_clip_duration,
            material_directory=material_directory,
            image_motion=image_motion,
            prompt_template=str(image_prompt_template or ""),
            continue_unfinished=continue_unfinished,
            reference_image=str(reference_image or ""),
            reference_strength=reference_strength,
            reference_follow=str(reference_follow or ""),
            cast_references=cast_references,
            **image_options,
        )

    if cast_references:
        raise ValueError(
            f"video source {source!r} cannot draw with the cast's pictures; "
            f"only openai_image can"
        )
    if str(reference_image or "").strip():
        # 库存素材源是去库里搜一个现成文件，没有"照着这张重画"这回事。默默
        # 忽略底图会让用户以为那个按钮没用——而其实是源不对。
        raise ValueError(
            f"video source {source!r} cannot draw from a reference photo; "
            f"only openai_image can"
        )

    if match_script_order:
        return _download_videos_by_script_order(
            task_id=task_id,
            search_terms=search_terms,
            search_videos=search_videos,
            video_aspect=video_aspect,
            audio_duration=audio_duration,
            max_clip_duration=max_clip_duration,
            material_directory=material_directory,
            progress_callback=progress_callback,
        )

    valid_video_items = []
    valid_video_urls = []
    found_duration = 0.0
    for search_term, video_items in _search_terms_in_parallel(
        search_terms=search_terms,
        search_videos=search_videos,
        minimum_duration=max_clip_duration,
        video_aspect=video_aspect,
    ):
        for item in video_items:
            if item.url not in valid_video_urls:
                valid_video_items.append(item)
                valid_video_urls.append(item.url)
                found_duration += item.duration

    logger.info(
        f"found total videos: {len(valid_video_items)}, required duration: {audio_duration} seconds, found duration: {found_duration} seconds"
    )
    video_paths = []
    material_sources: list[dict[str, Any]] = []

    concat_mode_value = getattr(video_concat_mode, "value", video_concat_mode)
    if concat_mode_value == VideoConcatMode.random.value:
        random.shuffle(valid_video_items)

    total_duration = 0.0
    on_downloaded = _covered_duration_reporter(
        progress_callback, audio_duration, max_clip_duration
    )
    pending_items = list(valid_video_items)
    # 默认/随机路径同样受素材并发配置控制：按串行逻辑的停止条件预选每轮
    # 候选（顺序累加、首次超过配音时长即停）。全部下载成功时，每轮下载集合
    # 与串行逻辑完全一致；下载失败的候选在下一轮用后续候选补足。
    while pending_items and total_duration <= audio_duration:
        batch = []
        projected_duration = total_duration
        for item in pending_items:
            batch.append(item)
            projected_duration += min(max_clip_duration, item.duration)
            if projected_duration > audio_duration:
                break
        for item in batch:
            source_info = item.source_info if isinstance(item.source_info, dict) else {}
            logger.info(
                f"downloading {item.provider} video: "
                f"asset_id={source_info.get('asset_id') or 'unknown'}"
            )
        downloaded_materials = _download_materials_in_parallel(
            materials=[("", item) for item in batch],
            material_directory=material_directory,
            on_downloaded=on_downloaded,
        )
        pending_items = pending_items[len(batch):]
        for _, item, saved_video_path in downloaded_materials:
            try:
                if saved_video_path:
                    logger.info(f"video saved: {saved_video_path}")
                    video_paths.append(saved_video_path)
                    try:
                        material_sources.append(
                            _material_source_record(item, saved_video_path)
                        )
                    except Exception as source_error:
                        # 来源记录异常不能把已经成功下载的素材视为下载失败，更不能
                        # 阻断视频生成；保留供应商和异常类型用于后续定位。
                        logger.warning(
                            "failed to prepare material source record: "
                            f"provider={item.provider}, "
                            f"error={type(source_error).__name__}, detail={source_error}"
                        )
                    seconds = min(max_clip_duration, item.duration)
                    total_duration += seconds
                    if total_duration > audio_duration:
                        logger.info(
                            f"total duration of downloaded videos: {total_duration} seconds, skip downloading more"
                        )
                        break
            except Exception as e:
                logger.error(
                    "failed to download material video: "
                    f"provider={item.provider}, error={type(e).__name__}, "
                    f"detail={_redact_request_error(e, item.url)}"
                )
    logger.success(f"downloaded {len(video_paths)} videos")
    _persist_material_sources(task_id, material_sources)
    return video_paths


def _download_videos_wavespeed_on_demand(
    *,
    task_id: str,
    search_terms: List[str],
    video_aspect: VideoAspect,
    audio_duration: float,
    max_clip_duration: int,
    material_directory: str,
) -> List[str]:
    """
    按脚本片段顺序逐段生成 WaveSpeed 素材，凑够所需总时长立即停止。

    每个关键词天然对应一个脚本片段，生成即付费：先全量生成再挑选会为
    用不到的片段付费。这里每生成一段就立刻下载并累计有效时长（与库存
    流程一致，按片段时长封顶），累计覆盖所需配音时长后不再触发新的生成
    请求。远端明确失败的片段可跳过；状态不明或下载失败的付费任务必须
    保留 ID 并终止本地任务。
    """
    video_paths: List[str] = []
    material_sources: list[dict[str, Any]] = []

    try:
        required_duration = float(audio_duration)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("WaveSpeed audio duration must be finite") from exc
    if not math.isfinite(required_duration):
        raise ValueError("WaveSpeed audio duration must be finite")
    if required_duration <= 0:
        logger.warning(
            "skip WaveSpeed paid generation because required audio duration "
            f"is not positive: duration={required_duration}"
        )
        _persist_material_sources(task_id, material_sources)
        return video_paths

    try:
        clip_duration = int(max_clip_duration)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("WaveSpeed clip duration must be a positive integer") from exc
    if clip_duration <= 0:
        raise ValueError("WaveSpeed clip duration must be a positive integer")

    total_duration = 0.0
    for search_term in search_terms:
        try:
            video_items = generate_videos_wavespeed(
                search_term=search_term,
                minimum_duration=clip_duration,
                video_aspect=video_aspect,
            )
        except WaveSpeedUnconfirmedTaskError as e:
            # 已提交的付费任务状态不明：远端可能仍在运行或已经完成并计费。
            # 继续为后续关键词下单会造成重复生成和重复扣费，因此就地停止，
            # 把 prediction id 交给任务层写入失败状态，供用户找回产物。
            logger.error(
                "stop submitting new wavespeed tasks, the last submitted task "
                f"is unconfirmed: prediction_id={e.prediction_id or 'unknown'}, "
                f"detail={e}"
            )
            _persist_material_sources(task_id, material_sources)
            raise
        for item in video_items:
            saved_video_path = _save_generated_video_with_retry(
                item.url, material_directory, "wavespeed"
            )
            if not saved_video_path:
                source_info = (
                    item.source_info if isinstance(item.source_info, dict) else {}
                )
                prediction_id = str(source_info.get("asset_id") or "").strip()
                _persist_material_sources(task_id, material_sources)
                raise WaveSpeedDownloadError(
                    "WaveSpeed generated a paid video but the result could not be "
                    f"downloaded: id={prediction_id or 'unknown'}",
                    prediction_id=prediction_id,
                )
            logger.info(f"video saved: {saved_video_path}")
            video_paths.append(saved_video_path)
            try:
                material_sources.append(_material_source_record(item, saved_video_path))
            except Exception as source_error:
                # 与库存源一致：来源记录异常不能把已经付费生成并成功下载的
                # 素材当作失败，更不能阻断视频生成。
                logger.warning(
                    "failed to prepare material source record: "
                    f"provider={item.provider}, "
                    f"error={type(source_error).__name__}, detail={source_error}"
                )
            total_duration += min(clip_duration, item.duration)
            # 用 >= 判断:累计时长恰好等于所需时长时已经够用,再生成会
            # 多付一次费用。内外两处判断必须保持同一语义。
            if total_duration >= required_duration:
                break
        if total_duration >= required_duration:
            logger.info(
                "generated materials cover the required duration, stop "
                f"generating more clips: generated={total_duration:.1f}s, "
                f"required={required_duration:.1f}s"
            )
            break
    logger.success(f"generated and downloaded {len(video_paths)} videos")
    _persist_material_sources(task_id, material_sources)
    return video_paths


def _download_videos_seedance_on_demand(
    *,
    task_id: str,
    search_terms: List[str],
    video_aspect: VideoAspect,
    audio_duration: float,
    max_clip_duration: int,
    material_directory: str,
    source: str = "volcengine_seedance",
    endpoint_snapshot: volcengine_seedance.SeedanceEndpoint | None = None,
) -> List[str]:
    """顺序生成 Seedance 素材，覆盖配音时长后立即停止付费下单。"""
    service = jalapeno_video if source == "jalapeno" else volcengine_seedance
    generation_options = (
        {"endpoint_snapshot": endpoint_snapshot}
        if source == "jalapeno" and endpoint_snapshot is not None else {}
    )
    video_paths: List[str] = []
    material_sources: list[dict[str, Any]] = []

    # 付费生成循环必须先验证控制循环次数的两个时长。NaN/Infinity 会让
    # ``total_duration >= audio_duration`` 永远不成立，而非正片段时长会让
    # 累计值无法增长，两者都可能为全部关键词创建无用的付费任务。
    try:
        required_duration = float(audio_duration)
    except (TypeError, ValueError) as exc:
        raise volcengine_seedance.VolcEngineSeedanceError(
            "Seedance audio duration must be a finite number"
        ) from exc
    if not math.isfinite(required_duration):
        raise volcengine_seedance.VolcEngineSeedanceError(
            "Seedance audio duration must be a finite number"
        )
    if required_duration <= 0:
        logger.warning(
            "skip Seedance paid generation because required audio duration is "
            f"not positive: duration={required_duration}"
        )
        _persist_material_sources(task_id, material_sources)
        return video_paths

    try:
        clip_duration = int(max_clip_duration)
    except (TypeError, ValueError, OverflowError) as exc:
        raise volcengine_seedance.VolcEngineSeedanceError(
            "Seedance clip duration must be a positive integer"
        ) from exc
    if clip_duration <= 0:
        raise volcengine_seedance.VolcEngineSeedanceError(
            "Seedance clip duration must be a positive integer"
        )

    total_duration = 0.0
    for search_term in search_terms:
        try:
            video_items = service.generate_videos(
                search_term=search_term,
                minimum_duration=clip_duration,
                video_aspect=video_aspect,
                **generation_options,
            )
        except volcengine_seedance.VolcEngineSeedanceUnconfirmedTaskError as exc:
            # 远端付费任务仍可能成功。立即停止继续下单，并保留任务 ID，方便
            # 用户随后在方舟控制台确认或找回结果。
            logger.error(
                "stop submitting new Seedance tasks because the last paid task "
                f"is unconfirmed: task_id={exc.task_id or 'unknown'}, detail={exc}"
            )
            _persist_material_sources(task_id, material_sources)
            raise
        except volcengine_seedance.VolcEngineSeedanceError as exc:
            logger.error(f"Seedance generation failed before completion: {exc}")
            _persist_material_sources(task_id, material_sources)
            raise

        for item in video_items:
            saved_video_path = _save_generated_video_with_retry(
                item.url, material_directory, source
            )
            if not saved_video_path:
                # 远端任务已完成并产生费用，本地下载失败时必须把远端任务 ID
                # 带回任务状态，便于用户去方舟控制台找回结果。这里直接抛出
                # 专用错误，同时阻止后续关键词继续创建新的付费任务。
                source_info = (
                    item.source_info if isinstance(item.source_info, dict) else {}
                )
                remote_task_id = str(source_info.get("asset_id") or "").strip()
                _persist_material_sources(task_id, material_sources)
                raise volcengine_seedance.VolcEngineSeedanceDownloadError(
                    "Seedance generated a paid video but the result could not be "
                    f"downloaded: id={remote_task_id or 'unknown'}",
                    task_id=remote_task_id,
                )
            logger.info(f"video saved: {saved_video_path}")
            if source == "jalapeno":
                # 同为 480p，不同网关实际可能返回 854 或 864 宽。按下载成片
                # 测量尺寸与时长，保证来源记录准确，避免高估素材覆盖范围。
                try:
                    with VideoFileClip(saved_video_path) as downloaded:
                        actual_duration = float(downloaded.duration)
                        width, height = downloaded.size
                    if not math.isfinite(actual_duration) or actual_duration <= 0:
                        raise ValueError("invalid generated video duration")
                except Exception as exc:
                    remote_task_id = str((item.source_info or {}).get("asset_id") or "")
                    _persist_material_sources(task_id, material_sources)
                    raise volcengine_seedance.VolcEngineSeedanceDownloadError(
                        "Jalapeno Cloud generated a paid video but its local media could not be read",
                        task_id=remote_task_id,
                    ) from exc
                item.duration = actual_duration
                item.source_info = dict(item.source_info or {})
                item.source_info["rendition"] = {
                    **item.source_info.get("rendition", {}),
                    "width": width, "height": height,
                }
            video_paths.append(saved_video_path)
            try:
                material_sources.append(_material_source_record(item, saved_video_path))
            except Exception as source_error:
                logger.warning(
                    "failed to prepare generated material source record: "
                    f"provider={source}, "
                    f"error={type(source_error).__name__}, detail={source_error}"
                )
            total_duration += min(clip_duration, item.duration)
            if total_duration >= required_duration:
                break
        if total_duration >= required_duration:
            logger.info(
                "generated Seedance materials cover the required duration; stop "
                f"submitting paid tasks: generated={total_duration:.1f}s, "
                f"required={required_duration:.1f}s"
            )
            break

    logger.success(
        f"generated and downloaded {len(video_paths)} {source} videos"
    )
    _persist_material_sources(task_id, material_sources)
    return video_paths


def _download_videos_ofox_on_demand(
    *,
    task_id: str,
    search_terms: List[str],
    video_aspect: VideoAspect,
    audio_duration: float,
    max_clip_duration: int,
    material_directory: str,
) -> List[str]:
    """顺序生成 OFox 素材，覆盖配音时长后立即停止付费下单。"""
    video_paths: List[str] = []
    material_sources: list[dict[str, Any]] = []

    # 付费生成循环必须先验证控制循环次数的两个时长。NaN/Infinity 会让
    # ``total_duration >= audio_duration`` 永远不成立，而非正片段时长会让
    # 累计值无法增长，两者都可能为全部关键词创建无用的付费任务。
    try:
        required_duration = float(audio_duration)
    except (TypeError, ValueError) as exc:
        raise ofox.OFoxError("OFox audio duration must be a finite number") from exc
    if not math.isfinite(required_duration):
        raise ofox.OFoxError("OFox audio duration must be a finite number")
    if required_duration <= 0:
        logger.warning(
            "skip OFox paid generation because required audio duration is "
            f"not positive: duration={required_duration}"
        )
        _persist_material_sources(task_id, material_sources)
        return video_paths

    try:
        clip_duration = int(max_clip_duration)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ofox.OFoxError("OFox clip duration must be a positive integer") from exc
    if clip_duration <= 0:
        raise ofox.OFoxError("OFox clip duration must be a positive integer")

    total_duration = 0.0
    for search_term in search_terms:
        try:
            video_items = ofox.generate_videos(
                search_term=search_term,
                minimum_duration=clip_duration,
                video_aspect=video_aspect,
            )
        except ofox.OFoxUnconfirmedTaskError as exc:
            # 远端付费任务仍可能成功。立即停止继续下单，并保留任务 ID，方便
            # 用户随后在 OFox 控制台确认或找回结果。
            logger.error(
                "stop submitting new OFox tasks because the last paid task "
                f"is unconfirmed: task_id={exc.task_id or 'unknown'}, detail={exc}"
            )
            _persist_material_sources(task_id, material_sources)
            raise
        except ofox.OFoxError as exc:
            logger.error(f"OFox generation failed before completion: {exc}")
            _persist_material_sources(task_id, material_sources)
            raise

        # 单个关键词被远端明确判失败（如触发内容审核）时返回空列表：任务已
        # 结束、无计费悬念，跳过该片段继续生成后续关键词。
        for item in video_items:
            saved_video_path = _save_generated_video_with_retry(
                item.url, material_directory, "ofox"
            )
            if not saved_video_path:
                # 远端任务已完成并产生费用，本地下载失败时必须把远端任务 ID
                # 带回任务状态，便于用户去 OFox 控制台找回结果。这里直接抛出
                # 专用错误，同时阻止后续关键词继续创建新的付费任务。
                source_info = (
                    item.source_info if isinstance(item.source_info, dict) else {}
                )
                remote_task_id = str(source_info.get("asset_id") or "").strip()
                _persist_material_sources(task_id, material_sources)
                raise ofox.OFoxDownloadError(
                    "OFox generated a paid video but the result could not be "
                    f"downloaded: id={remote_task_id or 'unknown'}",
                    task_id=remote_task_id,
                )
            logger.info(f"video saved: {saved_video_path}")
            video_paths.append(saved_video_path)
            try:
                material_sources.append(_material_source_record(item, saved_video_path))
            except Exception as source_error:
                logger.warning(
                    "failed to prepare generated material source record: "
                    f"provider=ofox, "
                    f"error={type(source_error).__name__}, detail={source_error}"
                )
            total_duration += min(clip_duration, item.duration)
            if total_duration >= required_duration:
                break
        if total_duration >= required_duration:
            logger.info(
                "generated OFox materials cover the required duration; stop "
                f"submitting paid tasks: generated={total_duration:.1f}s, "
                f"required={required_duration:.1f}s"
            )
            break

    logger.success(f"generated and downloaded {len(video_paths)} OFox videos")
    _persist_material_sources(task_id, material_sources)
    return video_paths


def _download_videos_muapi_on_demand(
    *,
    task_id: str,
    search_terms: List[str],
    video_aspect: VideoAspect,
    audio_duration: float,
    max_clip_duration: int,
    material_directory: str,
) -> List[str]:
    """Generate MuAPI materials until the narration duration is covered."""
    video_paths: List[str] = []
    material_sources: list[dict[str, Any]] = []

    try:
        required_duration = float(audio_duration)
    except (TypeError, ValueError) as exc:
        raise muapi.MuAPIError(
            "MuAPI audio duration must be a finite number"
        ) from exc
    if not math.isfinite(required_duration):
        raise muapi.MuAPIError("MuAPI audio duration must be a finite number")
    if required_duration <= 0:
        logger.warning(
            "skip MuAPI paid generation because required audio duration is "
            f"not positive: duration={required_duration}"
        )
        _persist_material_sources(task_id, material_sources)
        return video_paths

    try:
        clip_duration = int(max_clip_duration)
    except (TypeError, ValueError, OverflowError) as exc:
        raise muapi.MuAPIError(
            "MuAPI clip duration must be a positive integer"
        ) from exc
    if clip_duration <= 0:
        raise muapi.MuAPIError("MuAPI clip duration must be a positive integer")

    total_duration = 0.0
    for search_term in search_terms:
        try:
            video_items = muapi.generate_videos(
                search_term=search_term,
                minimum_duration=clip_duration,
                video_aspect=video_aspect,
            )
        except muapi.MuAPIUnconfirmedTaskError as exc:
            # An ambiguous paid submission must stop the loop: retrying with the
            # next keyword could create a duplicate charge.  The task ID is kept
            # for task-service recovery when the provider returned one.
            logger.error(
                "stop submitting new MuAPI tasks because the last paid task "
                f"is unconfirmed: task_id={exc.task_id or 'unknown'}, "
                f"detail={exc}"
            )
            _persist_material_sources(task_id, material_sources)
            raise
        except muapi.MuAPIError as exc:
            logger.error(f"MuAPI generation failed before completion: {exc}")
            _persist_material_sources(task_id, material_sources)
            raise

        for item in video_items:
            saved_video_path = _save_generated_video_with_retry(
                item.url, material_directory, "muapi"
            )
            if not saved_video_path:
                # The remote job completed and may already have incurred a
                # charge.  Do not submit a replacement task after download
                # failure; return the remote ID for manual recovery instead.
                source_info = (
                    item.source_info if isinstance(item.source_info, dict) else {}
                )
                remote_task_id = str(source_info.get("asset_id") or "").strip()
                _persist_material_sources(task_id, material_sources)
                raise muapi.MuAPIDownloadError(
                    "MuAPI generated a paid video but the result could not be "
                    f"downloaded: id={remote_task_id or 'unknown'}",
                    task_id=remote_task_id,
                )
            logger.info(f"video saved: {saved_video_path}")
            video_paths.append(saved_video_path)
            try:
                material_sources.append(_material_source_record(item, saved_video_path))
            except Exception as source_error:
                logger.warning(
                    "failed to prepare generated material source record: "
                    f"provider=muapi, error={type(source_error).__name__}, "
                    f"detail={source_error}"
                )
            try:
                downloaded_duration = _get_downloaded_video_duration(saved_video_path)
            except Exception as duration_error:
                source_info = (
                    item.source_info if isinstance(item.source_info, dict) else {}
                )
                remote_task_id = str(source_info.get("asset_id") or "").strip()
                _persist_material_sources(task_id, material_sources)
                raise muapi.MuAPIDownloadError(
                    "MuAPI generated a paid video but its downloaded duration "
                    "could not be measured: "
                    f"id={remote_task_id or 'unknown'}",
                    task_id=remote_task_id,
                ) from duration_error
            total_duration += min(clip_duration, downloaded_duration)
            if total_duration >= required_duration:
                break
        if total_duration >= required_duration:
            logger.info(
                "generated MuAPI materials cover the required duration; stop "
                f"submitting paid tasks: generated={total_duration:.1f}s, "
                f"required={required_duration:.1f}s"
            )
            break

    logger.success(f"generated and downloaded {len(video_paths)} MuAPI videos")
    _persist_material_sources(task_id, material_sources)
    return video_paths


def _download_videos_metaso_minimax_on_demand(
    *,
    task_id: str,
    search_terms: List[str],
    video_aspect: VideoAspect,
    audio_duration: float,
    max_clip_duration: int,
    material_directory: str,
) -> List[str]:
    """顺序生成秘塔 MiniMax 素材，覆盖配音时长后立即停止付费下单。"""
    video_paths: List[str] = []
    material_sources: list[dict[str, Any]] = []

    # 远端最短生成 4 秒，但本地仍按用户片段时长裁剪和累计。提前验证循环
    # 控制参数，避免 NaN、Infinity 或非正数让停止条件永远无法满足，进而把
    # 所有关键词都提交为付费任务。
    try:
        required_duration = float(audio_duration)
    except (TypeError, ValueError) as exc:
        raise metaso_minimax.MetasoMiniMaxError(
            "Metaso MiniMax audio duration must be a finite number"
        ) from exc
    if not math.isfinite(required_duration):
        raise metaso_minimax.MetasoMiniMaxError(
            "Metaso MiniMax audio duration must be a finite number"
        )
    if required_duration <= 0:
        logger.warning(
            "skip Metaso MiniMax paid generation because required audio duration "
            f"is not positive: duration={required_duration}"
        )
        _persist_material_sources(task_id, material_sources)
        return video_paths

    try:
        clip_duration = int(max_clip_duration)
    except (TypeError, ValueError, OverflowError) as exc:
        raise metaso_minimax.MetasoMiniMaxError(
            "Metaso MiniMax clip duration must be a positive integer"
        ) from exc
    if clip_duration <= 0:
        raise metaso_minimax.MetasoMiniMaxError(
            "Metaso MiniMax clip duration must be a positive integer"
        )

    total_duration = 0.0
    for search_term in search_terms:
        try:
            video_items = metaso_minimax.generate_videos(
                search_term=search_term,
                minimum_duration=clip_duration,
                video_aspect=video_aspect,
            )
        except metaso_minimax.MetasoMiniMaxUnconfirmedTaskError as exc:
            # 请求或轮询状态不明时，远端任务仍可能成功并计费。立即停止整个
            # 生成循环，防止后续关键词继续下单，并把任务 ID 交给任务服务保存。
            logger.error(
                "stop submitting new Metaso MiniMax tasks because the last paid "
                f"task is unconfirmed: task_id={exc.task_id or 'unknown'}, "
                f"detail={exc}"
            )
            _persist_material_sources(task_id, material_sources)
            raise
        except metaso_minimax.MetasoMiniMaxError as exc:
            logger.error(f"Metaso MiniMax generation failed before completion: {exc}")
            _persist_material_sources(task_id, material_sources)
            raise

        for item in video_items:
            saved_video_path = _save_generated_video_with_retry(
                item.url, material_directory, "metaso_minimax"
            )
            if not saved_video_path:
                # 生成成功已产生费用，下载失败时不能继续创建新任务来替代。
                # 抛出携带远端 ID 的专用错误，供任务状态和人工恢复使用。
                source_info = (
                    item.source_info if isinstance(item.source_info, dict) else {}
                )
                remote_task_id = str(source_info.get("asset_id") or "").strip()
                _persist_material_sources(task_id, material_sources)
                raise metaso_minimax.MetasoMiniMaxDownloadError(
                    "Metaso MiniMax generated a paid video but the result could "
                    f"not be downloaded: id={remote_task_id or 'unknown'}",
                    task_id=remote_task_id,
                )
            logger.info(f"video saved: {saved_video_path}")
            video_paths.append(saved_video_path)
            try:
                material_sources.append(_material_source_record(item, saved_video_path))
            except Exception as source_error:
                logger.warning(
                    "failed to prepare generated material source record: "
                    f"provider=metaso_minimax, error={type(source_error).__name__}, "
                    f"detail={source_error}"
                )

            # 本地成片只使用用户选择的片段长度；即使 H3 因最短时长约束生成
            # 了更长素材，也不能把未使用部分计入覆盖时长并少生成必要画面。
            total_duration += min(clip_duration, item.duration)
            if total_duration >= required_duration:
                break
        if total_duration >= required_duration:
            logger.info(
                "generated Metaso MiniMax materials cover the required duration; "
                f"stop submitting paid tasks: generated={total_duration:.1f}s, "
                f"required={required_duration:.1f}s"
            )
            break

    logger.success(f"generated and downloaded {len(video_paths)} Metaso MiniMax videos")
    _persist_material_sources(task_id, material_sources)
    return video_paths


def _download_videos_by_script_order(
    task_id: str,
    search_terms: List[str],
    search_videos,
    video_aspect: VideoAspect,
    audio_duration: float,
    max_clip_duration: int,
    material_directory: str,
    progress_callback: Callable[[float], None] | None = None,
) -> List[str]:
    """
    按脚本文案顺序下载素材。

    默认下载逻辑会把所有关键词的候选素材合并成一个大列表；如果第一个
    关键词返回很多结果，最终下载时可能一直消耗这个关键词的素材，后续
    脚本主题就排不上时间线。这里按关键词分组后轮询下载：
    第 1 轮取每个关键词的第 1 个候选，第 2 轮取每个关键词的第 2 个候选。
    这样在不重写视频合成引擎的前提下，尽量保证素材顺序贴近文案顺序。
    """
    logger.info("downloading videos with script-order material matching")
    candidate_groups = []
    valid_video_urls = set()
    found_duration = 0.0

    for search_term, video_items in _search_terms_in_parallel(
        search_terms=search_terms,
        search_videos=search_videos,
        minimum_duration=max_clip_duration,
        video_aspect=video_aspect,
    ):
        term_items = []
        for item in video_items:
            if item.url in valid_video_urls:
                continue
            term_items.append(item)
            valid_video_urls.add(item.url)
            found_duration += item.duration

        if term_items:
            candidate_groups.append((search_term, term_items))

    logger.info(
        f"found total ordered video candidates: {sum(len(items) for _, items in candidate_groups)}, "
        f"required duration: {audio_duration} seconds, found duration: {found_duration} seconds"
    )

    video_paths = []
    material_sources: list[dict[str, Any]] = []
    total_duration = 0.0
    on_downloaded = _covered_duration_reporter(
        progress_callback, audio_duration, max_clip_duration
    )
    # 每个关键词独立推进候选下标：只有本轮真正被选中下载的候选才推进，
    # 未被选中的候选保留到下一轮，避免被整轮统一的下标跳过。
    next_candidate_indices = [0] * len(candidate_groups)
    while candidate_groups and total_duration <= audio_duration:
        round_materials = [
            (
                group_position,
                search_term,
                term_items[next_candidate_indices[group_position]],
            )
            for group_position, (search_term, term_items) in enumerate(
                candidate_groups
            )
            if next_candidate_indices[group_position] < len(term_items)
        ]
        if not round_materials:
            break

        selected_materials = _select_materials_until_duration(
            materials=[
                (search_term, item) for _, search_term, item in round_materials
            ],
            max_clip_duration=max_clip_duration,
            audio_duration=audio_duration,
            current_duration=total_duration,
        )
        # _select_materials_until_duration 返回候选列表的前缀子集，
        # 因此前 len(selected_materials) 个即本轮实际尝试下载的候选，
        # 只推进这些候选所在分组的下标。
        for group_position, _, _ in round_materials[: len(selected_materials)]:
            next_candidate_indices[group_position] += 1

        downloaded_materials = _download_materials_in_parallel(
            materials=selected_materials,
            material_directory=material_directory,
            on_downloaded=on_downloaded,
        )
        for search_term, item, saved_video_path in downloaded_materials:
            try:
                source_info = (
                    item.source_info if isinstance(item.source_info, dict) else {}
                )
                logger.info(
                    f"downloading ordered {item.provider} video for {search_term!r}: "
                    f"asset_id={source_info.get('asset_id') or 'unknown'}"
                )
                if saved_video_path:
                    logger.info(f"video saved: {saved_video_path}")
                    video_paths.append(saved_video_path)
                    try:
                        material_sources.append(
                            _material_source_record(item, saved_video_path)
                        )
                    except Exception as source_error:
                        logger.warning(
                            "failed to prepare ordered material source record: "
                            f"provider={item.provider}, "
                            f"error={type(source_error).__name__}, "
                            f"detail={source_error}"
                        )
                    total_duration += min(max_clip_duration, item.duration)
                    if total_duration > audio_duration:
                        logger.info(
                            f"total duration of downloaded videos: {total_duration} seconds, skip downloading more"
                        )
                        break
            except Exception as e:
                logger.error(
                    "failed to download ordered material video: "
                    f"provider={item.provider}, error={type(e).__name__}, "
                    f"detail={_redact_request_error(e, item.url)}"
                )

    logger.success(f"downloaded {len(video_paths)} ordered videos")
    _persist_material_sources(task_id, material_sources)
    return video_paths


if __name__ == "__main__":
    download_videos(
        "test123", ["Money Exchange Medium"], audio_duration=100, source="pixabay"
    )


def _download_videos_infistar_on_demand(
    *, task_id, search_terms, video_aspect, audio_duration, max_clip_duration,
):
    """逐段下单；素材够用即停止，未知状态或下载失败不继续购买下一段。"""
    try:
        required = float(audio_duration)
        clip_duration = int(max_clip_duration)
    except (ValueError, TypeError, OverflowError) as exc:
        raise infistar_video.InfistarVideoError("Infistar duration must be finite and positive") from exc
    if not math.isfinite(required) or clip_duration <= 0:
        raise infistar_video.InfistarVideoError("Infistar duration must be finite and positive")
    paths = []
    sources = []
    covered = 0.0
    try:
        for term in search_terms:
            if covered >= required:
                break
            item = infistar_video.generate_video(
                search_term=term, video_aspect=video_aspect,
                output_dir=utils.task_dir(task_id),
            )
            paths.append(item.url)
            sources.append(_material_source_record(item, item.url))
            covered += min(clip_duration, item.duration)
    finally:
        _persist_material_sources(task_id, sources)
    return paths
