"""截取当前桌面，输出写到 --out。仅供用户明确授权后本机使用。"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

MAX_IMAGE_BYTES = 10 * 1024 * 1024


def _stamp() -> str:
    return time.strftime("%Y%m%d_%H%M%S")


def _grab():
    from PIL import ImageGrab

    try:
        return ImageGrab.grab(all_screens=True)
    except TypeError:
        return ImageGrab.grab()


def _save_image(image, dest: Path) -> Path:
    image.save(dest, "PNG")
    if dest.stat().st_size <= MAX_IMAGE_BYTES:
        return dest
    jpg = dest.with_suffix(".jpg")
    image.convert("RGB").save(jpg, "JPEG", quality=85)
    dest.unlink(missing_ok=True)
    if not jpg.is_file() or jpg.stat().st_size > MAX_IMAGE_BYTES:
        raise RuntimeError("截图超过 10MB，飞书发不出去")
    return jpg


def shot(out: Path) -> Path:
    out.mkdir(parents=True, exist_ok=True)
    dest = out / f"shot_{_stamp()}.png"
    try:
        image = _grab()
    except Exception as exc:
        raise RuntimeError(f"截图失败：{exc}") from exc
    saved = _save_image(image, dest)
    print(saved)
    return saved


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="截取桌面，写到发件箱")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        shot(args.out)
    except Exception as exc:
        print(str(exc), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
