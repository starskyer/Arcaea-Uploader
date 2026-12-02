"""Media helpers adapted from the maintainer's resize_and_preview.py.

The original snapshot and change record live in _legacy/. Helpers operate only
on explicitly supplied work files; no whole-assets traversal or implicit deletion.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

from PIL import Image


class MediaError(ValueError):
    """Invalid media settings or failed FFmpeg processing."""


IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png"}
JACKET_SIZE = (768, 768)
JACKET_THUMBNAIL_SIZE = (384, 384)


def jacket_spec(name: str) -> tuple[str, tuple[int, int]]:
    """Return the 1080-client filename and size for base or difficulty artwork."""
    match = re.fullmatch(r"(?:1080_)?(base|[0-4])(_256)?\.(?:jpg|jpeg|png)", name.casefold())
    if not match:
        raise MediaError(f"Not a jacket filename: {name}")
    stem = match[1] + (match[2] or "")
    return "1080_" + stem + ".jpg", JACKET_THUMBNAIL_SIZE if match[2] else JACKET_SIZE


def normalize_image(source: Path, target: Path, *, size=None):
    """Write a real JPEG in a private copy; composite transparency onto white."""
    source, target = Path(source), Path(target)
    if source.resolve() == target.resolve():
        raise MediaError("图片源文件与输出文件必须分开。")
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".image-", dir=target.parent) as temp:
        staged = Path(temp) / target.name
        with Image.open(source) as image:
            if image.format == "JPEG" and image.mode == "RGB" and (size is None or image.size == size):
                image.verify()
                shutil.copyfile(source, staged)
            else:
                if image.mode in {"RGBA", "LA"} or "transparency" in image.info:
                    rgba = image.convert("RGBA")
                    output = Image.new("RGB", image.size, "white")
                    output.paste(rgba, mask=rgba.getchannel("A"))
                else:
                    output = image.convert("RGB")
                if size is not None and output.size != size:
                    output = output.resize(size, Image.Resampling.LANCZOS)
                output.save(staged, format="JPEG", quality=90, optimize=True)
        staged.replace(target)
    return target


def resolve_ffmpeg(configured: str = "") -> str:
    value = configured.strip() or "ffmpeg"
    found = shutil.which(value)
    if not found:
        raise MediaError("找不到 FFmpeg，请在配置页指定可执行文件，或将 FFmpeg 加入 PATH。")
    return found


def transcode_audio(source: Path, target: Path, *, ffmpeg_path: str = "") -> Path:
    """Convert a full MP3/WAV to Vorbis, preserving the original input."""
    source, target = Path(source), Path(target)
    if source.resolve() == target.resolve():
        raise MediaError("音频源文件与转码输出必须分开。")
    if target.exists():
        raise FileExistsError(target)
    ffmpeg = resolve_ffmpeg(ffmpeg_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".transcode-", dir=target.parent) as temp:
        output = Path(temp) / "audio.ogg"
        _run(ffmpeg, ["-i", str(source), "-vn", "-c:a", "libvorbis", "-q:a", "6", "-y", str(output)])
        if not output.is_file() or not output.stat().st_size:
            raise MediaError("未生成有效的 OGG 音频。")
        _run(ffmpeg, ["-i", str(output), "-f", "null", "-"])
        output.replace(target)
    return target


def _run(ffmpeg: str, args: list[str], timeout: int = 120):
    options = {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}
    try:
        subprocess.run([ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", *args],
                       check=True, capture_output=True, text=True, encoding="utf-8", errors="replace",
                       timeout=timeout, **options)
    except (OSError, subprocess.TimeoutExpired, subprocess.CalledProcessError) as exc:
        detail = getattr(exc, "stderr", None) or str(exc)
        raise MediaError(f"FFmpeg 处理失败：{detail[-2000:]}") from exc


def normalize_jacket(source: Path, destination: Path, *, replace: bool = False) -> Path:
    """Prepare 768/384-pixel 1080-client JPEG artwork without changing input."""
    source, destination = Path(source), Path(destination)
    name, size = jacket_spec(source.name)
    target = destination / name
    if source.resolve() == target.resolve():
        raise MediaError("曲绘源文件与输出文件必须分开。")
    if target.exists() and not replace:
        raise FileExistsError(target)
    destination.mkdir(parents=True, exist_ok=True)
    return normalize_image(source, target, size=size)


def normalize_jacket_directory(folder: Path, *, fill_thumbnails: bool = True, on_change=None):
    """Normalize an explicitly supplied private working directory, never inputs.

    Stage every variant first. Conflicting legacy/prefixed images require review;
    equivalent aliases are removed only after their normalized output is saved.
    Replacements break hardlinks rather than modifying shared image bytes.
    """
    folder = Path(folder)
    if not folder.is_dir():
        return
    groups = {}
    for source in sorted(folder.iterdir()):
        try:
            name, _ = jacket_spec(source.name)
        except MediaError:
            continue
        if source.is_symlink() or not source.is_file():
            raise MediaError(f"曲绘不是普通文件：{source}")
        groups.setdefault(name, []).append(source)
    with TemporaryDirectory(prefix=".jackets-", dir=folder) as temporary:
        staged = Path(temporary)
        for name, sources in groups.items():
            for number, source in enumerate(sources):
                prepared = normalize_jacket(source, staged / str(number))
                target = staged / name
                if target.exists() and target.read_bytes() != prepared.read_bytes():
                    raise MediaError(f"同一曲绘存在不同内容，请人工选择：{folder / name}")
                if not target.exists():
                    shutil.copyfile(prepared, target)
        if fill_thumbnails:
            for name in list(groups):
                if name.endswith("_256.jpg"):
                    continue
                small = name[:-4] + "_256.jpg"
                if small not in groups:
                    normalize_image(staged / name, staged / small, size=JACKET_THUMBNAIL_SIZE)
                    groups[small] = []
        for name, sources in groups.items():
            prepared, target = staged / name, folder / name
            changed = not target.is_file() or target.read_bytes() != prepared.read_bytes()
            aliases = [source for source in sources if source.name != name]
            if changed:
                prepared.replace(target)
            for source in aliases:
                # A case-only alias is the same path on Windows.
                if os.path.normcase(str(source)) != os.path.normcase(str(target)):
                    source.unlink()
            if (changed or aliases) and on_change:
                width, height = jacket_spec(name)[1]
                on_change(f"曲绘已规范为 {name}（{width}×{height}）：{folder.name}。")


def make_thumbnail(source: Path, target: Path):
    """Create a missing 384×384 JPEG thumbnail without changing the source."""
    source, target = Path(source), Path(target)
    if target.exists() or source.resolve() == target.resolve():
        raise FileExistsError(target)
    return normalize_image(source, target, size=(384, 384))


def preview_interval(song: dict, rating_class: int | None = None) -> tuple[int, int]:
    if rating_class is not None and (type(rating_class) is not int or rating_class not in range(5)):
        raise MediaError("ratingClass 必须是 0–4。")
    matches = [d for d in song.get("difficulties", []) if d.get("ratingClass") == rating_class]
    if len(matches) > 1:
        raise MediaError("songlist 中存在重复 ratingClass。")
    difficulty = matches[0] if rating_class is not None and matches else {}
    start = difficulty.get("audioPreview", song.get("audioPreview"))
    end = difficulty.get("audioPreviewEnd", song.get("audioPreviewEnd"))
    if type(start) is not int or type(end) is not int or start < 0 or end <= start:
        raise MediaError("预览起止时间必须是非负毫秒整数，且结束时间大于开始时间。")
    return start, end


@dataclass(frozen=True)
class PreviewResult:
    file: Path
    start_ms: int
    end_ms: int


def create_preview(source: Path, target: Path, song: dict, *, rating_class: int | None = None,
                   ffmpeg_path: str = "", replace: bool = False) -> PreviewResult:
    """Generate and validate a preview; full source audio is never removed.

