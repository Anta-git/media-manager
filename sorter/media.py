"""Reading images and videos: details, frames and thumbnails."""
import io, json, re, subprocess, warnings
from datetime import datetime
from PIL import Image, ImageOps

Image.MAX_IMAGE_PIXELS = 400_000_000
warnings.simplefilter("ignore", Image.DecompressionBombWarning)
IMAGE = {"jpg", "jpeg", "jfif", "png", "gif", "webp", "bmp", "tif", "tiff", "avif", "heic", "heif",
         "jxl", "jpg_large", "jpg-large", "jpg_orig", "png_large", "png-large"}
VIDEO = {"mp4", "webm", "mov", "mkv", "avi", "m4v", "wmv", "flv", "mpg", "mpeg", "3gp", "ts", "m2ts", "ogv"}
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _run(args, timeout=60):
    return subprocess.run(args, capture_output=True, stdin=subprocess.DEVNULL, timeout=timeout,
                          creationflags=NO_WINDOW)


def _exif_date(v):
    try:
        d = datetime.strptime(str(v).strip("\0 ")[:19], "%Y:%m:%d %H:%M:%S")
        return d if d.year >= 1990 else None
    except ValueError:
        return None


def _gps(exif):
    try:
        g = exif.get_ifd(0x8825)
        def deg(v, ref):
            x = float(v[0]) + float(v[1]) / 60 + float(v[2]) / 3600
            return -x if ref in ("S", "W") else x
        return f"{deg(g[2], g[1]):.5f},{deg(g[4], g[3]):.5f}" if 2 in g and 4 in g else None
    except Exception:
        return None


def ffprobe(path):
    p = _run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams", str(path)])
    data = json.loads(p.stdout or b"{}")
    v = next((s for s in data.get("streams", []) if s.get("codec_type") == "video"), None)
    if not v:
        msg = p.stderr.decode("utf-8", "replace").strip().splitlines()
        raise ValueError(msg[-1][:200] if msg else "no video stream")
    w, h = v.get("width"), v.get("height")
    if not w or not h:                 # ffprobe trusts the extension even for junk
        raise ValueError("not a readable picture or video")
    rot = next((s["rotation"] for s in v.get("side_data_list", []) if "rotation" in s), 0)
    if abs(int(rot)) % 180 == 90:
        w, h = h, w
    fmt = data.get("format", {})
    taken = None
    m = re.match(r"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)", fmt.get("tags", {}).get("creation_time", ""))
    if m and int(m[1]) >= 1990:
        taken = datetime(*map(int, m.groups()))
    return {"width": w, "height": h, "taken": taken,
            "duration": float(fmt["duration"]) if fmt.get("duration") else None}


def details(path, ext):
    """Header-only read: dimensions, date, camera, location."""
    if ext in VIDEO:
        return {"kind": "video", **ffprobe(path)}
    try:
        with Image.open(path) as im:
            exif = im.getexif()
            w, h = im.size
            if exif.get(0x0112) in (5, 6, 7, 8):
                w, h = h, w
            sub = exif.get_ifd(0x8769)
            camera = " ".join(str(exif.get(t, "")).strip("\0 ") for t in (0x010F, 0x0110)).strip()
            return {"kind": "animation" if getattr(im, "is_animated", False) else "image",
                    "width": w, "height": h, "camera": camera or None, "gps": _gps(exif),
                    "taken": _exif_date(sub.get(0x9003) or sub.get(0x9004) or "")}
    except Image.UnidentifiedImageError:       # HEIC, JPEG XL: ffmpeg may know them
        info = ffprobe(path)
        info["duration"] = None
        return {"kind": "image", **info}


def _frame(path, at=None, max_side=None):
    args = ["ffmpeg", "-nostdin", "-v", "error"]
    if at:
        args += ["-ss", f"{at:.3f}"]
    args += ["-i", str(path), "-frames:v", "1"]
    if max_side:
        args += ["-vf", f"scale='min({max_side},iw)':'min({max_side},ih)':force_original_aspect_ratio=decrease"]
    p = _run(args + ["-f", "image2pipe", "-c:v", "bmp", "-"])
    if not p.stdout:
        raise ValueError(p.stderr.decode("utf-8", "replace").strip()[-200:] or "no frame decoded")
    return Image.open(io.BytesIO(p.stdout)).convert("RGB")


def _flatten(im):
    if im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info:
        im = im.convert("RGBA")
        bg = Image.new("RGBA", im.size, "white")
        bg.alpha_composite(im)
        im = bg
    return im.convert("RGB")


def load_image(path, max_side=None):
    try:
        with Image.open(path) as im:
            if max_side:
                im.draft("RGB", (max_side, max_side))   # JPEG: decode at reduced scale
            return _flatten(ImageOps.exif_transpose(im))
    except Image.UnidentifiedImageError:
        return _frame(path, max_side=max_side)


def frames(path, kind, duration, max_side=900):
    """The pictures the AI looks at: one for an image, up to four for a video."""
    if kind != "video":
        return [load_image(path, max_side)]
    out, err = [], None
    for f in ((0.1, 0.35, 0.6, 0.85) if duration and duration > 2 else (0,)):
        try:
            out.append(_frame(path, f * (duration or 0), max_side))
        except Exception as e:
            err = e
    if not out:
        try:
            out.append(_frame(path, None, max_side))
        except Exception:
            raise err
    return out


def thumbnail(path, kind, duration, dest, size=320):
    im = _frame(path, min((duration or 0) * 0.1, 10), size) if kind == "video" else load_image(path, size)
    im.thumbnail((size, size))
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(f".{id(im)}.tmp")
    im.save(tmp, "JPEG", quality=80)
    tmp.replace(dest)
