"""
Failure replay recorder for ONdongne PWA Probe.

Maintains a rolling in-memory ring buffer of step screenshots and tap overlays,
and materializes a self-contained failure replay bundle (PNG frames, animated GIF,
redacted metadata.json, and standalone HTML viewer) whenever an assertion or
transition fails.
"""
from __future__ import annotations

import base64
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
import html
import io
import json
from pathlib import Path
import re
import time
from typing import TYPE_CHECKING, Any

from PIL import Image, ImageDraw, ImageFont

from .config import REPORTS_DIR, Finding, _redact_obj, redact_sensitive

if TYPE_CHECKING:
    from .session import ActiveSession

REPLAYS_DIR = REPORTS_DIR / "replays"

_CANVAS_WIDTH = 360
_DEFAULT_IMG_HEIGHT = 800
_HUD_HEIGHT = 48
_FRAME_DURATION_MS = 520
_FINAL_FRAME_DURATION_MS = 1600
_MAX_AX_SNAPSHOT = 160
_MAX_TELEMETRY_ITEMS = 80
_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_WINDOWS_FONT_PATH = Path("C:/Windows/Fonts/malgun.ttf")


def _safe_slug(text: str, *, max_len: int = 40) -> str:
    cleaned = _SLUG_RE.sub("-", (text or "").strip()).strip("-_").lower()
    if not cleaned:
        return "failure"
    return cleaned[:max_len].strip("-_") or "failure"


def _load_font(size: int) -> ImageFont.ImageFont | ImageFont.FreeTypeFont:
    if _WINDOWS_FONT_PATH.is_file():
        try:
            return ImageFont.truetype(str(_WINDOWS_FONT_PATH), size=size)
        except OSError:
            pass
    return ImageFont.load_default()


def _truncate(text: str, max_len: int) -> str:
    s = " ".join((text or "").split())
    if len(s) <= max_len:
        return s
    return s[: max(1, max_len - 3)] + "..."


def _escape_script_json(payload: Any) -> str:
    raw = json.dumps(payload, ensure_ascii=False)
    return raw.replace("</", "<\\/")


def _extract_route(session: ActiveSession | None) -> str:
    if session is None:
        return "/"
    raw_url = str(getattr(getattr(session, "page", None), "url", "") or "")
    base_url = str(getattr(session, "base_url", "") or "").rstrip("/")
    if base_url and raw_url.startswith(base_url):
        trimmed = raw_url[len(base_url) :]
    else:
        trimmed = raw_url.replace(base_url, "") if base_url else raw_url
    route = trimmed.split("?", 1)[0].split("#", 1)[0]
    return route or "/"


