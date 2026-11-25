from __future__ import annotations

import argparse
import html
import json
import logging
import os
import re
import struct
import subprocess
import sys
import time
import zlib
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from http.cookiejar import Cookie, CookieJar
from pathlib import Path
from typing import Any, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlparse
from urllib.request import HTTPCookieProcessor, Request, build_opener, urlopen


SITE_URL = "https://pixai.art/ja/generator/image"
TASKS_URL = "https://api.pixai.art/v2/user/me/tasks"
MEDIA_URL_TEMPLATE = "https://api.pixai.art/v1/media/{media_id}/image"
TASK_DETAIL_QUERY = (
    "query getTaskById($id: ID!) "
    "{ task(id: $id) { id parameters status createdAt } }"
)
DEFAULT_PROFILE_DIR = ".pixai-chrome-profile"
DEFAULT_STATE_FILE = ".pixai-state.json"
DEFAULT_OUTPUT_DIR = r"E:\chromedownload\pixai"
DEFAULT_CDP_PORT = 9222

LOGGER = logging.getLogger("pixai-downloader")
JST = timezone(timedelta(hours=9))


class PixAIError(RuntimeError):
    """Base error for the downloader."""


class AuthenticationRequired(PixAIError):
    """Raised when the dedicated PixAI browser profile is not authenticated."""


@dataclass(frozen=True)
class ImageToDownload:
    task_id: str
    media_id: str
    index: int
    created_at: str | None
    batch_size: int | None
    original_prompt: str | None = None


