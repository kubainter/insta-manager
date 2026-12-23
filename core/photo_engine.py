from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Union

import cv2
import numpy as np
from PIL import Image, ImageOps

from core.color_profile import srgb_icc_bytes, to_srgb


# Operator calibration 2026-12: clip >= 3.5 visibly degrades tabletop photos
# (banding/halo); 3.0 is the hard ceiling for every emission path.
AUTO_PLAN_CLAHE_CAP = 3.0

# Decompression-bomb ceiling: masters are full-res by design, but anything
# past 100 MP is hostile input, not a phone photo.
MAX_MASTER_PIXELS = 100_000_000


@dataclass
class PhotoConfig:
    clahe_clip: float = 2.5
    clahe_grid: Tuple[int, int] = (8, 8)
    sharpen_amount: float = 1.3
    sharpen_radius: int = 2


def safe_cv2_read(file_path: Union[str, Path]) -> np.ndarray:
    """
    Safely reads an image file supporting Unicode and Windows NTFS paths
    with Polish diacritics where cv2.imread fails.
    """
    path = Path(file_path)
    if not path.exists():
        raise FileNotFoundError(f"Image not found: {path}")

    # Read bytes and decode
    data = path.read_bytes()
    img_array = np.frombuffer(data, dtype=np.uint8)
    img = cv2.imdecode(img_array, cv2.IMREAD_COLOR)
    if img is None:
        raise ValueError(f"Could not decode image from {path}")
    return img


def load_pil_rgb_bounded(file_path: Union[str, Path], max_dim: int = 3000) -> Image.Image:
    """
    Opens an image with bounded memory: JPEG draft-decode + bounded
    thumbnail keep even 50 MP masters off the RAM ceiling, EXIF
    orientation is baked into the pixels, and ICC is converted to sRGB.

    Containment is re-proven inline (normalize + prefix guard at the sink)
    because callers include DB-driven renderer paths, not only
    endpoint-validated ones.
    """
    import os as _os

    from core.media_validator import allowed_media_roots

    norm = _os.path.normpath(str(file_path))
    if not _os.path.isabs(norm):
        norm = _os.path.normpath(_os.path.join(str(Path.cwd()), norm))
    roots = tuple(_os.path.normpath(str(r)) + _os.sep for r in allowed_media_roots())
    if not norm.startswith(roots):
        raise ValueError(f"Image path escapes media roots: {file_path}")
    if not _os.path.isfile(norm):
        raise FileNotFoundError(f"Image not found: {file_path}")
    with Image.open(norm) as img:
        w, h = img.size
        if w * h > MAX_MASTER_PIXELS:
            raise ValueError(f"Image too large ({w}x{h}); ceiling is {MAX_MASTER_PIXELS} pixels")
        if max(w, h) > max_dim:
            try:
                img.draft("RGB", (max_dim, max_dim))
            except Exception:
                pass
            img.thumbnail((max_dim, max_dim), Image.LANCZOS)
        img = ImageOps.exif_transpose(img)
        img = to_srgb(img)
        return img.convert("RGB")


def safe_cv2_read_bounded(file_path: Union[str, Path], max_dim: int = 3000) -> np.ndarray:
    """Bounded BGR decode for the full-res master — replaces in-place
    downscaling so uploads stay byte-lossless."""
    rgb = load_pil_rgb_bounded(file_path, max_dim=max_dim)
    return cv2.cvtColor(np.array(rgb), cv2.COLOR_RGB2BGR)