def _normalize_tap(tap: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(tap, dict):
        return None
    out: dict[str, Any] = {}
    for key in ("x", "y", "vw", "vh"):
        val = tap.get(key)
        if val is not None:
            try:
                out[key] = float(val)
            except (TypeError, ValueError):
                pass
    for key in ("role", "name", "layer"):
        if tap.get(key) is not None:
            out[key] = redact_sensitive(str(tap[key]))
    box = tap.get("box")
    if isinstance(box, dict):
        norm_box: dict[str, float] = {}
        for bk in ("left", "top", "width", "height"):
            bv = box.get(bk)
            if bv is not None:
                try:
                    norm_box[bk] = float(bv)
                except (TypeError, ValueError):
                    pass
        if norm_box:
            out["box"] = norm_box
    return _redact_obj(out) if out else None


@dataclass
class ReplayFrame:
    index: int
    ts: float
    label: str
    route: str
    jpeg_bytes: bytes
    width: int = 360
    height: int = 800
    tap: dict[str, Any] | None = None
    is_failure_frame: bool = False


class FailureReplayRecorder:
    """Rolling ring buffer that captures UI steps and exports failure replay bundles."""

    def __init__(self, *, max_frames: int = 16, replays_dir: Path | None = None) -> None:
        self.max_frames = max(1, int(max_frames))
        self._frames: deque[ReplayFrame] = deque(maxlen=self.max_frames)
        self.replays_dir = Path(replays_dir) if replays_dir is not None else REPLAYS_DIR
        self._counter = 0
        self._pending_tap: dict[str, Any] | None = None

    def clear(self) -> None:
        self._frames.clear()
        self._counter = 0
        self._pending_tap = None

    def record_tap(self, tap: dict[str, Any]) -> None:
        norm = _normalize_tap(tap)
        if not norm:
            return
        if self._frames and self._frames[-1].tap is None:
            self._frames[-1].tap = norm
            self._pending_tap = None
        else:
            self._pending_tap = norm

    def push_raw_frame(
        self,
        jpeg_bytes: bytes,
        *,
        label: str,
        route: str = "/",
        width: int = 360,
        height: int = 800,
        tap: dict[str, Any] | None = None,
        is_failure_frame: bool = False,
    ) -> ReplayFrame:
        self._counter += 1
        effective_tap = _normalize_tap(tap) if tap is not None else self._pending_tap
        self._pending_tap = None
        frame = ReplayFrame(
            index=self._counter,
            ts=time.time(),
            label=redact_sensitive(label),
            route=redact_sensitive(route or "/"),
            jpeg_bytes=bytes(jpeg_bytes),
            width=max(1, int(width)),
            height=max(1, int(height)),
            tap=effective_tap,
            is_failure_frame=bool(is_failure_frame),
        )
        self._frames.append(frame)
        return frame

    async def capture_step_frame(
        self,
        session: ActiveSession,
        label: str,
        *,
        tap: dict[str, Any] | None = None,
        is_failure_frame: bool = False,
    ) -> ReplayFrame | None:
        route = _extract_route(session)
        vw, vh = 360, 800
        try:
            vp = getattr(session.page, "viewport_size", None)
            if isinstance(vp, dict):
                vw = max(1, int(vp.get("width") or vw))
                vh = max(1, int(vp.get("height") or vh))
        except Exception:  # noqa: BLE001
            pass

        try:
            metrics = await session.cdp.send("Page.getLayoutMetrics")
            vv = metrics.get("cssVisualViewport") or {}
            mw = int(round(float(vv.get("clientWidth") or 0)))
            mh = int(round(float(vv.get("clientHeight") or 0)))
            if mw > 0 and mh > 0:
                vw, vh = mw, mh
        except Exception:  # noqa: BLE001
            pass

        jpeg_bytes: bytes | None = None
        try:
            shot = await session.cdp.send(
                "Page.captureScreenshot",
                {"format": "jpeg", "quality": 76},
            )
            b64 = shot.get("data") if isinstance(shot, dict) else None
            if b64:
                jpeg_bytes = base64.b64decode(b64)
        except Exception:  # noqa: BLE001
            jpeg_bytes = None

        if jpeg_bytes is None and getattr(session, "adb", None) is not None:
            jpeg_bytes, adb_w, adb_h = self._capture_adb_jpeg(session.adb)
            if jpeg_bytes is not None and (vw <= 0 or vh <= 0):
                vw, vh = adb_w, adb_h

        if not jpeg_bytes:
            return None

        return self.push_raw_frame(
            jpeg_bytes,
            label=label,
            route=route,
            width=vw,
            height=vh,
            tap=tap,
            is_failure_frame=is_failure_frame,
        )

    def _capture_adb_jpeg(self, adb: Any) -> tuple[bytes | None, int, int]:
        try:
            dev = adb.pick_ready_device()
            res = adb._run(
                ["exec-out", "screencap", "-p"],
                serial=dev.serial,
                binary=True,
                timeout=10.0,
            )
            if res.returncode != 0 or not res.stdout:
                return None, 360, 800
            with Image.open(io.BytesIO(res.stdout)) as img:
                rgb = img.convert("RGB")
                orig_w, orig_h = rgb.size
                if orig_w > 720:
                    target_h = max(1, int(round(orig_h * (720.0 / orig_w))))
                    rgb = rgb.resize((720, target_h), Image.Resampling.LANCZOS)
                buf = io.BytesIO()
                rgb.save(buf, format="JPEG", quality=76)
                return buf.getvalue(), orig_w, orig_h
        except Exception:  # noqa: BLE001
            return None, 360, 800

    def _allocate_bundle_dir(self, model_id: str, edge_or_step: str) -> tuple[str, Path]:
        self.replays_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        slug = _safe_slug(f"{model_id}-{edge_or_step}")
        base_id = f"{stamp}-{slug}"
        replay_id = base_id
        bundle_dir = self.replays_dir / replay_id
        suffix = 2
        while bundle_dir.exists():
            replay_id = f"{base_id}-{suffix}"
            bundle_dir = self.replays_dir / replay_id
            suffix += 1
        bundle_dir.mkdir(parents=True, exist_ok=True)
        return replay_id, bundle_dir

    def _render_frame_image(self, frame: ReplayFrame) -> Image.Image:
        src_img: Image.Image | None = None
        try:
            with Image.open(io.BytesIO(frame.jpeg_bytes)) as opened:
                src_img = opened.convert("RGB")
        except Exception:  # noqa: BLE001
            src_img = None

        if src_img is None:
            img_h = _DEFAULT_IMG_HEIGHT
            body = Image.new("RGB", (_CANVAS_WIDTH, img_h), (30, 41, 59))
            ph_draw = ImageDraw.Draw(body)
            ph_font = _load_font(14)
            ph_draw.text((24, img_h // 2 - 12), "Frame decode unavailable", fill=(226, 232, 240), font=ph_font)
        else:
            sw, sh = src_img.size
            if sw <= 0 or sh <= 0:
                img_h = _DEFAULT_IMG_HEIGHT
                body = Image.new("RGB", (_CANVAS_WIDTH, img_h), (30, 41, 59))
            else:
                img_h = max(120, int(round(sh * (_CANVAS_WIDTH / float(sw)))))
                body = src_img.resize((_CANVAS_WIDTH, img_h), Image.Resampling.LANCZOS)

        canvas = Image.new("RGBA", (_CANVAS_WIDTH, _HUD_HEIGHT + img_h), (15, 23, 42, 255))
        canvas.paste(body.convert("RGBA"), (0, _HUD_HEIGHT))

        overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)

        hud_bg = (153, 27, 27, 255) if frame.is_failure_frame else (15, 23, 42, 255)
        hud_border = (220, 38, 38, 255) if frame.is_failure_frame else (51, 65, 85, 255)
        draw.rectangle([(0, 0), (_CANVAS_WIDTH, _HUD_HEIGHT - 1)], fill=hud_bg)
        draw.line([(0, _HUD_HEIGHT - 1), (_CANVAS_WIDTH, _HUD_HEIGHT - 1)], fill=hud_border, width=2)

        font_bold = _load_font(12)
        font_small = _load_font(11)
        ts_str = datetime.fromtimestamp(frame.ts).strftime("%H:%M:%S")
        safe_route = _truncate(redact_sensitive(frame.route or "/"), 28)
        safe_label = _truncate(redact_sensitive(frame.label or ""), 44)
        status_tag = "FAIL" if frame.is_failure_frame else "STEP"

        top_line = f"{status_tag} #{frame.index:02d}  {safe_route}"
        draw.text((10, 6), top_line, fill=(248, 250, 252, 255), font=font_bold)
        ts_bbox = draw.textbbox((0, 0), ts_str, font=font_small)
        ts_w = ts_bbox[2] - ts_bbox[0]
        draw.text((_CANVAS_WIDTH - ts_w - 10, 7), ts_str, fill=(226, 232, 240, 230), font=font_small)
        draw.text((10, 25), safe_label, fill=(241, 245, 249, 240), font=font_small)

        if frame.tap:
            self._draw_tap_overlay(draw, frame, img_h, font_small)

        merged = Image.alpha_composite(canvas, overlay).convert("RGB")
        return merged

    def _draw_tap_overlay(
        self,
        draw: ImageDraw.ImageDraw,
        frame: ReplayFrame,
        img_h: int,
        font: ImageFont.ImageFont | ImageFont.FreeTypeFont,
    ) -> None:
        tap = frame.tap or {}
        try:
            x = float(tap["x"])
            y = float(tap["y"])
        except (KeyError, TypeError, ValueError):
            return

        vw = float(tap.get("vw") or frame.width or _CANVAS_WIDTH)
        vh = float(tap.get("vh") or frame.height or img_h)
        if vw <= 0:
            vw = float(_CANVAS_WIDTH)
        if vh <= 0:
            vh = float(img_h)

        scale_x = _CANVAS_WIDTH / vw
        scale_y = img_h / vh
        tx = max(6, min(_CANVAS_WIDTH - 6, int(round(x * scale_x))))
        ty = _HUD_HEIGHT + max(6, min(img_h - 6, int(round(y * scale_y))))

        accent_rgb = (239, 68, 68) if frame.is_failure_frame else (249, 115, 22)
        accent_stroke = (*accent_rgb, 245)
        accent_fill = (*accent_rgb, 56)

        box = tap.get("box")
        if isinstance(box, dict):
            try:
                bx0 = max(0, int(round(float(box["left"]) * scale_x)))
                by0 = _HUD_HEIGHT + max(0, int(round(float(box["top"]) * scale_y)))
                bx1 = min(_CANVAS_WIDTH - 1, int(round((float(box["left"]) + float(box["width"])) * scale_x)))
                by1 = _HUD_HEIGHT + min(img_h - 1, int(round((float(box["top"]) + float(box["height"])) * scale_y)))
                if bx1 > bx0 and by1 > by0:
                    draw.rectangle([(bx0, by0), (bx1, by1)], fill=(*accent_rgb, 28), outline=(*accent_rgb, 190), width=2)
            except (KeyError, TypeError, ValueError):
                pass

        outer_r = 22
        inner_r = 12
        draw.ellipse([(tx - outer_r, ty - outer_r), (tx + outer_r, ty + outer_r)], fill=accent_fill, outline=accent_stroke, width=3)
        draw.ellipse([(tx - inner_r, ty - inner_r), (tx + inner_r, ty + inner_r)], outline=(255, 255, 255, 230), width=2)
        draw.line([(tx - outer_r - 6, ty), (tx + outer_r + 6, ty)], fill=accent_stroke, width=2)
        draw.line([(tx, ty - outer_r - 6), (tx, ty + outer_r + 6)], fill=accent_stroke, width=2)
        draw.ellipse([(tx - 3, ty - 3), (tx + 3, ty + 3)], fill=accent_stroke)

        role = str(tap.get("role") or "").strip()
        name = str(tap.get("name") or "").strip()
        if role or name:
            pill_raw = f"{role}('{name}')" if role else f"'{name}'"
            pill_text = _truncate(redact_sensitive(pill_raw), 42)
            tb = draw.textbbox((0, 0), pill_text, font=font)
            tw = tb[2] - tb[0]
            th = tb[3] - tb[1]
            pad_x, pad_y = 7, 4
            pw = tw + pad_x * 2
            ph = th + pad_y * 2
            px = max(6, min(_CANVAS_WIDTH - pw - 6, tx - pw // 2))
            py = ty + outer_r + 8
            if py + ph > _HUD_HEIGHT + img_h - 6:
                py = max(_HUD_HEIGHT + 6, ty - outer_r - ph - 8)
            pill_bg = (153, 27, 27, 235) if frame.is_failure_frame else (15, 23, 42, 235)
            draw.rounded_rectangle([(px, py), (px + pw, py + ph)], radius=6, fill=pill_bg, outline=accent_stroke, width=1)
            draw.text((px + pad_x, py + pad_y - 1), pill_text, fill=(248, 250, 252, 255), font=font)

    def _render_placeholder_frame(self, model_id: str, edge_or_step: str, error_detail: str) -> Image.Image:
        img_h = 360
        canvas = Image.new("RGB", (_CANVAS_WIDTH, _HUD_HEIGHT + img_h), (15, 23, 42))
        draw = ImageDraw.Draw(canvas)
        font_bold = _load_font(13)
        font_small = _load_font(11)

        draw.rectangle([(0, 0), (_CANVAS_WIDTH, _HUD_HEIGHT - 1)], fill=(153, 27, 27))
        draw.line([(0, _HUD_HEIGHT - 1), (_CANVAS_WIDTH, _HUD_HEIGHT - 1)], fill=(220, 38, 38), width=2)
        draw.text((10, 7), "NO FRAMES CAPTURED", fill=(248, 250, 252), font=font_bold)
        draw.text((10, 26), _truncate(redact_sensitive(f"{model_id} / {edge_or_step}"), 44), fill=(241, 245, 249), font=font_small)

        draw.text((18, _HUD_HEIGHT + 28), "Diagnostic placeholder frame", fill=(226, 232, 240), font=font_bold)
        safe_err = _truncate(redact_sensitive(error_detail or "No screenshots available in ring buffer."), 160)
        y = _HUD_HEIGHT + 58
        for i in range(0, len(safe_err), 38):
            draw.text((18, y), safe_err[i : i + 38], fill=(148, 163, 184), font=font_small)
            y += 18
        return canvas

    def _collect_telemetry(self, session: ActiveSession | None) -> dict[str, list[Any]]:
        empty: dict[str, list[Any]] = {
            "console_errors": [],
            "page_errors": [],
            "network_failures": [],
            "privacy_leaks": [],
        }
        if session is None:
            return empty
        collector = getattr(session, "telemetry", None)
        if collector is None:
            return empty
        return {
            "console_errors": _redact_obj(list(getattr(collector, "console_errors", [])[-_MAX_TELEMETRY_ITEMS:])),
            "page_errors": _redact_obj(list(getattr(collector, "page_errors", [])[-_MAX_TELEMETRY_ITEMS:])),
            "network_failures": _redact_obj(list(getattr(collector, "network_failures", [])[-_MAX_TELEMETRY_ITEMS:])),
            "privacy_leaks": _redact_obj(list(getattr(collector, "privacy_leaks", [])[-_MAX_TELEMETRY_ITEMS:])),
        }

    def _build_viewer_html(self, metadata: dict[str, Any]) -> str:
        replay_id = html.escape(str(metadata.get("replayId", "")), quote=True)
        model_id = html.escape(str(metadata.get("modelId", "")), quote=True)
        edge_or_step = html.escape(str(metadata.get("edgeOrStep", "")), quote=True)
        route = html.escape(str(metadata.get("route", "/")), quote=True)
        created_at = html.escape(str(metadata.get("createdAt", "")), quote=True)
        error_detail = html.escape(str(metadata.get("errorDetail", "") or "(none)"), quote=True)
        failed_query_str = html.escape(
            json.dumps(metadata.get("failedQuery"), ensure_ascii=False, indent=2)
            if metadata.get("failedQuery") is not None
            else "null",
            quote=True,
        )

        frames_meta = metadata.get("frames") or []
        frame_count = len(frames_meta)
        initial_frame_file = html.escape(
            str(frames_meta[-1]["file"]) if frames_meta else "replay.gif",
            quote=True,
        )
        max_idx = max(0, frame_count - 1)

        ax_rows: list[str] = []
        for entry in metadata.get("axSnapshot") or []:
            if not isinstance(entry, dict):
                continue
            r = html.escape(str(entry.get("role", "")), quote=True)
            nm = html.escape(str(entry.get("name", "")), quote=True)
            st = html.escape(json.dumps(entry.get("states") or {}, ensure_ascii=False), quote=True)
            within = entry.get("within")
            if isinstance(within, dict):
                w_text = f"{within.get('role', '')}('{within.get('name', '')}')"
            else:
                w_text = ""
            wh = html.escape(w_text, quote=True)
            sz = entry.get("size")
            sz_text = html.escape(f"{sz[0]}x{sz[1]}" if isinstance(sz, list) and len(sz) == 2 else "", quote=True)
            search_blob = html.escape(
                f"{entry.get('role', '')} {entry.get('name', '')} {w_text}".lower(),
                quote=True,
            )
            ax_rows.append(
                f'<tr data-search="{search_blob}">'
                f'<td><span class="role-pill">{r}</span></td>'
                f"<td>{nm}</td>"
                f"<td>{wh}</td>"
                f"<td><code>{st}</code></td>"
                f"<td>{sz_text}</td>"
                f"</tr>"
            )
        ax_tbody = "\n".join(ax_rows) if ax_rows else '<tr><td colspan="5" class="muted">No AXTree snapshot captured.</td></tr>'

        tel = metadata.get("telemetry") or {}
        tel_summary_items = []
        for key, label in (
            ("page_errors", "Page Errors"),
            ("console_errors", "Console Errors"),
            ("network_failures", "Network Failures"),
            ("privacy_leaks", "Privacy Leaks"),
        ):
            items = tel.get(key) or []
            tel_summary_items.append(
                f'<div class="stat"><span class="stat-label">{html.escape(label, quote=True)}</span>'
                f'<span class="stat-val">{len(items)}</span></div>'
            )
        tel_stats_html = "".join(tel_summary_items)
        tel_json_escaped = html.escape(json.dumps(tel, ensure_ascii=False, indent=2), quote=True)

        findings = metadata.get("findings") or []
        findings_rows: list[str] = []
        for f in findings:
            if not isinstance(f, dict):
                continue
            sev = html.escape(str(f.get("severity", "INFO")), quote=True)
            fid = html.escape(str(f.get("id", "")), quote=True)
            ftitle = html.escape(str(f.get("title", "")), quote=True)
            fdetail = html.escape(str(f.get("detail", "")), quote=True)
            findings_rows.append(
                f'<li><span class="badge sev-{sev.lower()}">{sev}</span> '
                f"<strong>{fid}</strong> {ftitle}"
                f'<div class="muted small">{fdetail}</div></li>'
            )
        findings_html = (
            f'<ul class="findings">{"".join(findings_rows)}</ul>'
            if findings_rows
            else '<p class="muted">No findings attached.</p>'
        )

        frames_js_json = _escape_script_json(frames_meta)

        return f"""<!DOCTYPE html>
<html lang="ko">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Failure Replay | {replay_id}</title>
  <style>
    :root {{
      color-scheme: light dark;
      --bg: #0f172a;
      --surface: #1e293b;
      --surface-2: #0b1220;
      --border: #334155;
      --text: #f1f5f9;
      --muted: #94a3b8;
      --accent: #f97316;
      --danger: #dc2626;
      --danger-soft: rgba(220, 38, 38, 0.16);
      --pill-bg: rgba(148, 163, 184, 0.16);
    }}
    @media (prefers-color-scheme: light) {{
      :root {{
        --bg: #f8fafc;
        --surface: #ffffff;
        --surface-2: #f1f5f9;
        --border: #cbd5e1;
        --text: #0f172a;
        --muted: #475569;
        --accent: #ea580c;
        --danger: #b91c1c;
        --danger-soft: rgba(185, 28, 28, 0.1);
        --pill-bg: #e2e8f0;
      }}
    }}
    @supports (color: light-dark(white, black)) {{
      :root {{
        --bg: light-dark(#f8fafc, #0f172a);
        --surface: light-dark(#ffffff, #1e293b);
        --surface-2: light-dark(#f1f5f9, #0b1220);
        --border: light-dark(#cbd5e1, #334155);
        --text: light-dark(#0f172a, #f1f5f9);
        --muted: light-dark(#475569, #94a3b8);
        --accent: light-dark(#ea580c, #f97316);
        --danger: light-dark(#b91c1c, #ef4444);
        --danger-soft: light-dark(rgba(185, 28, 28, 0.1), rgba(220, 38, 38, 0.18));
        --pill-bg: light-dark(#e2e8f0, rgba(148, 163, 184, 0.16));
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 20px;
      font-family: "Malgun Gothic", -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
    }}
    .wrap {{ max-width: 1200px; margin: 0 auto; display: flex; flex-direction: column; gap: 16px; }}
    header {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-left: 4px solid var(--danger);
      border-radius: 10px;
      padding: 14px 18px;
    }}
    h1 {{ margin: 0 0 6px 0; font-size: 18px; }}
    .meta {{ color: var(--muted); font-size: 13px; display: flex; flex-wrap: wrap; gap: 12px; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(340px, 1fr)); gap: 16px; align-items: start; }}
    .card {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px;
    }}
    .card h2 {{ margin: 0 0 10px 0; font-size: 14px; text-transform: uppercase; letter-spacing: 0.04em; color: var(--muted); }}
    .media-frame {{
      width: 100%;
      max-width: 360px;
      display: block;
      margin: 0 auto;
      border-radius: 8px;
      border: 1px solid var(--border);
      background: var(--surface-2);
    }}
    .scrubber {{ margin-top: 12px; display: flex; flex-direction: column; gap: 8px; }}
    .scrubber-controls {{ display: flex; align-items: center; gap: 8px; }}
    .scrubber-controls input[type="range"] {{ flex: 1; accent-color: var(--accent); }}
    button {{
      border: 1px solid var(--border);
      background: var(--surface-2);
      color: var(--text);
      padding: 4px 10px;
      border-radius: 6px;
      cursor: pointer;
      font-size: 12px;
    }}
    button:hover {{ border-color: var(--accent); }}
    .frame-caption {{
      font-size: 12px;
      color: var(--muted);
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 6px 8px;
      word-break: break-word;
    }}
    .frame-caption.is-fail {{
      border-color: var(--danger);
      background: var(--danger-soft);
      color: var(--text);
    }}
    pre {{
      margin: 0;
      padding: 10px;
      background: var(--surface-2);
      border: 1px solid var(--border);
      border-radius: 6px;
      overflow-x: auto;
      font-size: 12px;
      white-space: pre-wrap;
      word-break: break-word;
    }}
    .stats {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(120px, 1fr)); gap: 8px; margin-bottom: 10px; }}
    .stat {{ background: var(--surface-2); border: 1px solid var(--border); border-radius: 6px; padding: 8px 10px; }}
    .stat-label {{ display: block; font-size: 11px; color: var(--muted); }}
    .stat-val {{ font-size: 18px; font-weight: 700; }}
    .search-input {{
      width: 100%;
      padding: 7px 10px;
      border: 1px solid var(--border);
      border-radius: 6px;
      background: var(--surface-2);
      color: var(--text);
      margin-bottom: 10px;
      font-size: 13px;
    }}
    .table-wrap {{ max-height: 360px; overflow: auto; border: 1px solid var(--border); border-radius: 6px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12px; }}
    th, td {{ text-align: left; padding: 6px 8px; border-bottom: 1px solid var(--border); vertical-align: top; }}
    th {{ position: sticky; top: 0; background: var(--surface-2); color: var(--muted); }}
    .role-pill {{
      display: inline-block;
      padding: 1px 6px;
      border-radius: 999px;
      background: var(--pill-bg);
      font-size: 11px;
      font-weight: 600;
    }}
    .findings {{ margin: 0; padding-left: 18px; display: flex; flex-direction: column; gap: 6px; font-size: 13px; }}
    .badge {{
      display: inline-block;
      padding: 1px 6px;
      border-radius: 4px;
      font-size: 11px;
      font-weight: 700;
      background: var(--pill-bg);
    }}
    .sev-critical, .sev-high {{ background: var(--danger); color: #ffffff; }}
    .muted {{ color: var(--muted); }}
    .small {{ font-size: 12px; }}
    .stack {{ display: flex; flex-direction: column; gap: 16px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <header>
      <h1>Failure Replay: {model_id} / {edge_or_step}</h1>
      <div class="meta">
        <span>ID: <code>{replay_id}</code></span>
        <span>Route: <code>{route}</code></span>
        <span>Created: {created_at}</span>
        <span>Frames: {frame_count}</span>
      </div>
    </header>

    <div class="grid">
      <section class="card">
        <h2>Animated Replay (GIF)</h2>
        <img class="media-frame" src="replay.gif" alt="Failure replay animation" />
      </section>

      <section class="card">
        <h2>Frame Scrubber</h2>
        <img id="scrub-img" class="media-frame" src="{initial_frame_file}" alt="Selected replay frame" />
        <div class="scrubber">
          <div class="scrubber-controls">
            <button type="button" id="btn-prev">Prev</button>
            <input type="range" id="frame-range" min="0" max="{max_idx}" value="{max_idx}" step="1" aria-label="Frame scrubber" />
            <button type="button" id="btn-next">Next</button>
          </div>
          <div id="frame-caption" class="frame-caption">Loading frame info...</div>
        </div>
      </section>
    </div>

    <div class="grid">
      <section class="card stack">
        <div>
          <h2>Error Detail</h2>
          <pre>{error_detail}</pre>
        </div>
        <div>
          <h2>Failed Query (JSON)</h2>
          <pre>{failed_query_str}</pre>
        </div>
      </section>

      <section class="card stack">
        <div>
          <h2>Telemetry Summary</h2>
          <div class="stats">{tel_stats_html}</div>
          <details>
            <summary class="muted small">Show raw telemetry JSON</summary>
            <pre>{tel_json_escaped}</pre>
          </details>
        </div>
        <div>
          <h2>Findings</h2>
          {findings_html}
        </div>
      </section>
    </div>

    <section class="card">
      <h2>AXTree Snapshot ({len(ax_rows)} entries)</h2>
      <input type="search" id="ax-filter" class="search-input" placeholder="Filter by role, name, or within landmark..." aria-label="Filter AXTree snapshot" />
      <div class="table-wrap">
        <table>
          <thead>
            <tr>
              <th>Role</th>
              <th>Name</th>
              <th>Within</th>
              <th>States</th>
              <th>Size</th>
            </tr>
          </thead>
          <tbody id="ax-tbody">
            {ax_tbody}
          </tbody>
        </table>
      </div>
    </section>
  </div>

  <script>
    const FRAMES = {frames_js_json};
    const rangeEl = document.getElementById("frame-range");
    const imgEl = document.getElementById("scrub-img");
    const capEl = document.getElementById("frame-caption");
    const prevBtn = document.getElementById("btn-prev");
    const nextBtn = document.getElementById("btn-next");

    function showFrame(pos) {{
      if (!FRAMES.length) {{
        capEl.textContent = "No frames available.";
        return;
      }}
      const idx = Math.max(0, Math.min(FRAMES.length - 1, Number(pos) || 0));
      rangeEl.value = String(idx);
      const f = FRAMES[idx];
      imgEl.src = f.file;
      const tag = f.isFailureFrame ? "[FAIL]" : "[STEP]";
      const ts = f.ts ? new Date(f.ts * 1000).toLocaleTimeString() : "";
      capEl.textContent = tag + " #" + f.index + " | " + (f.route || "/") + " | " + (f.label || "") + (ts ? " | " + ts : "");
      capEl.classList.toggle("is-fail", Boolean(f.isFailureFrame));
    }}

    if (rangeEl) {{
      rangeEl.addEventListener("input", (e) => showFrame(e.target.value));
    }}
    if (prevBtn) {{
      prevBtn.addEventListener("click", () => showFrame(Number(rangeEl.value) - 1));
    }}
    if (nextBtn) {{
      nextBtn.addEventListener("click", () => showFrame(Number(rangeEl.value) + 1));
    }}
    showFrame(FRAMES.length - 1);

    const filterEl = document.getElementById("ax-filter");
    const tbodyEl = document.getElementById("ax-tbody");
    if (filterEl && tbodyEl) {{
      filterEl.addEventListener("input", () => {{
        const q = filterEl.value.trim().toLowerCase();
        const rows = tbodyEl.querySelectorAll("tr[data-search]");
        for (const row of rows) {{
          const hay = row.getAttribute("data-search") || "";
          row.style.display = !q || hay.includes(q) ? "" : "none";
        }}
      }});
    }}
  </script>
</body>
</html>
"""

    async def save_failure_bundle(
        self,
        session: ActiveSession | None,
        *,
        model_id: str,
        edge_or_step: str,
        failed_query: dict[str, Any] | None = None,
        error_detail: str = "",
        findings: list[Finding] | None = None,
        ax_snapshot: list[dict[str, Any]] | None = None,
        capture_post_frame: bool = True,
    ) -> dict[str, Any]:
        if session is not None and capture_post_frame:
            await self.capture_step_frame(
                session,
                f"[FAIL] {edge_or_step}",
                is_failure_frame=True,
            )

        resolved_ax: list[dict[str, Any]] = []
        if ax_snapshot is not None:
            resolved_ax = list(ax_snapshot)
        elif session is not None:
            try:
                from .ax_engine import PureAXEngine

                resolved_ax = await PureAXEngine(session.cdp).dump_pretty(interactive_only=False)
            except Exception:  # noqa: BLE001
                resolved_ax = []

        replay_id, bundle_dir = self._allocate_bundle_dir(model_id, edge_or_step)
        frames_dir = bundle_dir / "frames"
        frames_dir.mkdir(parents=True, exist_ok=True)

        buffered = list(self._frames)
        rendered_images: list[Image.Image] = []
        frame_entries: list[dict[str, Any]] = []

        if buffered:
            for i, frame in enumerate(buffered):
                img = self._render_frame_image(frame)
                file_name = f"frame-{i:02d}.png"
                img.save(frames_dir / file_name, format="PNG")
                rendered_images.append(img)
                frame_entries.append(
                    {
                        "index": frame.index,
                        "file": f"frames/{file_name}",
                        "label": redact_sensitive(frame.label),
                        "route": redact_sensitive(frame.route),
                        "isFailureFrame": bool(frame.is_failure_frame),
                        "ts": round(float(frame.ts), 3),
                    }
                )
        else:
            ph = self._render_placeholder_frame(model_id, edge_or_step, error_detail)
            file_name = "frame-00.png"
            ph.save(frames_dir / file_name, format="PNG")
            rendered_images.append(ph)
            frame_entries.append(
                {
                    "index": 0,
                    "file": f"frames/{file_name}",
                    "label": redact_sensitive(f"[FAIL] {edge_or_step}"),
                    "route": _extract_route(session),
                    "isFailureFrame": True,
                    "ts": round(time.time(), 3),
                }
            )

        # Normalize dimensions across all frames before assembling GIF
        target_w = max(im.width for im in rendered_images)
        target_h = max(im.height for im in rendered_images)
        gif_frames: list[Image.Image] = []
        for im in rendered_images:
            if im.size != (target_w, target_h):
                pad = Image.new("RGB", (target_w, target_h), (15, 23, 42))
                pad.paste(im, ((target_w - im.width) // 2, 0))
                gif_frames.append(pad)
            else:
                gif_frames.append(im)

        durations = (
            [_FINAL_FRAME_DURATION_MS]
            if len(gif_frames) == 1
            else [_FRAME_DURATION_MS] * (len(gif_frames) - 1) + [_FINAL_FRAME_DURATION_MS]
        )
        gif_path = bundle_dir / "replay.gif"
        gif_frames[0].save(
            gif_path,
            format="GIF",
            save_all=True,
            append_images=gif_frames[1:],
            duration=durations,
            loop=0,
            optimize=True,
        )

        safe_findings: list[dict[str, Any]] = []
        for f in findings or []:
            if hasattr(f, "to_safe_dict"):
                safe_findings.append(f.to_safe_dict())
            else:
                safe_findings.append(_redact_obj(f))

        route = frame_entries[-1]["route"] if frame_entries else _extract_route(session)
        created_at = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")

        raw_metadata: dict[str, Any] = {
            "replayId": replay_id,
            "createdAt": created_at,
            "modelId": model_id,
            "edgeOrStep": edge_or_step,
            "route": route,
            "failedQuery": failed_query,
            "errorDetail": error_detail,
            "frameCount": len(frame_entries),
            "frames": frame_entries,
            "gifRelPath": f"replays/{replay_id}/replay.gif",
            "htmlRelPath": f"replays/{replay_id}/index.html",
            "gifUrl": f"/replays/{replay_id}/replay.gif",
            "htmlUrl": f"/replays/{replay_id}/index.html",
            "axSnapshot": resolved_ax[:_MAX_AX_SNAPSHOT],
            "telemetry": self._collect_telemetry(session),
            "findings": safe_findings,
        }
        metadata: dict[str, Any] = _redact_obj(raw_metadata)

        (bundle_dir / "metadata.json").write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (bundle_dir / "index.html").write_text(
            self._build_viewer_html(metadata),
            encoding="utf-8",
        )
        return metadata


def list_recent_replays(limit: int = 20, replays_dir: Path | None = None) -> list[dict[str, Any]]:
    target_dir = Path(replays_dir) if replays_dir is not None else REPLAYS_DIR
    if not target_dir.is_dir() or limit <= 0:
        return []

    items: list[tuple[str, str, dict[str, Any]]] = []
    for child in target_dir.iterdir():
        if not child.is_dir():
            continue
        meta_path = child / "metadata.json"
        if not meta_path.is_file():
            continue
        try:
            data = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(data, dict):
            continue
        safe_data = _redact_obj(data)
        sort_created = str(safe_data.get("createdAt") or "")
        items.append((sort_created, child.name, safe_data))

    items.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [entry for _, _, entry in items[:limit]]
