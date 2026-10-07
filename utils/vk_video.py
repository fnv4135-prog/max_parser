# utils/vk_video.py
"""
Видео из постов VK через yt-dlp (#24).

Почему так: с 7.09.2026 VK не отдаёт прямые ссылки на видео ни сервисному
ключу, ни обычному пользовательскому (поле files в video.get было только у
клиентов с прямой авторизацией вроде Kate Mobile). Проверено 01.10.2026 с
сервера: yt-dlp открывает видео и клипы из наших источников (9 из 9), 53 с
в 480p скачиваются за 3 с, ~7 МБ.

Как устроено:
  - парсер VK ничего не качает: он только кладёт в пост описание видео из
    вложения (video_ref). Длительность и access_key там уже есть, запросов к
    API для видео больше нет;
  - качается видео только у поста, который прошёл все проверки и которого ещё
    нет в базе (scheduler/jobs.py), поэтому одно видео не качается повторно
    каждый цикл;
  - yt-dlp запускается отдельным процессом с таймаутом: если VK что-то
    поменяет и он зависнет, процесс убивается, а бот работает дальше;
  - правило одно для VK и Telegram (utils/video_rule.py, #96): переключатель
    VIDEO_FOLDERS, видео до 180 с; пост, видео которого не прикрепилось, не
    берётся совсем (решение 03.10.2026) и запоминается в базе (#88): видео
    длинное или большое - навсегда, не скачалось - ещё одна попытка через
    сутки. Каждый такой пост - строка в логе с причиной.

Итог каждого цикла пишется одной строкой [VK_VIDEO] (см. VideoStats).
"""
import asyncio
import glob
import hashlib
import logging
import os
import sys
import time

from utils import video_rule
from utils.video_rule import VideoStats, enabled_for  # noqa: F401  (used by scheduler.jobs)

log = logging.getLogger(__name__)

MAX_MB = video_rule.VK_MAX_MB   # лимит файла (480p)
TIMEOUT_SECONDS = 60      # на одно видео
FORMAT = "url480/url360/best[height<=480]"   # 480p: 53 с ~ 7 МБ, с запасом до 50 МБ
# yt-dlp, встретив файл больше --max-filesize, пишет эту строку в stdout и
# завершается без ошибки и без файла (yt_dlp/downloader/http.py; тест следит,
# что закреплённая версия пишет её так же).
SIZE_SKIPPED = "File is larger than max-filesize"


def video_ref(video: dict) -> dict | None:
    """Описание видео из вложения поста VK (att["video"]), без запросов к API."""
    owner_id, video_id = video.get("owner_id"), video.get("id")
    if owner_id is None or video_id is None:
        return None
    return {
        "owner_id": owner_id,
        "id": video_id,
        "access_key": video.get("access_key") or "",
        "duration": video.get("duration") or 0,
        "clip": video.get("type") == "short_video",
    }


def page_url(ref: dict) -> str:
    """Ссылка для yt-dlp. access_key передаётся через list= - без него видео,
    загруженные пользователями, отвечают "Access restricted" (проверено 01.10)."""
    kind = "clip" if ref["clip"] else "video"
    url = f"https://vk.com/{kind}{ref['owner_id']}_{ref['id']}"
    return f"{url}?list={ref['access_key']}" if ref["access_key"] else url


def _file_stem(post_id: str) -> str:
    return hashlib.md5(f"{post_id}_vkvideo".encode()).hexdigest()[:12]


def _finished_files(dest_dir: str, stem: str) -> list:
    return [p for p in glob.glob(os.path.join(dest_dir, stem + ".*"))
            if not p.endswith((".part", ".ytdl", ".temp"))]


def _remove(dest_dir: str, stem: str) -> None:
    for path in glob.glob(os.path.join(dest_dir, stem + ".*")):
        try:
            os.remove(path)
        except OSError:
            pass


def ytdlp_command(url: str, output: str) -> list:
    # Без --quiet: только так yt-dlp пишет в stdout, что файл больше
    # --max-filesize (иначе пропускает его молча, см. SIZE_SKIPPED).
    return [sys.executable, "-m", "yt_dlp", "--no-warnings", "--no-progress",
            "--no-playlist", "-f", FORMAT, "--max-filesize", f"{MAX_MB}M", "-o", output, url]


async def download(ref: dict, post_id: str, dest_dir: str,
                   command=ytdlp_command, timeout: float = TIMEOUT_SECONDS) -> tuple:
    """Скачивает видео. Возвращает (путь или None, причина).

    Причины: ok, cached, timeout, too_big, no_file, error: <текст yt-dlp>.
    """
    os.makedirs(dest_dir, exist_ok=True)
    stem = _file_stem(post_id)
    existing = _finished_files(dest_dir, stem)
    if existing:
        return os.path.abspath(existing[0]), "cached"

    output = os.path.join(dest_dir, stem + ".%(ext)s")
    proc = await asyncio.create_subprocess_exec(
        *command(page_url(ref), output),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        _remove(dest_dir, stem)
        return None, "timeout"

    if proc.returncode != 0:
        _remove(dest_dir, stem)
        lines = (stderr or b"").decode(errors="replace").strip().splitlines()
        return None, f"error: {lines[-1][:120] if lines else proc.returncode}"

    files = _finished_files(dest_dir, stem)
    if not files:
        # Больше лимита - отказ навсегда; иначе причина неизвестна - одна
        # повторная попытка через сутки (utils/video_rule.py, #88).
        if SIZE_SKIPPED in (stdout or b"").decode(errors="replace"):
            return None, "too_big"
        return None, "no_file"
    path = files[0]
    if os.path.getsize(path) > MAX_MB * 1024 * 1024:
        _remove(dest_dir, stem)
        return None, "too_big"
    return os.path.abspath(path), "ok"


def _drop(post, folder_id, ref, reason: str, stats: VideoStats, level=logging.WARNING) -> bool:
    video_rule.remember_failed(post.post_id, folder_id, reason)
    stats.dropped += 1
    log.log(level, f"[VK_VIDEO] {post.post_id} {page_url(ref).split('?')[0]}: {reason}, post dropped")
    return False


async def attach(post, folder_id: int, dest_dir: str, stats: VideoStats, downloader=None) -> bool:
    """Прикрепляет видео к посту VK, если оно есть и включено для папки.

    False - пост не брать: видео в нём было, а прикрепить его не вышло.
    downloader=None - берётся download на момент вызова (так его можно подменить в тестах)."""
    ref = getattr(post, "video", None)
    if not ref:
        return True
    if not enabled_for(folder_id):
        stats.add("disabled")
        return True
    if ref["duration"] > video_rule.MAX_SECONDS:
        stats.add("long")
        return _drop(post, folder_id, ref, f"long {ref['duration']}s", stats, logging.INFO)
    started = time.monotonic()
    path, reason = await (downloader or download)(ref, post.post_id, dest_dir)
    stats.add(reason, time.monotonic() - started if reason == "ok" else None)
    if not path:
        return _drop(post, folder_id, ref, reason, stats)
    post.media_urls.append({"type": "video", "path": path})
    if not post.image_url:
        post.image_url = path
    return True
