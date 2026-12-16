"""变更驱动三档视觉感知路由器（静帧跳过 / 纯 AX / 512x512 局部脏区 ROI / 720p 全屏）。"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import io
import json
import time
from typing import Any

import numpy as np
from PIL import Image

from .config import PerceptionConfig
from .protocol import ROIRect, RouteMode, pixel_to_norm


@dataclasses.dataclass
class PreparedObservation:
    """路由后的单回合观测载荷（准备直接喂给云端推理器）。"""

    route: RouteMode
    frame_seq: int
    screen_width: int
    screen_height: int
    frame_hash: str
    changed_ratio: float
    content_digest: str = ""
    image_b64: str | None = None
    image_mime: str = "image/jpeg"
    encoded_width: int = 0
    encoded_height: int = 0
    roi: ROIRect | None = None
    ax_summary: str = ""
    ax_lookup: dict[str, tuple[int, int]] = dataclasses.field(default_factory=dict)
    ax_changed: bool = False
    prep_ms: float = 0.0


def compute_dhash(rgb: np.ndarray) -> str:
    """极速 64-bit 感知差分哈希（<0.3ms），用于静帧去重与卡死检测。"""
    img = Image.fromarray(rgb).convert("L").resize((9, 8), Image.Resampling.BILINEAR)
    arr = np.asarray(img, dtype=np.int16)
    diff = arr[:, 1:] > arr[:, :-1]
    bits = 0
    for b in diff.flatten():
        bits = (bits << 1) | int(bool(b))
    return f"{bits:016x}"


def summarize_ax_tree(
    ax_snapshot: dict[str, Any] | None,
    screen_width: int,
    screen_height: int,
    prev_ax_hash: str | None = None,
    max_elements: int = 40,
) -> tuple[str, dict[str, tuple[int, int]], str, bool]:
    """将 macOS AX 树压缩为极短结构化文本，并构建 ax_id -> 全局 [0,1000] 中心坐标查找表。"""
    if not ax_snapshot:
        return "", {}, "", False

    raw_json = json.dumps(ax_snapshot, sort_keys=True, ensure_ascii=False)
    ax_hash = hashlib.sha1(raw_json.encode("utf-8")).hexdigest()[:12]
    ax_changed = ax_hash != (prev_ax_hash or "")

    app = ax_snapshot.get("app") or ax_snapshot.get("focused_app") or ""
    win = ax_snapshot.get("window") or {}
    win_title = win.get("title", "") if isinstance(win, dict) else str(win)

    lines: list[str] = []
    if app or win_title:
        lines.append(f"APP={app} | WIN={win_title}")

    lookup: dict[str, tuple[int, int]] = {}
    elements = ax_snapshot.get("elements") or []
    for el in elements[:max_elements]:
        if not isinstance(el, dict):
            continue
        eid = str(el.get("id") or "")
        role = str(el.get("role") or "").replace("AX", "")
        title = str(el.get("title") or el.get("label") or el.get("name") or "")[:48]
        val = str(el.get("value") or el.get("placeholder") or "")[:48]
        color = str(el.get("color") or "")
        frame = el.get("frame") or el.get("bounds")
        coord_str = ""
        if isinstance(frame, (list, tuple)) and len(frame) == 4:
            fx, fy, fw, fh = [float(v) for v in frame]
            cx, cy = fx + fw / 2.0, fy + fh / 2.0
            nx, ny = pixel_to_norm(cx, cy, screen_width, screen_height)
            coord_str = f"@({nx},{ny})"
            if eid:
                lookup[eid] = (nx, ny)
        elif el.get("nx") is not None and el.get("ny") is not None:
            nx, ny = int(el["nx"]), int(el["ny"])
            coord_str = f"@({nx},{ny})"
            if eid:
                lookup[eid] = (nx, ny)

        seg = f"[{eid or '-'}] {role}"
        if title:
            seg += f" {title!r}"
        if val and val != title:
            seg += f" val={val!r}"
        if color:
            seg += f" ({color})"
        if coord_str:
            seg += f" {coord_str}"
        if el.get("secure") or role.lower() == "securetextfield":
            seg += " [SECURE]"
        lines.append(seg)

    return "\n".join(lines), lookup, ax_hash, ax_changed


class VisualTransceiver:
    """云端有状态视觉感知与局部 ROI 裁剪器（每个 Session 独立实例）。"""

    def __init__(self, cfg: PerceptionConfig) -> None:
        self.cfg = cfg
        self._prev_rgb: np.ndarray | None = None
        self._prev_hash: str | None = None
        self._prev_ax_hash: str | None = None
        self._screen_w: int = cfg.full_max_width
        self._screen_h: int = cfg.full_max_height

    def reset(self) -> None:
        self._prev_rgb = None
        self._prev_hash = None
        self._prev_ax_hash = None

    def _encode_jpeg_b64(self, img: Image.Image) -> str:
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=self.cfg.jpeg_quality, optimize=False)
        return base64.b64encode(buf.getvalue()).decode("ascii")

    def _detect_dirty_roi(self, curr_rgb: np.ndarray, prev_rgb: np.ndarray) -> tuple[float, ROIRect | None]:
        """向量化 numpy 像素块差分（720p 下 <2ms），返回 (变化比例, 建议 ROI 框)。"""
        if curr_rgb.shape != prev_rgb.shape:
            return 1.0, None
        h, w, _ = curr_rgb.shape
        # 2x 下采样做差分更快（720p -> 360x640，耗时 <0.8ms）
        c_sub = curr_rgb[::2, ::2].astype(np.int16)
        p_sub = prev_rgb[::2, ::2].astype(np.int16)
        mask = np.max(np.abs(c_sub - p_sub), axis=2) > self.cfg.pixel_delta_threshold
        changed = int(mask.sum())
        total = mask.size
        ratio = changed / max(1, total)
        if changed == 0 or ratio < self.cfg.static_diff_threshold:
            return ratio, None

        ys, xs = np.nonzero(mask)
        # 还原到全尺寸并加 72px 上下文 padding（确保按钮旁标签可见）
        pad = 72
        x1 = max(0, int(xs.min()) * 2 - pad)
        y1 = max(0, int(ys.min()) * 2 - pad)
        x2 = min(w, int(xs.max()) * 2 + pad)
        y2 = min(h, int(ys.max()) * 2 + pad)

        # 保证最小 256x256 视口，避免过窄裁掉上下文
        min_side = 256
        if x2 - x1 < min_side:
            cx = (x1 + x2) // 2
            x1 = max(0, cx - min_side // 2)
            x2 = min(w, x1 + min_side)
            x1 = max(0, x2 - min_side)
        if y2 - y1 < min_side:
            cy = (y1 + y2) // 2
            y1 = max(0, cy - min_side // 2)
            y2 = min(h, y1 + min_side)
            y1 = max(0, y2 - min_side)

        area_ratio = ((x2 - x1) * (y2 - y1)) / max(1, w * h)
        if area_ratio <= self.cfg.roi_area_ratio_max:
            return ratio, ROIRect(x1=x1, y1=y1, x2=x2, y2=y2, full_width=w, full_height=h)
        return ratio, None

    def process_frame(
        self,
        frame_bytes: bytes | None,
        frame_seq: int,
        ax_snapshot: dict[str, Any] | None = None,
        screen_width: int | None = None,
        screen_height: int | None = None,
        force_full: bool = False,
        force_route: RouteMode | None = None,
        allow_skip_static: bool = False,
    ) -> PreparedObservation:
        """处理一帧画面与/或 AX 树，产出最优路由的标准化观测。"""
        t0 = time.perf_counter()

        # 纯 AX 路径（客户端未传像素帧，直接走极速 AX 闭环 ~145ms）
        if frame_bytes is None:
            w = screen_width or self._screen_w
            h = screen_height or self._screen_h
            ax_summary, ax_lookup, ax_hash, ax_changed = summarize_ax_tree(
                ax_snapshot, w, h, self._prev_ax_hash
            )
            self._prev_ax_hash = ax_hash or self._prev_ax_hash
            return PreparedObservation(
                route=RouteMode.AX_ONLY,
                frame_seq=frame_seq,
                screen_width=w,
                screen_height=h,
                frame_hash=self._prev_hash or f"ax:{ax_hash}",
                changed_ratio=0.0,
                ax_summary=ax_summary,
                ax_lookup=ax_lookup,
                ax_changed=ax_changed,
                prep_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            )

        # 解码图像并规范到 <= 1280x720
        pil = Image.open(io.BytesIO(frame_bytes)).convert("RGB")
        orig_w, orig_h = pil.size
        logical_w = screen_width or orig_w
        logical_h = screen_height or orig_h
        self._screen_w, self._screen_h = logical_w, logical_h

        if pil.width > self.cfg.full_max_width or pil.height > self.cfg.full_max_height:
            scale = min(self.cfg.full_max_width / pil.width, self.cfg.full_max_height / pil.height)
            new_w = max(32, int(round(pil.width * scale / 16) * 16))
            new_h = max(32, int(round(pil.height * scale / 16) * 16))
            pil = pil.resize((new_w, new_h), Image.Resampling.BILINEAR)

        work_w, work_h = pil.size
        curr_rgb = np.asarray(pil, dtype=np.uint8)
        frame_hash = compute_dhash(curr_rgb)
        content_digest = hashlib.sha1(frame_bytes).hexdigest()[:16]

        ax_summary, ax_lookup, ax_hash, ax_changed = summarize_ax_tree(
            ax_snapshot, logical_w, logical_h, self._prev_ax_hash
        )
        self._prev_ax_hash = ax_hash or self._prev_ax_hash

        # 计算相对上一帧的差分与脏区 ROI
        if self._prev_rgb is None:
            changed_ratio = 1.0
            roi_work: ROIRect | None = None
        else:
            changed_ratio, roi_work = self._detect_dirty_roi(curr_rgb, self._prev_rgb)

        # 决定最终档位（常规冷帧默认走 540p 510tok，显式 force_full 或卡死升级才走 720p 920tok）
        default_full = (
            RouteMode.FULL_720P if self.cfg.default_full_tier == "full_720p" else RouteMode.MEDIUM_540P
        )
        route: RouteMode
        if force_route is not None:
            route = force_route
        elif force_full:
            route = RouteMode.FULL_720P
        elif self._prev_rgb is None:
            route = default_full
        elif allow_skip_static and changed_ratio < self.cfg.static_diff_threshold and not ax_changed:
            route = RouteMode.SKIP_STATIC
        elif (
            self.cfg.ax_fastpath_enabled
            and ax_summary
            and len(ax_lookup) >= 3
            and changed_ratio < 0.025
        ):
            route = RouteMode.AX_ONLY
        elif roi_work is not None:
            route = RouteMode.ROI_512
        else:
            route = default_full

        # 更新参考帧（静帧也保留原参考帧）
        self._prev_rgb = curr_rgb
        self._prev_hash = frame_hash

        image_b64: str | None = None
        enc_w = enc_h = 0
        out_roi: ROIRect | None = None

        def _resize_to_box(img_in: Image.Image, max_w: int, max_h: int) -> Image.Image:
            if img_in.width <= max_w and img_in.height <= max_h:
                return img_in
            scale = min(max_w / img_in.width, max_h / img_in.height)
            rw = max(32, int(round(img_in.width * scale / 32) * 32))
            rh = max(32, int(round(img_in.height * scale / 32) * 32))
            return img_in.resize((rw, rh), Image.Resampling.BILINEAR)

        if route == RouteMode.ROI_512 and roi_work is not None:
            crop = _resize_to_box(
                pil.crop((roi_work.x1, roi_work.y1, roi_work.x2, roi_work.y2)),
                self.cfg.roi_size,
                self.cfg.roi_size,
            )
            enc_w, enc_h = crop.size
            image_b64 = self._encode_jpeg_b64(crop)
            # 将 work 像素系 ROI 等比映射回 logical_w/logical_h（支持 Retina 缩放一致性）
            sx = logical_w / max(1, work_w)
            sy = logical_h / max(1, work_h)
            out_roi = ROIRect(
                x1=int(round(roi_work.x1 * sx)),
                y1=int(round(roi_work.y1 * sy)),
                x2=int(round(roi_work.x2 * sx)),
                y2=int(round(roi_work.y2 * sy)),
                full_width=logical_w,
                full_height=logical_h,
            )
        elif route == RouteMode.MEDIUM_540P:
            med = _resize_to_box(pil, self.cfg.medium_max_width, self.cfg.medium_max_height)
            enc_w, enc_h = med.size
            image_b64 = self._encode_jpeg_b64(med)
        elif route == RouteMode.COARSE_384P:
            coarse = _resize_to_box(pil, self.cfg.coarse_max_width, self.cfg.coarse_max_height)
            enc_w, enc_h = coarse.size
            image_b64 = self._encode_jpeg_b64(coarse)
        elif route in (RouteMode.FULL_720P, RouteMode.SLOW_RECOVERY):
            enc_w, enc_h = work_w, work_h
            image_b64 = self._encode_jpeg_b64(pil)

        return PreparedObservation(
            route=route,
            frame_seq=frame_seq,
            screen_width=logical_w,
            screen_height=logical_h,
            frame_hash=frame_hash,
            changed_ratio=round(changed_ratio, 5),
            content_digest=content_digest,
            image_b64=image_b64,
            encoded_width=enc_w,
            encoded_height=enc_h,
            roi=out_roi,
            ax_summary=ax_summary,
            ax_lookup=ax_lookup,
            ax_changed=ax_changed,
            prep_ms=round((time.perf_counter() - t0) * 1000.0, 2),
        )
