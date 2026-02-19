"""
Visual Service (v2 — style-driven title cards from pipeline.json)
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
from pathlib import Path
from typing import Optional

from ..config.loader import RuntimeConfig
from ..utils.models import ScriptSection, VideoScript, VisualAsset, VisualMarker

logger = logging.getLogger(__name__)


class VisualService:
    def __init__(self, cfg: RuntimeConfig):
        self.cfg = cfg
        self.screenshot_dir = Path(cfg.temp_dir) / "screenshots"
        self.screenshot_dir.mkdir(parents=True, exist_ok=True)

    async def collect_visuals(self, script: VideoScript) -> list[VisualAsset]:
        try:
            from playwright.async_api import async_playwright
        except ImportError:
            raise ImportError("playwright not installed: pip install playwright && playwright install chromium")

        assets: list[VisualAsset] = []
        async with async_playwright() as pw:
            browser = await pw.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"])
            ctx = await browser.new_context(
                viewport={"width": self.cfg.canvas_width, "height": self.cfg.canvas_height}
            )
            ctx.set_default_timeout(20_000)
            for section in script.sections:
                assets.extend(await self._process_section(ctx, section))
            await browser.close()

        logger.info(f"[Visual] {len(assets)} assets collected")
        return assets

    async def _process_section(self, ctx, section: ScriptSection) -> list[VisualAsset]:
        assets = [await self._title_card(section)]
        for marker in section.visual_markers:
            if marker.marker_type == "screenshot" and marker.url:
                a = await self._screenshot(ctx, marker, section.section_id)
                if a:
                    assets.append(a)
        return assets

    async def _screenshot(self, ctx, marker: VisualMarker, section_id: str) -> Optional[VisualAsset]:
        url = marker.url
        cache_key = hashlib.md5(url.encode()).hexdigest()
        out = self.screenshot_dir / f"ss_{section_id}_{cache_key}.png"
        if out.exists():
            return VisualAsset(section_id=section_id, asset_type="screenshot", file_path=out, url=url)
        try:
            page = await ctx.new_page()
            await page.goto(url, wait_until="domcontentloaded", timeout=20_000)
            await asyncio.sleep(1.5)
            await page.screenshot(path=str(out), full_page=False, type="png")
            await page.close()
            return VisualAsset(section_id=section_id, asset_type="screenshot", file_path=out, url=url)
        except Exception as exc:
            logger.warning(f"[Visual] Screenshot failed {url}: {exc}")
            try:
                await page.close()
            except Exception:
                pass
            return None

    async def _title_card(self, section: ScriptSection) -> VisualAsset:
        out = self.screenshot_dir / f"title_{section.section_id}.png"
        if not out.exists():
            style = self.cfg.video_style
            accent_colours = style.get("accent_colours", ["#4A9EFF", "#FF6B35", "#00C896"])
            # Pick accent colour by section index (cycle)
            section_types = ["intro", "main", "demo", "deep_dive", "comparison", "conclusion"]
            idx = section_types.index(section.section_type) if section.section_type in section_types else 0
            accent = accent_colours[idx % len(accent_colours)]
            bg = style.get("background_colour", "#0F1117")
            layout = style.get("title_card_layout", "left_accent_bar")
            try:
                _make_title_card_pil(
                    out, section.title, section.section_type,
                    (self.cfg.canvas_width, self.cfg.canvas_height),
                    bg_hex=bg, accent_hex=accent, layout=layout,
                )
            except Exception as exc:
                logger.warning(f"[Visual] PIL title card failed: {exc}, using ffmpeg fallback")
                _ffmpeg_placeholder(out, bg, self.cfg.canvas_width, self.cfg.canvas_height)
        return VisualAsset(section_id=section.section_id, asset_type="title_card", file_path=out, description=section.title)


def _hex_to_rgb(h: str) -> tuple[int, int, int]:
    h = h.lstrip("#")
    return tuple(int(h[i:i+2], 16) for i in (0, 2, 4))


def _make_title_card_pil(path, title, section_type, size, bg_hex, accent_hex, layout):
    from PIL import Image, ImageDraw, ImageFont
    w, h = size
    bg = _hex_to_rgb(bg_hex)
    accent = _hex_to_rgb(accent_hex)
    img = Image.new("RGB", (w, h), color=bg)
    draw = ImageDraw.Draw(img)

    try:
        font_lg = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 72)
        font_sm = ImageFont.truetype("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 36)
    except OSError:
        font_lg = ImageFont.load_default()
        font_sm = ImageFont.load_default()

    if layout == "left_accent_bar":
        draw.rectangle([0, 0, 12, h], fill=accent)
        draw.text((80, h // 2 - 60), section_type.replace("_", " ").upper(), fill=accent, font=font_sm)
        _draw_wrapped(draw, title, font_lg, (80, h // 2 - 10), w - 160, "white")
    elif layout == "bottom_bar":
        draw.rectangle([0, h - 140, w, h], fill=accent)
        draw.text((60, h - 110), title[:80], fill="white", font=font_lg)
    elif layout == "full_overlay":
        overlay = Image.new("RGBA", (w, h), (*bg, 200))
        img.paste(Image.new("RGB", (w, h), color=accent), (0, h // 2 - 4), Image.new("L", (w, 8), 255))
        _draw_wrapped(draw, title, font_lg, (80, h // 2 + 20), w - 160, "white")

    img.save(str(path), "PNG")


def _draw_wrapped(draw, text, font, pos, max_width, colour):
    from PIL import ImageDraw
    words = text.split()
    lines, current = [], ""
    for word in words:
        test = f"{current} {word}".strip()
        bbox = draw.textbbox((0, 0), test, font=font)
        if bbox[2] - bbox[0] > max_width and current:
            lines.append(current)
            current = word
        else:
            current = test
    if current:
        lines.append(current)
    x, y = pos
    for line in lines:
        draw.text((x, y), line, fill=colour, font=font)
        y += 90


def _ffmpeg_placeholder(path, bg_hex, w, h):
    import subprocess
    colour = bg_hex.lstrip("#")
    subprocess.run(["ffmpeg", "-y", "-f", "lavfi", "-i", f"color=c=0x{colour}:s={w}x{h}", "-vframes", "1", str(path)], capture_output=True)