def save_image_srgb(file_path: Union[str, Path], image_bgr: np.ndarray, quality: int = 95) -> Path:
    """Writes BGR pixels as a tagged sRGB JPEG/PNG/WebP — the single lossy
    step at export/publish time."""
    path = Path(file_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    rgb = cv2.cvtColor(image_bgr, cv2.COLOR_BGR2RGB)
    pil = Image.fromarray(rgb)
    icc = srgb_icc_bytes()
    kwargs = {"icc_profile": icc} if icc else {}
    ext = (path.suffix or ".jpg").lower()
    if ext in (".jpg", ".jpeg"):
        pil.save(path, format="JPEG", quality=quality, **kwargs)
    elif ext == ".png":
        pil.save(path, format="PNG", optimize=True, **kwargs)
    else:
        pil.save(path, format="WEBP", quality=quality, **kwargs)
    return path


def safe_cv2_write(file_path: Union[str, Path], image: np.ndarray, quality: int = 95) -> Path:
    """
    Safely writes an image supporting Unicode/NTFS paths with Polish diacritics.
    Uses cv2.imencode then writes byte stream.
    """
    path = Path(file_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ext = path.suffix.lower() if path.suffix else ".jpg"

    if ext in (".jpg", ".jpeg"):
        encode_param = [int(cv2.IMWRITE_JPEG_QUALITY), quality]
    elif ext == ".png":
        encode_param = [int(cv2.IMWRITE_PNG_COMPRESSION), 4]
    else:
        encode_param = []

    success, buffer = cv2.imencode(ext, image, encode_param)
    if not success:
        raise RuntimeError(f"Could not encode image for {path}")

    path.write_bytes(buffer.tobytes())
    return path


class PhotoEngine:
    """
    Professional tabletop photography processing pipeline.
    Applies CLAHE on Lab-L*, smart-crop with Canny + morphology,
    unsharp masking, and ultra-fast UI proxy generation.
    """

    def __init__(self, config: Optional[PhotoConfig] = None):
        self.config = config or PhotoConfig()

    def apply_clahe(self, image: np.ndarray, clip_limit: Optional[float] = None) -> np.ndarray:
        """
        Applies CLAHE (Contrast Limited Adaptive Histogram Equalization)
        exclusively on the Lightness (L*) channel in Lab color space.
        Reveals card text, board textures and linen-finish tokens without color distortion.
        """
        clip = clip_limit if clip_limit is not None else self.config.clahe_clip
        lab = cv2.cvtColor(image, cv2.COLOR_BGR2Lab)
        l_channel, a_channel, b_channel = cv2.split(lab)

        clahe = cv2.createCLAHE(clipLimit=clip, tileGridSize=self.config.clahe_grid)
        enhanced_l = clahe.apply(l_channel)

        merged = cv2.merge([enhanced_l, a_channel, b_channel])
        return cv2.cvtColor(merged, cv2.COLOR_Lab2BGR)

    def denoise(self, image: np.ndarray, strength: Optional[int] = None) -> np.ndarray:
        """
        Fast Non-Local Means color denoising for sensor noise on dim tabletop
        shots. strength 0 = pass-through; 1-10 maps conservatively onto the
        OpenCV `h` range so component details aren't smeared.
        """
        s = int(strength if strength is not None else 0)
        if s <= 0:
            return image
        h = float(min(30, 2 + s))  # strength 1..10 -> h 3..12
        return cv2.fastNlMeansDenoisingColored(image, None, h, h, 7, 21)

    def adjust_color(
        self,
        image: np.ndarray,
        wb_shift: Optional[float] = None,
        clahe_clip: Optional[float] = None,
        apply_clahe: bool = True,
    ) -> np.ndarray:
        """
        Single BGR->Lab->BGR pass combining white-balance shift and CLAHE.

        wb_shift -30..+30 is added to the a/b chroma channels (negative =
        cooler, positive = warmer — a stylistic approximation, not a true
        Kelvin correction). CLAHE runs on L* only when apply_clahe and
        clip_limit > 1.0.
        """
        shift = int(wb_shift or 0)
        clip = clahe_clip if clahe_clip is not None else self.config.clahe_clip
        want_clahe = apply_clahe and clip > 1.0
        if shift == 0 and not want_clahe:
            return image
        lab = cv2.cvtColor(image, cv2.COLOR_BGR2Lab)
        l_channel, a_channel, b_channel = cv2.split(lab)
        if shift:
            a_channel = cv2.add(a_channel, shift)
            b_channel = cv2.add(b_channel, shift)
        if want_clahe:
            clahe = cv2.createCLAHE(clipLimit=clip, tileGridSize=self.config.clahe_grid)
            l_channel = clahe.apply(l_channel)
        return cv2.cvtColor(cv2.merge([l_channel, a_channel, b_channel]), cv2.COLOR_Lab2BGR)

    def sharpen(self, image: np.ndarray, amount: Optional[float] = None) -> np.ndarray:
        """Unsharp Mask — enhances crisp edge contrast of components."""
        amt = amount if amount is not None else self.config.sharpen_amount
        blurred = cv2.GaussianBlur(image, (0, 0), self.config.sharpen_radius)
        return cv2.addWeighted(image, 1.0 + amt, blurred, -amt, 0)

    def smart_crop_box(self, image: np.ndarray, target_ratio: Tuple[float, float]) -> Tuple[int, int, int, int]:
        """
        Computes the smart-crop rectangle as a pixel box (x1, y1, x2, y2)
        without cropping — shared by smart_crop and auto_plan so the UI can
        pre-fill the cropper with the auto-framed box.
        """
        h, w = image.shape[:2]
        target_w_ratio, target_h_ratio = target_ratio
        target_aspect = target_w_ratio / target_h_ratio

        # Determine dimensions that fit within original image
        if (w / h) > target_aspect:
            # Image is wider than needed -> crop width
            new_h = h
            new_w = int(round(h * target_aspect))
        else:
            # Image is taller than needed -> crop height
            new_w = w
            new_h = int(round(w / target_aspect))

        new_w = min(new_w, w)
        new_h = min(new_h, h)

        # Detect component density
        gray = cv2.cvtColor(image, cv2.COLOR_BGR2GRAY)
        edges = cv2.Canny(gray, 40, 140)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (25, 25))
        density_map = cv2.dilate(edges, kernel, iterations=2)

        contours, _ = cv2.findContours(density_map, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

        if contours:
            # Weighted center of mass from top contours
            top_contours = sorted(contours, key=cv2.contourArea, reverse=True)[:5]
            total_weight = 0.0
            cx_sum = 0.0
            cy_sum = 0.0
            for c in top_contours:
                area = cv2.contourArea(c)
                if area > 100:
                    M = cv2.moments(c)
                    if M["m00"] > 0:
                        cx = M["m10"] / M["m00"]
                        cy = M["m01"] / M["m00"]
                        cx_sum += cx * area
                        cy_sum += cy * area
                        total_weight += area
            if total_weight > 0:
                center_x = int(cx_sum / total_weight)
                center_y = int(cy_sum / total_weight)
            else:
                center_x = w // 2
                center_y = h // 2
        else:
            center_x = w // 2
            center_y = h // 2

        # Bounding box around center_x, center_y
        x1 = max(0, center_x - new_w // 2)
        y1 = max(0, center_y - new_h // 2)

        if x1 + new_w > w:
            x1 = w - new_w
        if y1 + new_h > h:
            y1 = h - new_h

        return (x1, y1, x1 + new_w, y1 + new_h)

    def smart_crop(self, image: np.ndarray, target_ratio: Tuple[float, float]) -> np.ndarray:
        """
        Intelligent cropping: detects component edge density (Canny + morphological dilation)
        and centers the crop frame on the action area.
        Fallback to balanced center crop if no high-contrast features exist.
        """
        x1, y1, x2, y2 = self.smart_crop_box(image, target_ratio)
        return image[y1:y2, x1:x2]

    @staticmethod
    def fit_crop_box_to_aspect(
        box: List[float],
        target_ratio: Tuple[float, float],
        image_shape: Tuple[int, int],
    ) -> List[float]:
        """
        Fits a normalized [ymin, xmin, ymax, xmax] box to the target aspect
        ratio, preserving the box center. Expands the shorter side to reach
        the ratio, then scales down if the result would exceed image bounds.
        Returns normalized [ymin, xmin, ymax, xmax] clamped to 0..1.
        """
        h_px, w_px = image_shape
        target_aspect = target_ratio[0] / target_ratio[1]
        ymin, xmin, ymax, xmax = (float(v) for v in box[:4])

        bw = (xmax - xmin) * w_px
        bh = (ymax - ymin) * h_px
        cx = (xmin + xmax) / 2 * w_px
        cy = (ymin + ymax) / 2 * h_px

        if bw <= 0 or bh <= 0:
            # Degenerate box -> largest centered rect of target aspect
            bw = min(w_px, h_px * target_aspect)
            bh = bw / target_aspect

        if bw / bh < target_aspect:
            bw = bh * target_aspect
        else:
            bh = bw / target_aspect
        scale = min(1.0, w_px / bw, h_px / bh)
        bw *= scale
        bh *= scale

        x1 = min(max(cx - bw / 2, 0), w_px - bw)
        y1 = min(max(cy - bh / 2, 0), h_px - bh)
        return [y1 / h_px, x1 / w_px, (y1 + bh) / h_px, (x1 + bw) / w_px]

    def auto_plan(
        self, image: np.ndarray, target_ratio: Tuple[float, float] = (4, 5)
    ) -> Dict[str, object]:
        """
        Deterministic enhancement plan — same field shape as the Vision LLM's
        ImageEnhancementPlan so the UI consumes one format. Computed on a
        small proxy: Immerkaer noise estimate -> denoise, gray-world -> WB
        shift (heuristic, can misfire on monochromatic scenes), shadow mean
        -> CLAHE, Laplacian blur variance -> sharpen, smart-crop -> box.
        """
        proxy = self.generate_proxy(image, max_dim=512)
        gray = cv2.cvtColor(proxy, cv2.COLOR_BGR2GRAY)
        h, w = gray.shape[:2]

        # Immerkaer fast noise estimate: sigma of the Laplacian-masked image.
        kernel = np.array([[1, -2, 1], [-2, 4, -2], [1, -2, 1]], dtype=np.float64)
        conv = cv2.filter2D(gray.astype(np.float64), -1, kernel)
        sigma = float(np.sqrt(np.pi / 2) * np.abs(conv).sum() / (6 * (w - 2) * (h - 2)))
        if sigma < 1.5:
            denoise_strength = 0
        elif sigma < 3.0:
            denoise_strength = 3
        elif sigma < 6.0:
            denoise_strength = 5
        else:
            denoise_strength = 8

        # Gray-world white balance: how far a/b means sit from neutral 128.
        lab = cv2.cvtColor(proxy, cv2.COLOR_BGR2Lab)
        l_mean = float(lab[..., 0].mean())
        a_mean = float(lab[..., 1].mean())
        b_mean = float(lab[..., 2].mean())
        wb_shift = int(round(((128 - a_mean) + (128 - b_mean)) / 4))
        wb_shift = max(-30, min(30, wb_shift))

        # CLAHE earns its keep when shadows are crushed (dark tabletop shots).
        apply_clahe = l_mean < 110
        clahe_clip = float(round(min(AUTO_PLAN_CLAHE_CAP, max(1.5, 2.0 + (110 - l_mean) / 40)), 1)) if apply_clahe else 1.0

        # Laplacian variance as blur proxy — softer shots get more unsharp.
        blur_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())
        if blur_var < 80:
            unsharp = 1.8
        elif blur_var < 300:
            unsharp = 1.3
        else:
            unsharp = 1.0

        x1, y1, x2, y2 = self.smart_crop_box(proxy, target_ratio)
        box = [y1 / h, x1 / w, y2 / h, x2 / w]

        return {
            "crop_focus": "auto: kadr na centrum gęstości komponentów (Canny)",
            "crop_box_normalized": [round(v, 4) for v in box],
            "apply_clahe": apply_clahe,
            "clahe_clip_limit": clahe_clip,
            "color_temperature_shift": wb_shift,
            "denoise_strength": denoise_strength,
            "unsharp_strength": unsharp,
        }

    def manual_crop(
        self,
        image: np.ndarray,
        target_ratio: Tuple[int, int],
        zoom: float = 1.0,
        center_x: float = 0.5,
        center_y: float = 0.5,
    ) -> np.ndarray:
        """
        User-driven crop: takes the largest rect of target aspect that fits the
        image, shrinks it by zoom (>=1), and centers it on normalized
        (center_x, center_y) in 0..1 image coordinates. Clamped to bounds.
        """
        h, w = image.shape[:2]
        target_w_ratio, target_h_ratio = target_ratio
        target_aspect = target_w_ratio / target_h_ratio

        if (w / h) > target_aspect:
            base_h, base_w = h, int(round(h * target_aspect))
        else:
            base_w, base_h = w, int(round(w / target_aspect))

        zoom = max(1.0, float(zoom))
        cw = min(int(round(base_w / zoom)), w)
        ch = min(int(round(base_h / zoom)), h)

        cx = min(max(float(center_x), 0.0), 1.0) * w
        cy = min(max(float(center_y), 0.0), 1.0) * h
        x1 = min(max(int(round(cx - cw / 2)), 0), w - cw)
        y1 = min(max(int(round(cy - ch / 2)), 0), h - ch)

        return image[y1 : y1 + ch, x1 : x1 + cw]

    def generate_proxy(self, image: np.ndarray, max_dim: int = 900) -> np.ndarray:
        """Ultra-fast proxy generation for responsive UI live previews (<30ms)."""
        h, w = image.shape[:2]
        if max(h, w) <= max_dim:
            return image.copy()
        scale = max_dim / max(h, w)
        new_w = int(w * scale)
        new_h = int(h * scale)
        return cv2.resize(image, (new_w, new_h), interpolation=cv2.INTER_AREA)