The caller supplies the output filename, so unresolved independent-audio client
filenames are not guessed here. Existing previews are regenerated only on an
explicit replace request after reviewing the final songlist.
"""
    source, target = Path(source), Path(target)
    if source.resolve() == target.resolve():
        raise MediaError("预览不能覆盖完整源音频。")
    if not source.is_file():
        raise FileNotFoundError(source)
    if target.exists() and not replace:
        raise FileExistsError(target)
    start, end = preview_interval(song, rating_class)
    ffmpeg = resolve_ffmpeg(ffmpeg_path)
    duration = (end - start) / 1000
    target.parent.mkdir(parents=True, exist_ok=True)
    # Preserve the original two-stage PCM -> faded Vorbis workflow.
    with TemporaryDirectory(prefix=".preview-", dir=target.parent) as temp:
        wav = Path(temp) / "clip.wav"
        preview = Path(temp) / "preview.ogg"
        _run(ffmpeg, ["-i", str(source), "-ss", str(start / 1000), "-to", str(end / 1000),
                      "-vn", "-c:a", "pcm_s16le", "-y", str(wav)])
        fade = f"afade=t=in:st=0:d=0.5,afade=t=out:st={max(0, duration - 2)}:d=2"
        _run(ffmpeg, ["-i", str(wav), "-af", fade, "-c:a", "libvorbis", "-y", str(preview)])
        if not preview.is_file() or not preview.stat().st_size:
            raise MediaError("FFmpeg 未生成有效的预览文件。")
        _run(ffmpeg, ["-i", str(preview), "-f", "null", "-"])
        preview.replace(target)
    return PreviewResult(target, start, end)