def _find_chrome_executable() -> Path:
    """Find the installed Google Chrome executable on Windows."""

    candidates = [
        Path(os.environ.get("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("PROGRAMFILES(X86)", "")) / "Google/Chrome/Application/chrome.exe",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Google/Chrome/Application/chrome.exe",
    ]
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    raise PixAIError(
        "通常版Google Chromeが見つかりません。Chromeをインストールしてから再実行してください。"
    )


def _cdp_version(port: int) -> dict[str, Any] | None:
    """Return the local Chrome DevTools endpoint information when available."""

    try:
        request = Request(
            f"http://127.0.0.1:{port}/json/version",
            headers={"Accept": "application/json"},
            method="GET",
        )
        with urlopen(request, timeout=1.5) as response:
            body = json.loads(response.read().decode("utf-8"))
        return body if isinstance(body, dict) and body.get("webSocketDebuggerUrl") else None
    except (OSError, HTTPError, json.JSONDecodeError, UnicodeDecodeError):
        return None


def _task_request_uses_cursor(url: str) -> bool:
    """Return whether a task-list request asks for an older/newer page."""
    try:
        raw_variables = parse_qs(urlparse(url).query).get("variables", [None])[0]
        variables = json.loads(raw_variables) if raw_variables else {}
    except (TypeError, ValueError, json.JSONDecodeError):
        return False
    return bool(variables.get("before") or variables.get("after"))


def _task_list_operation_name(url: str) -> str | None:
    """Return the supported task-list operation name from a GraphQL URL."""
    try:
        query = parse_qs(urlparse(url).query)
    except ValueError:
        return None
    operation_name = (query.get("operationName") or query.get("operation") or [None])[0]
    if operation_name in {"listMyTasks", "listMyTasksTyped"}:
        return operation_name
    return None


def _wait_for_cdp(port: int, timeout_ms: int) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_ms / 1000
    while time.monotonic() < deadline:
        info = _cdp_version(port)
        if info:
            return info
        time.sleep(0.25)
    raise PixAIError(
        f"通常版Chromeの接続ポート {port} を確認できませんでした。Chromeの起動に失敗した可能性があります。"
    )


def _terminate_process_tree(process: Any, *, reason: str) -> bool:
    """Terminate only the process tree rooted at a process started by us."""

    if process is None:
        return False

    pid = getattr(process, "pid", None)
    if not isinstance(pid, int) or pid <= 0:
        LOGGER.warning("終了対象のChrome PIDを確認できませんでした。理由: %s", reason)
        return False

    # A live Popen handle identifies this run's process. If it has already
    # exited, never send taskkill to a possibly recycled PID.
    try:
        if process.poll() is not None:
            return False
    except BaseException as exc:
        LOGGER.warning("Chromeの終了前確認に失敗したため、終了を見送ります (PID=%s): %s", pid, exc)
        return False

    if os.name == "nt":
        try:
            result = subprocess.run(
                ["taskkill", "/PID", str(pid), "/T", "/F"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            LOGGER.warning("専用Chromeのプロセスツリー終了に失敗しました (PID=%s): %s", pid, exc)
            return False

        # The browser may exit between poll() and taskkill. In that case the
        # Popen handle is already signaled and there is no safe PID to retry.
        if result.returncode != 0 and process.poll() is None:
            LOGGER.warning(
                "専用Chromeのプロセスツリー終了に失敗しました (PID=%s, code=%s)",
                pid,
                result.returncode,
            )
            return False
    else:
        # The project runs on Windows, but keep a safe single-process fallback
        # for tests and non-Windows development environments.
        try:
            process.terminate()
        except (OSError, ProcessLookupError) as exc:
            LOGGER.warning("Chromeの終了に失敗しました (PID=%s): %s", pid, exc)
            return False

    try:
        process.wait(timeout=15)
    except (OSError, subprocess.SubprocessError) as exc:
        LOGGER.warning("専用Chromeの終了待ちに失敗しました (PID=%s): %s", pid, exc)
        return False

    LOGGER.info("今回の実行で起動した専用Chromeをプロセスツリーごと終了しました (PID=%s, 理由=%s)", pid, reason)
    return True


def _listening_pid(port: int) -> int | None:
    """Return the PID of the process listening on a local TCP port, or None.

    Windows only; uses netstat so no extra dependency is required.
    """

    if os.name != "nt":
        return None
    try:
        result = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    for line in result.stdout.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0] != "TCP" or parts[3] != "LISTENING":
            continue
        local_address = parts[1]
        if local_address.rsplit(":", 1)[-1] != str(port):
            continue
        if not local_address.startswith(("127.0.0.1:", "0.0.0.0:", "[::1]:")):
            continue
        try:
            return int(parts[4])
        except ValueError:
            return None
    return None


def _process_command_line(pid: int) -> str | None:
    """Return the command line of a Windows process, or None when unknown."""

    if os.name != "nt":
        return None
    try:
        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    command_line = (result.stdout or "").strip()
    return command_line or None


def _command_line_uses_profile(command_line: str | None, profile_dir: Path) -> bool:
    """Return whether a command line launches Chrome with our profile.

    This is the identity check that keeps the leftover cleanup from ever
    touching a browser that is not the dedicated downloader Chrome.
    """

    if not command_line:
        return False
    normalized = command_line.replace('"', "").replace("/", "\\").lower()
    needle = "--user-data-dir=" + str(profile_dir.resolve()).replace("/", "\\").lower()
    return needle in normalized


def _terminate_leftover_chrome(port: int, profile_dir: Path, *, reason: str) -> bool:
    """Terminate a leftover dedicated Chrome that still holds the CDP port.

    A process is terminated only when its command line proves it uses the
    dedicated profile. Anything else is left untouched so an unrelated
    browser is never closed.
    """

    pid = _listening_pid(port)
    if pid is None:
        LOGGER.warning(
            "CDPポート %s の待受プロセスを特定できなかったため、残存Chromeの終了を見送ります",
            port,
        )
        return False

    if not _command_line_uses_profile(_process_command_line(pid), profile_dir):
        LOGGER.warning(
            "CDPポート %s のプロセス (PID=%s) が専用プロファイルのChromeと確認できないため、終了を見送ります",
            port,
            pid,
        )
        return False

    try:
        result = subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        LOGGER.warning("残存Chromeのプロセスツリー終了に失敗しました (PID=%s): %s", pid, exc)
        return False
    if result.returncode != 0:
        LOGGER.warning(
            "残存Chromeのプロセスツリー終了に失敗しました (PID=%s, code=%s)",
            pid,
            result.returncode,
        )
        return False

    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        if _cdp_version(port) is None:
            LOGGER.info(
                "残存していた専用Chromeをプロセスツリーごと終了しました (PID=%s, 理由=%s)",
                pid,
                reason,
            )
            return True
        time.sleep(0.25)

    LOGGER.warning(
        "残存Chromeの終了後にCDPポート %s の解放を確認できませんでした (PID=%s)",
        port,
        pid,
    )
    return False


def compact_timestamp(value: str | None) -> str:
    """Return a filename-safe timestamp, or ``unknown`` for missing values."""

    if not value:
        return "unknown"
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})", value)
    if match:
        return "".join(match.groups())
    return re.sub(r"[^0-9A-Za-z_-]+", "", value)[:24] or "unknown"


def created_date_in_jst(value: str | None) -> str | None:
    """Convert a PixAI ISO timestamp to a YYYY-MM-DD date in Japan time."""

    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(JST).date().isoformat()
    except (TypeError, ValueError):
        return None


def extension_from_content_type(content_type: str | None) -> str:
    content_type = (content_type or "").split(";", 1)[0].strip().lower()
    return {
        "image/webp": ".webp",
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/jpg": ".jpg",
        "image/gif": ".gif",
        "image/avif": ".avif",
    }.get(content_type, ".bin")


def _task_edges(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Accept the REST task array and legacy GraphQL responses."""

    data = payload.get("data") or {}
    if isinstance(data, list):
        return [{"node": node} for node in data if isinstance(node, dict)]
    me = data.get("me") or {}
    tasks = me.get("tasks") or data.get("listMyTasksTyped") or {}
    edges = tasks.get("edges") if isinstance(tasks, dict) else None
    return [edge for edge in (edges or []) if isinstance(edge, dict)]


def _original_prompt_from_parameters(parameters: Any) -> str | None:
    """Prefer PixAI's user-entered prompt over the prompt-helper result."""

    if not isinstance(parameters, dict):
        return None

    extra = parameters.get("extra")
    natural_prompts = extra.get("naturalPrompts") if isinstance(extra, dict) else None
    if isinstance(natural_prompts, str) and natural_prompts.strip():
        return natural_prompts

    prompts = parameters.get("prompts")
    if isinstance(prompts, str) and prompts.strip():
        return prompts
    return None


def completed_task_ids(payload: dict[str, Any]) -> list[str]:
    """Return completed task IDs from a task-list response."""

    task_ids: list[str] = []
    for edge in _task_edges(payload):
        node = edge.get("node") or {}
        if isinstance(node, dict) and str(node.get("status", "")).lower() == "completed":
            if node.get("id") is not None:
                task_ids.append(str(node["id"]))
    return task_ids


def completed_task_ids_for_date(payload: dict[str, Any], target_date: str) -> list[str]:
    """Return completed task IDs created on a JST calendar date."""

    task_ids: list[str] = []
    for edge in _task_edges(payload):
        node = edge.get("node") or {}
        if (
            isinstance(node, dict)
            and str(node.get("status", "")).lower() == "completed"
            and created_date_in_jst(node.get("createdAt")) == target_date
            and node.get("id") is not None
        ):
            task_ids.append(str(node["id"]))
    return task_ids


def completed_task_ids_after_date(payload: dict[str, Any], cutoff_date: str) -> list[str]:
    """Return completed task IDs created strictly after a JST calendar date."""

    task_ids: list[str] = []
    for edge in _task_edges(payload):
        node = edge.get("node") or {}
        if (
            isinstance(node, dict)
            and str(node.get("status", "")).lower() == "completed"
            and (created_date := created_date_in_jst(node.get("createdAt"))) is not None
            and created_date > cutoff_date
            and node.get("id") is not None
        ):
            task_ids.append(str(node["id"]))
    return task_ids


def extract_images(
    payload: dict[str, Any], prompts_by_task_id: dict[str, str | None] | None = None
) -> list[ImageToDownload]:
    """Extract completed batch image IDs from a PixAI task-list response."""

    images: list[ImageToDownload] = []
    seen: set[str] = set()

    for edge in _task_edges(payload):
        node = edge.get("node") or {}
        if not isinstance(node, dict) or str(node.get("status", "")).lower() != "completed":
            continue

        task_id = str(node.get("id") or "unknown-task")
        outputs = node.get("outputs") or {}
        batch = outputs.get("batch") if isinstance(outputs, dict) else None
        media_ids: list[tuple[int, str]] = []

        if isinstance(outputs, dict) and isinstance(outputs.get("mediaIds"), list):
            media_ids = [
                (index, str(media_id))
                for index, media_id in enumerate(outputs["mediaIds"], start=1)
                if media_id is not None and str(media_id)
            ]
        elif isinstance(batch, list):
            for index, item in enumerate(batch, start=1):
                if (
                    isinstance(item, dict)
                    and item.get("mediaId") is not None
                    and not item.get("deletedAt")
                ):
                    media_ids.append((index, str(item["mediaId"])))

        # Some task types do not expose outputs.batch. The task-level mediaId
        # is the safe fallback for those tasks.
        if not media_ids and node.get("mediaId") is not None:
            media_ids.append((1, str(node["mediaId"])))

        batch_size = (node.get("typedParameters") or {}).get("batchSize", node.get("batchSize"))
        try:
            batch_size = int(batch_size) if batch_size is not None else None
        except (TypeError, ValueError):
            batch_size = None

        inline_prompt = _original_prompt_from_parameters(node.get("parameters"))
        if not inline_prompt and isinstance(node.get("prompts"), str):
            inline_prompt = node["prompts"] or None
        for index, media_id in media_ids:
            if media_id in seen:
                continue
            seen.add(media_id)
            images.append(
                ImageToDownload(
                    task_id=task_id,
                    media_id=media_id,
                    index=index,
                    created_at=node.get("createdAt"),
                    batch_size=batch_size,
                    original_prompt=inline_prompt or (prompts_by_task_id or {}).get(task_id),
                )
            )

    return images


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _history_scan_plan(
    state: dict[str, Any], after_date: str | None, now: datetime
) -> tuple[str | None, bool]:
    """Catch up fully first, then scan overlapping recent days and reconcile daily."""
    minimum = (
        (datetime.fromisoformat(after_date) + timedelta(days=1)).date().isoformat()
        if after_date else None
    )
    sync = state.get("rest_history_sync") or {}
    if not isinstance(sync, dict) or sync.get("after_date") != after_date:
        return minimum, True
    try:
        checked = datetime.fromisoformat(sync["checked_at"])
        full = datetime.fromisoformat(sync["full_scan_at"])
        if not (timedelta(0) <= now - full < timedelta(hours=24)) or checked > now:
            return minimum, True
    except (KeyError, TypeError, ValueError):
        return minimum, True
    recent = (checked.astimezone(JST) - timedelta(days=1)).date().isoformat()
    return max(minimum, recent) if minimum else recent, False


def _normalize_task_masks(value: Any) -> dict[str, int]:
    """Normalize compact handled-image masks keyed by task ID."""
    if not isinstance(value, dict):
        return {}

    masks: dict[str, int] = {}
    for task_id, raw_mask in value.items():
        try:
            mask = int(raw_mask)
        except (TypeError, ValueError):
            continue
        if mask > 0:
            masks[str(task_id)] = mask
    return masks


def _mark_task_index_handled(state: dict[str, Any], task_id: str, index: int) -> bool:
    """Remember one task/index pair and return whether it was newly added."""
    if index < 0:
        return False

    masks = state.get("handled_task_masks")
    if not isinstance(masks, dict):
        masks = {}
        state["handled_task_masks"] = masks
    task_key = str(task_id)
    bit = 1 << index
    try:
        previous = max(0, int(masks.get(task_key, 0)))
    except (TypeError, ValueError):
        previous = 0
    if previous & bit:
        state["handled_task_masks"] = masks
        return False

    masks[task_key] = previous | bit
    state["handled_task_masks"] = masks
    return True


def _is_task_index_handled(state: dict[str, Any], task_id: str, index: int) -> bool:
    if index < 0:
        return False
    masks = state.get("handled_task_masks")
    if not isinstance(masks, dict):
        return False
    try:
        mask = int(masks.get(str(task_id), 0))
    except (TypeError, ValueError):
        return False
    return mask > 0 and bool(mask & (1 << index))


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {
            "downloaded_media_ids": [],
            "handled_task_masks": {},
            "prompt_by_task_id": {},
            "initialized": False,
        }

    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        LOGGER.warning("状態ファイルを読み込めないため空の状態で開始します: %s", exc)
        return {
            "downloaded_media_ids": [],
            "handled_task_masks": {},
            "prompt_by_task_id": {},
            "initialized": False,
        }

    if not isinstance(raw, dict):
        return {
            "downloaded_media_ids": [],
            "handled_task_masks": {},
            "prompt_by_task_id": {},
            "initialized": False,
        }

    ids = raw.get("downloaded_media_ids", [])
    raw["downloaded_media_ids"] = [str(media_id) for media_id in ids if media_id is not None]
    raw["handled_task_masks"] = _normalize_task_masks(raw.get("handled_task_masks"))
    prompt_cache = raw.get("prompt_by_task_id", {})
    raw["prompt_by_task_id"] = (
        {str(task_id): value for task_id, value in prompt_cache.items() if isinstance(value, str)}
        if isinstance(prompt_cache, dict)
        else {}
    )
    raw["initialized"] = bool(raw.get("initialized", False))
    return raw


def save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    state = dict(state)
    state["downloaded_media_ids"] = sorted({str(x) for x in state.get("downloaded_media_ids", [])})
    state["handled_task_masks"] = _normalize_task_masks(state.get("handled_task_masks"))
    state["updated_at"] = _now_iso()
    temp_path = path.with_name(f".{path.name}.tmp")
    temp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp_path, path)


def _existing_media_file(output_dir: Path, media_id: str) -> Path | None:
    for candidate in output_dir.glob(f"*media-{media_id}.*"):
        if candidate.is_file() and candidate.suffix != ".part" and candidate.stat().st_size > 0:
            return candidate
    return None


def _filename_base(image: ImageToDownload) -> str:
    """Return the compact filename used by the existing PixAI collection."""

    return f"from-PixAI-{image.task_id}-{image.index - 1}"


def _existing_image_file(
    output_dir: Path, image: ImageToDownload,
    file_index: tuple[dict[str, Path], dict[str, Path]] | None = None,
) -> Path | None:
    """Find an existing image by media ID or by the legacy task/index name."""

    if file_index is not None:
        by_stem, by_media = file_index
        return by_media.get(image.media_id) or by_stem.get(_filename_base(image))
    existing = _existing_media_file(output_dir, image.media_id)
    if existing:
        return existing

    for candidate in output_dir.glob(f"{_filename_base(image)}.*"):
        if candidate.is_file() and candidate.suffix != ".part" and candidate.stat().st_size > 0:
            return candidate
    return None


_LOCAL_IMAGE_NAME_RE = re.compile(
    r"^from-PixAI-(?P<task_id>.+)-(?P<index>\d+)\.[^.]+$",
    re.IGNORECASE,
)


def register_local_image_names(output_dir: Path, state: dict[str, Any]) -> int:
    """Register canonical local filenames without removing prior records.

    The persistent task/index mask is intentionally append-only: deleting a
    local image is treated as an intentional discard, not as a download
    failure that should be repaired on the next poll.
    """
    if not output_dir.is_dir():
        return 0

    registered = 0
    try:
        for candidate in output_dir.iterdir():
            if not candidate.is_file() or candidate.suffix == ".part":
                continue
            try:
                if candidate.stat().st_size <= 0:
                    continue
            except OSError:
                continue

            match = _LOCAL_IMAGE_NAME_RE.match(candidate.name)
            if not match:
                continue
            registered += _mark_task_index_handled(
                state,
                match.group("task_id"),
                int(match.group("index")),
            )
    except OSError:
        return registered
    return registered


def _xml_safe(value: str) -> str:
    """Remove XML 1.0 control characters without changing normal prompt text."""

    return "".join(
        char
        for char in value
        if char in "\t\n\r" or ord(char) >= 0x20
    )


def build_xmp_metadata(image: ImageToDownload) -> bytes | None:
    """Build an XMP packet containing the original prompt and task IDs."""

    if not image.original_prompt:
        return None

    prompt = _xml_safe(image.original_prompt)
    prompt_attr = html.escape(prompt, quote=True)
    task_id_attr = html.escape(image.task_id, quote=True)
    media_id_attr = html.escape(image.media_id, quote=True)
    xmp = f'''<?xpacket begin="\ufeff" id="W5M0MpCehiHzreSzNTczkc9d"?>
<x:xmpmeta xmlns:x="adobe:ns:meta/">
  <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#">
    <rdf:Description rdf:about=""
      xmlns:dc="http://purl.org/dc/elements/1.1/"
      xmlns:pixai="https://pixai.art/ns/pixai-downloader/1.0/"
      pixai:taskId="{task_id_attr}"
      pixai:mediaId="{media_id_attr}"
      pixai:originalPrompt="{prompt_attr}">
      <dc:description>
        <rdf:Alt><rdf:li xml:lang="x-default">{prompt_attr}</rdf:li></rdf:Alt>
      </dc:description>
      <pixai:originalPromptText>{prompt_attr}</pixai:originalPromptText>
    </rdf:Description>
  </rdf:RDF>
</x:xmpmeta>
<?xpacket end="w"?>'''
    return xmp.encode("utf-8")


def _riff_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    chunk = chunk_type + struct.pack("<I", len(payload)) + payload
    return chunk + (b"\x00" if len(payload) % 2 else b"")


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    body = chunk_type + payload
    return struct.pack(">I", len(payload)) + body + struct.pack(">I", zlib.crc32(body) & 0xFFFFFFFF)


def embed_xmp_bytes(data: bytes, xmp: bytes) -> bytes | None:
    """Add XMP without decoding or re-encoding the image.

    Returns ``None`` for an unsupported image container so the caller can use
    a sidecar fallback.
    """

    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        xmp_chunk = _riff_chunk(b"XMP ", xmp)
        new_riff_size = len(data) - 8 + len(xmp_chunk)
        return data[:4] + struct.pack("<I", new_riff_size) + data[8:] + xmp_chunk

    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        keyword = b"XML:com.adobe.xmp\x00"
        itxt_payload = keyword + b"\x00\x00\x00\x00" + xmp
        xmp_chunk = _png_chunk(b"iTXt", itxt_payload)
        offset = 8
        while offset + 12 <= len(data):
            length = struct.unpack(">I", data[offset : offset + 4])[0]
            chunk_end = offset + 12 + length
            if chunk_end > len(data):
                raise PixAIError("PNGチャンクが壊れています")
            if data[offset + 4 : offset + 8] == b"IEND":
                return data[:offset] + xmp_chunk + data[offset:]
            offset = chunk_end
        raise PixAIError("PNGのIENDチャンクが見つかりません")

    if data.startswith(b"\xff\xd8"):
        xmp_payload = b"http://ns.adobe.com/xap/1.0/\x00" + xmp
        if len(xmp_payload) + 2 > 0xFFFF:
            raise PixAIError("プロンプトが長すぎてJPEGのXMP領域に入りません")
        app1 = b"\xff\xe1" + struct.pack(">H", len(xmp_payload) + 2) + xmp_payload
        return data[:2] + app1 + data[2:]

    return None


def embed_xmp_file(path: Path, xmp: bytes) -> bool:
    data = path.read_bytes()
    updated = embed_xmp_bytes(data, xmp)
    if updated is None:
        return False
    temp_path = path.with_name(f".{path.name}.metadata.part")
    temp_path.write_bytes(updated)
    os.replace(temp_path, path)
    return True


def write_prompt_sidecar(path: Path, prompt: str) -> Path:
    sidecar = path.with_name(f"{path.name}.prompt.txt")
    sidecar.write_text(prompt, encoding="utf-8")
    return sidecar


def _download_cookie_jar(cookies: Iterable[dict[str, Any]]) -> CookieJar:
    """Keep browser cookie domain/path/HTTPS rules for media requests and redirects."""
    jar = CookieJar()
    for cookie in cookies:
        domain = cookie.get("domain", "")
        if domain not in {"api.pixai.art", ".api.pixai.art", ".pixai.art"}:
            continue
        expires = cookie.get("expires", -1)
        expires = int(expires) if isinstance(expires, (int, float)) and expires > 0 else None
        jar.set_cookie(Cookie(
            version=0, name=cookie["name"], value=cookie["value"],
            port=None, port_specified=False, domain=domain,
            domain_specified=domain.startswith("."), domain_initial_dot=domain.startswith("."),
            path=cookie.get("path", "/"), path_specified=True,
            secure=bool(cookie.get("secure", False)), expires=expires,
            discard=expires is None, comment=None, comment_url=None,
            rest={"HttpOnly": None} if cookie.get("httpOnly") else {},
        ))
    return jar


def download_image(
    image: ImageToDownload,
    output_dir: Path,
    authorization: str | None,
    retries: int = 3,
    *,
    cookies: Iterable[dict[str, Any]] | None = None,
) -> Path:
    """Download one original media file and atomically move it into place."""

    output_dir.mkdir(parents=True, exist_ok=True)
    base = _filename_base(image)
    headers = {"User-Agent": "pixai-downloader/0.1"}
    if authorization:
        headers["Authorization"] = authorization

    url = MEDIA_URL_TEMPLATE.format(media_id=image.media_id)
    # A separate jar/opener per worker avoids shared mutable cookie state.
    open_request = (
        build_opener(HTTPCookieProcessor(_download_cookie_jar(cookies))).open
        if cookies else urlopen
    )
    last_error: Exception | None = None

    for attempt in range(1, retries + 1):
        temp_path: Path | None = None
        try:
            request = Request(url, headers=headers, method="GET")
            with open_request(request, timeout=120) as response:
                extension = extension_from_content_type(response.headers.get("Content-Type"))
                final_path = output_dir / f"{base}{extension}"
                temp_path = output_dir / f".{base}.part"
                with temp_path.open("wb") as destination:
                    while True:
                        chunk = response.read(1024 * 1024)
                        if not chunk:
                            break
                        destination.write(chunk)
                if temp_path.stat().st_size == 0:
                    raise PixAIError("空のレスポンスです")
                metadata_embedded = False
                if image.original_prompt:
                    xmp = build_xmp_metadata(image)
                    if xmp:
                        try:
                            metadata_embedded = embed_xmp_file(temp_path, xmp)
                        except (OSError, PixAIError) as metadata_error:
                            LOGGER.warning(
                                "メタデータ埋め込みに失敗 media_id=%s: %s",
                                image.media_id,
                                metadata_error,
                            )
                os.replace(temp_path, final_path)
                if image.original_prompt and not metadata_embedded:
                    sidecar = write_prompt_sidecar(final_path, image.original_prompt)
                    LOGGER.warning("XMP非対応のためプロンプトを別ファイルに保存: %s", sidecar.name)
                return final_path
        except (HTTPError, URLError, OSError, PixAIError) as exc:
            last_error = exc
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
            if attempt < retries:
                time.sleep(min(2**attempt, 8))

    raise PixAIError(f"media_id={image.media_id} の取得に失敗しました: {last_error}")


class PixAIWebSession:
    """Use a normal Chrome session and reuse its authenticated network session."""

    def __init__(
        self,
        profile_dir: Path,
        *,
        headless: bool,
        cdp_port: int = DEFAULT_CDP_PORT,
        timeout_ms: int = 30_000,
    ) -> None:
        self.profile_dir = profile_dir
        self.headless = headless
        self.cdp_port = cdp_port
        self.timeout_ms = timeout_ms
        self._playwright: Any = None
        self._browser: Any = None
        self._context: Any = None
        self.page: Any = None
        self._task_query_url: str | None = None
        self._task_operation_name: str | None = None
        self._authorization: str | None = None
        self._cookie_authenticated = False
        self._browser_id: str | None = None
        self._owned_chrome_process: Any = None
        self._closing = False

    @property
    def authorization(self) -> str | None:
        return None if self._cookie_authenticated else self._authorization

    @property
    def download_cookies(self) -> list[dict[str, Any]]:
        if self._context is None:
            return []
        return self._context.cookies("https://api.pixai.art/v1/media/")

    def _capture_session_response(self, response: Any) -> None:
        """Recognize cookie authentication without requiring an Authorization header."""
        try:
            parsed = urlparse(response.url)
            if (self._closing or parsed.scheme != "https" or parsed.netloc != "api.pixai.art"
                    or parsed.path != "/v2/user/me"):
                return
            if (response.status == 200
                    and "application/json" in response.headers.get("content-type", "")
                    and not response.request.headers.get("authorization")):
                self._cookie_authenticated = True
        except Exception:
            return

    def _capture_task_request(self, request: Any) -> None:
        try:
            parsed = urlparse(request.url)
            if self._closing or parsed.scheme != "https" or parsed.netloc != "api.pixai.art":
                return
            # Authentication is independent of the history UI/API. The new
            # generator only loads REST history after its drawer is opened.
            headers = request.headers
            authorization = headers.get("authorization")
            if authorization:
                self._authorization = authorization
                self._browser_id = headers.get("x-browser-id") or self._browser_id
            operation_name = _task_list_operation_name(request.url)
            if operation_name is None:
                return

            candidate_uses_cursor = _task_request_uses_cursor(request.url)
            if self._task_query_url is not None:
                current_uses_cursor = _task_request_uses_cursor(self._task_query_url)
                current_operation_name = _task_list_operation_name(self._task_query_url)
                current_score = (
                    not current_uses_cursor,
                    current_operation_name == "listMyTasks",
                )
                candidate_score = (
                    not candidate_uses_cursor,
                    operation_name == "listMyTasks",
                )
                # Prefer the latest page and the current operation. PixAI
                # can issue both operations and can follow them with an older
                # cursor page while the history view is loading.
                if candidate_score <= current_score:
                    return

            self._task_query_url = request.url
            self._task_operation_name = operation_name
        except BaseException:
            # CDP can still deliver a request event while the connection is
            # being stopped. Do not let a cancelled Playwright callback leak
            # an exception to the console during normal shutdown.
            return

    def _cleanup(self, *, reason: str) -> None:
        """Disconnect Playwright and clean up only a headless Chrome we started."""

        self._closing = True
        if self.page is not None:
            try:
                self.page.remove_listener("request", self._capture_task_request)
                self.page.remove_listener("response", self._capture_session_response)
            except BaseException:
                pass

        if self._playwright is not None:
            try:
                # Disconnect only. Existing user Chrome must never be closed
                # through the Playwright connection.
                self._playwright.stop()
            except BaseException as exc:
                LOGGER.debug("Playwright接続の終了中に例外を無視しました: %s", exc)
            finally:
                self._playwright = None

        owned_process = self._owned_chrome_process
        self._owned_chrome_process = None
        if self.headless and owned_process is not None:
            _terminate_process_tree(owned_process, reason=reason)

    def __enter__(self) -> "PixAIWebSession":
        try:
            try:
                from playwright.sync_api import sync_playwright
            except ImportError as exc:
                raise PixAIError(
                    "Playwrightが見つかりません。`python -m pip install -r requirements.txt` を実行してください。"
                ) from exc

            self._playwright = sync_playwright().start()
            self.profile_dir.mkdir(parents=True, exist_ok=True)
            if _cdp_version(self.cdp_port) is not None:
                # A previous run may have left its dedicated Chrome behind.
                # Terminate it when it is verifiably ours so this run starts
                # from a fresh browser instead of inheriting the leftover.
                _terminate_leftover_chrome(
                    self.cdp_port,
                    self.profile_dir,
                    reason="起動時の残存整理",
                )
            if _cdp_version(self.cdp_port) is None:
                chrome_path = _find_chrome_executable()
                chrome_args = [
                    str(chrome_path),
                    f"--remote-debugging-port={self.cdp_port}",
                    f"--remote-allow-origins=http://localhost:{self.cdp_port}",
                    f"--user-data-dir={self.profile_dir.resolve()}",
                    "--no-first-run",
                    "--no-default-browser-check",
                    "--headless=new" if self.headless else "--start-maximized",
                    SITE_URL,
                ]
                creation_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                try:
                    self._owned_chrome_process = subprocess.Popen(
                        chrome_args,
                        cwd=str(self.profile_dir.resolve()),
                        creationflags=creation_flags,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )
                except OSError as exc:
                    raise PixAIError(f"通常版Chromeを起動できませんでした: {exc}") from exc
                _wait_for_cdp(self.cdp_port, self.timeout_ms)

            try:
                self._browser = self._playwright.chromium.connect_over_cdp(
                    f"http://127.0.0.1:{self.cdp_port}",
                    timeout=self.timeout_ms,
                )
            except Exception as exc:
                raise PixAIError(f"通常版Chromeへ接続できませんでした: {exc}") from exc

            self._context = self._browser.contexts[0] if self._browser.contexts else None
            if self._context is None:
                raise PixAIError("通常版Chromeにブラウザコンテキストがありません。")
            pixai_pages = [page for page in self._context.pages if "pixai.art" in (page.url or "")]
            self.page = pixai_pages[0] if pixai_pages else self._context.new_page()
            self.page.set_default_timeout(self.timeout_ms)
            self.page.on("request", self._capture_task_request)
            self.page.on("response", self._capture_session_response)
            return self
        except BaseException:
            # __exit__ is not called when __enter__ itself fails.
            self._cleanup(reason="起動または接続中の例外")
            raise

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        self._cleanup(reason="処理完了")

    def _navigate_and_capture(self) -> None:
        self._task_query_url = None
        self._task_operation_name = None
        self._authorization = None
        self._cookie_authenticated = False
        self._browser_id = None
        for attempt in range(2):
            try:
                if attempt == 0:
                    self.page.goto(SITE_URL, wait_until="domcontentloaded", timeout=self.timeout_ms)
                else:
                    self.page.reload(wait_until="domcontentloaded", timeout=self.timeout_ms)
            except Exception as exc:
                raise PixAIError("PixAI画面の読み込みに失敗しました。") from exc
            deadline = time.monotonic() + self.timeout_ms / 1000
            while time.monotonic() < deadline:
                if self._authorization or self._cookie_authenticated:
                    return
                self.page.wait_for_timeout(200)
        # Missing requests do not establish an expired login. Only an actual
        # unauthorized response below can make that determination.
        raise PixAIError(
            "PixAIの認証付き通信（Cookieまたはヘッダー）を検出できませんでした。"
            "ログイン状態、画面変更、接続状況の確認が必要です。"
        )

    def login_interactively(self) -> None:
        self._task_query_url = None
        self._task_operation_name = None
        self._authorization = None
        try:
            self.page.goto(SITE_URL, wait_until="domcontentloaded", timeout=self.timeout_ms)
        except Exception as exc:
            raise PixAIError(f"PixAIを開けませんでした: {exc}") from exc
        self.page.wait_for_timeout(1500)
        print("PixAIのログイン画面を確認してください。ログイン完了後、ここでEnterを押します。")
        input()

        # Google OAuth can take a few seconds to redirect back to PixAI after
        # the user finishes signing in. Do not reload during that transition.
        for _ in range(40):
            current_url = self.page.url or ""
            if "pixai.art" in current_url and "accounts.google.com" not in current_url:
                break
            self.page.wait_for_timeout(500)

        self._navigate_and_capture()
        LOGGER.info("PixAIのログインセッションを確認しました。")

    def _fetch_task_page(self, cursor: str | None) -> dict[str, Any]:
        params = {"first": "30", "withParameters": "true"}
        if cursor:
            params["after"] = cursor
        refreshed = False
        for attempt in range(3):
            if not self._authorization and not self._cookie_authenticated:
                self._navigate_and_capture()
            try:
                result = self.page.evaluate(
                    """
                    async ({url, authorization, browserId, timeout}) => {
                      const headers = {
                        "accept": "application/json"
                      };
                      if (authorization) headers["authorization"] = authorization;
                      if (browserId) headers["x-browser-id"] = browserId;
                      const controller = new AbortController();
                      const timer = setTimeout(() => controller.abort(), timeout);
                      try {
                        const response = await fetch(url, {
                          method: "GET", credentials: "include", headers,
                          signal: controller.signal
                        });
                        const text = await response.text();
                        let body = null;
                        try { body = JSON.parse(text); } catch {}
                        return {status: response.status, body};
                      } catch (error) {
                        return {status: 0, error: error.name};
                      } finally {
                        clearTimeout(timer);
                      }
                    }
                    """,
                    {
                        "url": TASKS_URL + "?" + urlencode(params),
                        "authorization": self.authorization,
                        "browserId": self._browser_id,
                        "timeout": self.timeout_ms,
                    },
                )
            except Exception as exc:
                raise PixAIError("PixAIの履歴取得中にブラウザとの接続が切れました。") from exc
            status = result.get("status")
            if status == 401:
                if not refreshed and attempt < 2:
                    refreshed = True
                    self._navigate_and_capture()
                    continue
                raise AuthenticationRequired(
                    "PixAIがHTTP 401（認証失敗）を返しました。`--login` で再ログインしてください。"
                )
            if status in (0, 429, 500, 502, 503, 504) and attempt < 2:
                LOGGER.warning("履歴APIの一時エラー（HTTP=%s）。自動再試行します。", status)
                self.page.wait_for_timeout(1000 * 2 ** attempt)
                continue
            if status != 200:
                raise PixAIError(f"PixAI履歴APIの取得失敗（HTTP={status}）。次の周期で再試行します。")
            body = result.get("body")
            if not isinstance(body, dict) or not isinstance(body.get("data"), list):
                raise PixAIError("PixAI履歴APIの応答形式が変わりました（data配列がありません）。")
            page_info = body.get("pageInfo")
            if not isinstance(page_info, dict) or not isinstance(page_info.get("hasNextPage"), bool):
                raise PixAIError("PixAI履歴APIのページ情報が変わりました。")
            for task in body["data"]:
                if (not isinstance(task, dict) or not task.get("id")
                        or not isinstance(task.get("status"), str)
                        or created_date_in_jst(task.get("createdAt")) is None):
                    raise PixAIError("PixAI履歴APIのタスク形式が変わりました。")
                if task["status"].lower() == "completed":
                    outputs = task.get("outputs")
                    if not isinstance(outputs, dict) or not isinstance(outputs.get("mediaIds"), list):
                        raise PixAIError("PixAI履歴APIの画像ID形式が変わりました。")
            return body
        raise PixAIError("PixAI履歴APIを取得できませんでした。")

    def fetch_tasks(self, minimum_date: str | None = None) -> dict[str, Any]:
        """Read all pages through the requested JST date, not just the newest 30."""
        tasks: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        seen_cursors: set[str] = set()
        cursor = None
        for page_number in range(1, 1001):
            body = self._fetch_task_page(cursor)
            page_tasks = body["data"]
            new_tasks = [t for t in page_tasks if str(t["id"]) not in seen_ids]
            tasks.extend(new_tasks)
            seen_ids.update(str(t["id"]) for t in new_tasks)
            LOGGER.info("履歴API %dページ目: %d件（累計%d件）。", page_number, len(page_tasks), len(tasks))
            if not body["pageInfo"]["hasNextPage"]:
                return {"data": tasks}
            if minimum_date and page_tasks and all(
                created_date_in_jst(t["createdAt"]) < minimum_date for t in page_tasks
            ):
                return {"data": tasks}
            cursor = body["pageInfo"].get("endCursor")
            if not new_tasks or not isinstance(cursor, str) or not cursor or cursor in seen_cursors:
                raise PixAIError("履歴APIのページ送りが進まないため終了しました。次の周期で再試行します。")
            seen_cursors.add(cursor)
        raise PixAIError("履歴APIのページ上限に達しました。同期完了にはしていません。")

    def fetch_task_prompts(self, task_ids: Iterable[str]) -> dict[str, str]:
        """Fetch original prompts for task IDs not present in the task summary."""

        ids = [str(task_id) for task_id in task_ids]
        if not ids:
            return {}

        for attempt in range(2):
            if not self._authorization and not self._cookie_authenticated:
                self._navigate_and_capture()

            try:
                results = self.page.evaluate(
                    """
                    async ({ids, query, authorization}) => {
                      const results = new Array(ids.length);
                      let nextIndex = 0;

                      async function loadOne(id) {
                        try {
                          const headers = {
                            "accept": "application/json",
                            "content-type": "application/json",
                            "x-apollo-operation-name": "getTaskById"
                          };
                          if (authorization) headers["authorization"] = authorization;
                          const response = await fetch("https://api.pixai.art/graphql", {
                            method: "POST",
                            credentials: "include",
                            signal: AbortSignal.timeout(30000),
                            headers,
                            body: JSON.stringify({
                              query,
                              operationName: "getTaskById",
                              variables: {id}
                            })
                          });
                          const text = await response.text();
                          let body;
                          try {
                            body = JSON.parse(text);
                          } catch {
                            body = {raw: text.slice(0, 300)};
                          }
                          return {id, status: response.status, body};
                        } catch (error) {
                          return {id, status: 0, error: String(error)};
                        }
                      }

                      async function worker() {
                        while (true) {
                          const index = nextIndex++;
                          if (index >= ids.length) return;
                          results[index] = await loadOne(ids[index]);
                        }
                      }

                      await Promise.all(
                        Array.from({length: Math.min(4, ids.length)}, () => worker())
                      );
                      return results;
                    }
                    """,
                    {
                        "ids": ids,
                        "query": TASK_DETAIL_QUERY,
                        "authorization": self.authorization,
                    },
                )
            except Exception as exc:
                raise PixAIError(f"元プロンプトの取得に失敗しました: {exc}") from exc

            if any(result.get("status") in (401, 403) for result in results):
                if attempt == 0:
                    self._navigate_and_capture()
                    continue
                raise AuthenticationRequired(
                    "PixAIのログインセッションが期限切れです。`--login` を再実行してください。"
                )

            prompts: dict[str, str] = {}
            for result in results:
                if result.get("status") != 200:
                    LOGGER.warning(
                        "元プロンプトを取得できませんでした task_id=%s HTTP=%s",
                        result.get("id"),
                        result.get("status"),
                    )
                    continue
                task = ((result.get("body") or {}).get("data") or {}).get("task") or {}
                if not isinstance(task, dict):
                    continue
                task_id = str(task.get("id") or result.get("id"))
                prompt = _original_prompt_from_parameters(task.get("parameters"))
                # Empty string is cached intentionally so a task with hidden or
                # unavailable prompts is not requested on every poll.
                prompts[task_id] = prompt or ""
            return prompts

        raise AuthenticationRequired("元プロンプト取得用のセッションを確認できませんでした。")


def _download_pending(
    images: Iterable[ImageToDownload],
    state: dict[str, Any],
    output_dir: Path,
    state_path: Path,
    authorization: str | None,
    workers: int,
    cookies: Iterable[dict[str, Any]] | None = None,
) -> tuple[int, int]:
    legacy_downloaded = {str(media_id) for media_id in state.get("downloaded_media_ids", [])}
    pending: list[ImageToDownload] = []
    file_index: tuple[dict[str, Path], dict[str, Path]] | None = None
    recovered = 0
    state_changed = False

    for image in images:
        if image.media_id in legacy_downloaded:
            # Migrate old media-ID records to the compact task/index mask.
            _mark_task_index_handled(state, image.task_id, image.index - 1)
            legacy_downloaded.discard(image.media_id)
            state_changed = True
            continue

        if _is_task_index_handled(state, image.task_id, image.index - 1):
            # This also intentionally skips files that the user deleted.
            continue

        if file_index is None:
            # At most one directory scan, even during a large catch-up. Build
            # it lazily so ordinary all-handled polls do no extra file I/O.
            by_stem: dict[str, Path] = {}
            by_media: dict[str, Path] = {}
            if output_dir.is_dir():
                for candidate in output_dir.iterdir():
                    try:
                        if (not candidate.is_file() or candidate.suffix.lower() not in {
                            ".webp", ".png", ".jpg", ".jpeg", ".jfif", ".gif", ".avif", ".bin"
                        } or candidate.stat().st_size <= 0):
                            continue
                    except OSError:
                        continue
                    by_stem[candidate.stem] = candidate
                    match = re.search(r"media-([^.]+)\.", candidate.name)
                    if match:
                        by_media[match.group(1)] = candidate
            file_index = by_stem, by_media
        existing = _existing_image_file(output_dir, image, file_index)
        if existing:
            _mark_task_index_handled(state, image.task_id, image.index - 1)
            recovered += 1
            state_changed = True
            LOGGER.info("既存ファイルを再利用: %s", existing.name)
        else:
            pending.append(image)

    if state_changed:
        state["downloaded_media_ids"] = sorted(legacy_downloaded)
        save_state(state_path, state)

    if not pending:
        return 0, recovered

    LOGGER.info("新規画像 %d枚を%d並列で取得します。", len(pending), min(workers, len(pending)))
    success = 0
    failed = 0
    with ThreadPoolExecutor(max_workers=max(1, workers)) as executor:
        futures = {
            executor.submit(download_image, image, output_dir, authorization, cookies=cookies): image
            for image in pending
        }
        for future in as_completed(futures):
            image = futures[future]
            try:
                path = future.result()
            except Exception as exc:
                LOGGER.error("取得失敗 media_id=%s: %s", image.media_id, exc)
                failed += 1
                continue
            _mark_task_index_handled(state, image.task_id, image.index - 1)
            success += 1
            state["downloaded_media_ids"] = sorted(legacy_downloaded)
            save_state(state_path, state)
            LOGGER.info("保存: %s", path)

    if failed:
        raise PixAIError(f"画像{failed}枚の取得が未完了です。保存済み分を保持し、次の周期で再試行します。")
    return success, recovered


def _mark_current_as_downloaded(
    images: Iterable[ImageToDownload], state: dict[str, Any], state_path: Path
) -> int:
    legacy_downloaded = {str(media_id) for media_id in state.get("downloaded_media_ids", [])}
    newly_marked = 0
    for image in images:
        if not _is_task_index_handled(state, image.task_id, image.index - 1):
            newly_marked += 1
        _mark_task_index_handled(state, image.task_id, image.index - 1)
        legacy_downloaded.discard(image.media_id)
    state["downloaded_media_ids"] = sorted(legacy_downloaded)
    state["initialized"] = True
    save_state(state_path, state)
    return newly_marked


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="PixAIの生成履歴から未取得画像を直接ダウンロードします。"
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--login", action="store_true", help="専用ブラウザプロファイルへログインする")
    mode.add_argument("--once", action="store_true", help="現在の履歴を1回だけ取得して終了する")
    mode.add_argument("--watch", action="store_true", help="新しい生成を監視し続ける（既定）")
    parser.add_argument(
        "--today",
        action="store_true",
        help="日本時間の本日作成分だけを対象にする",
    )
    parser.add_argument(
        "--after-date",
        type=str,
        help="指定した日本時間の日付より後に作成されたタスクだけを対象にする（YYYY-MM-DD）",
    )
    parser.add_argument(
        "--from-now",
        action="store_true",
        help="初回監視時に既存履歴を保存せず、以後の新規生成だけを対象にする",
    )
    parser.add_argument("--interval", type=int, default=20, help="監視間隔（秒、既定: 20）")
    parser.add_argument("--workers", type=int, default=8, help="同時ダウンロード数（既定: 8）")
    parser.add_argument("--output", type=Path, default=Path(DEFAULT_OUTPUT_DIR), help="保存先")
    parser.add_argument("--profile", type=Path, default=Path(DEFAULT_PROFILE_DIR), help="ログインプロファイル")
    parser.add_argument(
        "--cdp-port",
        type=int,
        default=DEFAULT_CDP_PORT,
        help=f"通常版Chromeのローカル接続ポート（既定: {DEFAULT_CDP_PORT}）",
    )
    parser.add_argument("--state", type=Path, default=Path(DEFAULT_STATE_FILE), help="取得済みIDの状態ファイル")
    parser.add_argument("--headed", action="store_true", help="監視中もブラウザ画面を表示する")
    parser.add_argument("--log-file", type=Path, help="ログをファイルにも保存する")
    return parser


def _configure_logging(log_file: Path | None) -> None:
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    if log_file:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(log_file, encoding="utf-8"))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=handlers,
    )


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    _configure_logging(args.log_file)

    if args.interval < 5:
        LOGGER.error("--interval は5秒以上にしてください。")
        return 2
    if args.workers < 1 or args.workers > 32:
        LOGGER.error("--workers は1〜32の範囲にしてください。")
        return 2
    if args.cdp_port < 1024 or args.cdp_port > 65535:
        LOGGER.error("--cdp-port は1024〜65535の範囲にしてください。")
        return 2
    if args.after_date:
        try:
            args.after_date = datetime.strptime(args.after_date, "%Y-%m-%d").date().isoformat()
        except ValueError:
            LOGGER.error("--after-date は YYYY-MM-DD 形式で指定してください。")
            return 2

    args.output = args.output.resolve()
    args.profile = args.profile.resolve()
    args.state = args.state.resolve()

    if args.login:
        with PixAIWebSession(args.profile, headless=False) as session:
            session.login_interactively()
        return 0

    state = load_state(args.state)
    registered_local_files = register_local_image_names(args.output, state)
    if registered_local_files:
        LOGGER.info(
            "保存先の既存ファイル%d件を再取得禁止リストへ登録しました。",
            registered_local_files,
        )
        save_state(args.state, state)
    watch = not args.once
    first_poll = True

    try:
        with PixAIWebSession(
            args.profile,
            headless=not args.headed,
            cdp_port=args.cdp_port,
        ) as session:
            while True:
                scan_started = datetime.now(JST)
                minimum_date, full_scan = _history_scan_plan(state, args.after_date, scan_started)
                if args.today:
                    minimum_date = scan_started.date().isoformat()
                    full_scan = False
                LOGGER.info(
                    "履歴確認: %s（%s以降）。",
                    "全対象の再照合" if full_scan else "最近の履歴",
                    minimum_date or "最初の生成日",
                )
                payload = session.fetch_tasks(minimum_date=minimum_date)
                prompt_cache = state.setdefault("prompt_by_task_id", {})
                skip_current_history = args.from_now and first_poll and not state.get("initialized")
                eligible_task_ids = None
                if args.today:
                    today = datetime.now(JST).date().isoformat()
                    eligible_task_ids = set(completed_task_ids_for_date(payload, today))
                    LOGGER.info("日本時間%s作成分の完成済みタスクを%d件検出しました。", today, len(eligible_task_ids))
                if args.after_date:
                    after_date_task_ids = set(completed_task_ids_after_date(payload, args.after_date))
                    eligible_task_ids = (
                        after_date_task_ids
                        if eligible_task_ids is None
                        else eligible_task_ids & after_date_task_ids
                    )
                    LOGGER.info(
                        "日本時間%sより後に作成された完成済みタスクを%d件検出しました。",
                        args.after_date,
                        len(after_date_task_ids),
                    )

                if not skip_current_history:
                    # REST includes parameters, including the original natural
                    # prompt, so no per-task GraphQL request is usually needed.
                    for edge in _task_edges(payload):
                        node = edge.get("node") or {}
                        task_id = str(node.get("id"))
                        if eligible_task_ids is not None and task_id not in eligible_task_ids:
                            continue
                        if isinstance(node.get("parameters"), dict) or isinstance(node.get("prompts"), str):
                            prompt_cache[task_id] = (
                                _original_prompt_from_parameters(node.get("parameters"))
                                or (node.get("prompts") if isinstance(node.get("prompts"), str) else "")
                            )
                    missing_prompt_task_ids = [
                        task_id
                        for task_id in completed_task_ids(payload)
                        if eligible_task_ids is None or task_id in eligible_task_ids
                        if task_id not in prompt_cache
                    ]
                    if missing_prompt_task_ids:
                        LOGGER.info(
                            "元プロンプトを%dタスク分取得します。",
                            len(missing_prompt_task_ids),
                        )
                        prompt_cache.update(session.fetch_task_prompts(missing_prompt_task_ids))
                        save_state(args.state, state)

                images = extract_images(payload, prompt_cache)
                if eligible_task_ids is not None:
                    images = [image for image in images if image.task_id in eligible_task_ids]
                LOGGER.info("生成履歴から完成済み画像を%d枚検出しました。", len(images))

                if skip_current_history:
                    skipped = _mark_current_as_downloaded(images, state, args.state)
                    LOGGER.info("初回の既存画像%d枚をスキップしました。", skipped)
                else:
                    success, recovered = _download_pending(
                        images,
                        state,
                        args.output,
                        args.state,
                        session.authorization,
                        args.workers,
                        cookies=session.download_cookies,
                    )
                    LOGGER.info("今回の処理: 新規保存%d枚、既存再利用%d枚。", success, recovered)

                state["initialized"] = True
                if not args.today:
                    previous_sync = state.get("rest_history_sync") or {}
                    state["rest_history_sync"] = {
                        "after_date": args.after_date,
                        "checked_at": scan_started.isoformat(),
                        "full_scan_at": (
                            scan_started.isoformat() if full_scan else previous_sync["full_scan_at"]
                        ),
                    }
                save_state(args.state, state)
                first_poll = False

                if not watch:
                    return 0
                time.sleep(args.interval)
    except AuthenticationRequired as exc:
        LOGGER.error("%s", exc)
        return 1
    except KeyboardInterrupt:
        LOGGER.info("停止しました。")
        return 0
    except PixAIError as exc:
        LOGGER.error("%s", exc)
        return 1


if __name__ == "__main__":
    sys.exit(main())
