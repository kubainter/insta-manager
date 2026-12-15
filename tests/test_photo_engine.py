import cv2
import numpy as np
import pytest
from core.photo_engine import PhotoEngine, safe_cv2_read, safe_cv2_write


def test_safe_cv2_unicode_ntfs(tmp_path):
    """Verifies image reading and writing on paths containing Polish diacritics."""
    engine = PhotoEngine()
    # Create test image with synthetic board component pattern
    img = np.zeros((400, 400, 3), dtype=np.uint8)
    img[50:150, 50:150] = (0, 215, 255)  # Gold token
    img[200:350, 200:350] = (255, 100, 50)  # Blue card

    polish_folder = tmp_path / "zażółć_gęślą_jaźń"
    polish_folder.mkdir(parents=True, exist_ok=True)
    polish_file = polish_folder / "test_planszówka_łódź.jpg"

    saved_path = safe_cv2_write(polish_file, img)
    assert saved_path.exists()

    loaded = safe_cv2_read(saved_path)
    assert loaded is not None
    assert loaded.shape == (400, 400, 3)


def test_clahe_enhancement():
    engine = PhotoEngine()
    img = np.full((100, 100, 3), 128, dtype=np.uint8)
    img[20:80, 20:80] = 160  # subtle contrast
    enhanced = engine.apply_clahe(img, clip_limit=3.0)
    assert enhanced.shape == img.shape
    # CLAHE should alter luminance distribution
    assert not np.array_equal(img, enhanced)


def test_smart_crop_ratios():
    engine = PhotoEngine()
    # Create 600x400 landscape image
    img = np.zeros((400, 600, 3), dtype=np.uint8)
    # Bright high-edge component in center
    img[100:300, 200:400] = 255

    # Crop 4:5
    crop_4x5 = engine.smart_crop(img, (4, 5))
    ch, cw = crop_4x5.shape[:2]
    assert abs((cw / ch) - (4 / 5)) < 0.05

    # Crop 9:16
    crop_9x16 = engine.smart_crop(img, (9, 16))
    sh, sw = crop_9x16.shape[:2]
    assert abs((sw / sh) - (9 / 16)) < 0.05


def test_proxy_generation():
    engine = PhotoEngine()
    large_img = np.zeros((3000, 2000, 3), dtype=np.uint8)
    proxy = engine.generate_proxy(large_img, max_dim=800)
    assert max(proxy.shape[:2]) == 800


def test_denoise_reduces_noise():
    engine = PhotoEngine()
    rng = np.random.default_rng(42)
    img = np.full((200, 200, 3), 128, dtype=np.uint8)
    noisy = np.clip(
        img.astype(np.int16) + rng.normal(0, 25, img.shape), 0, 255
    ).astype(np.uint8)

    cleaned = engine.denoise(noisy, 6)
    assert cleaned.shape == noisy.shape
    assert float(np.std(cleaned)) < float(np.std(noisy))
    # strength 0 is a pass-through
    assert np.array_equal(engine.denoise(noisy, 0), noisy)


def test_white_balance_shift_lab():
    engine = PhotoEngine()
    img = np.full((100, 100, 3), (110, 110, 110), dtype=np.uint8)  # BGR neutral
    warmer = engine.adjust_color(img, wb_shift=20, apply_clahe=False)
    lab = cv2.cvtColor(warmer, cv2.COLOR_BGR2Lab)
    # +shift pushes the b channel toward yellow (warmer)
    assert float(lab[..., 2].mean()) > 130
    # shift 0 is a pass-through
    assert np.array_equal(engine.adjust_color(img, wb_shift=0, apply_clahe=False), img)
    # apply_clahe=False skips CLAHE even with a high clip
    same = engine.adjust_color(img, wb_shift=0, clahe_clip=4.0, apply_clahe=False)
    assert np.array_equal(same, img)


def test_smart_crop_box_aspect():
    engine = PhotoEngine()
    img = np.zeros((400, 600, 3), dtype=np.uint8)
    img[100:300, 200:400] = 255
    x1, y1, x2, y2 = engine.smart_crop_box(img, (4, 5))
    assert abs(((x2 - x1) / (y2 - y1)) - 0.8) < 0.05
    # Box must equal what smart_crop slices
    cropped = engine.smart_crop(img, (4, 5))
    assert cropped.shape[:2] == (y2 - y1, x2 - x1)


def test_fit_crop_box_to_aspect():
    # Narrow box on a landscape image -> widened to 4:5, center preserved
    box = PhotoEngine.fit_crop_box_to_aspect(
        [0.3, 0.4, 0.7, 0.55], (4, 5), (400, 600)
    )
    ymin, xmin, ymax, xmax = box
    assert abs(((xmax - xmin) * 600) / ((ymax - ymin) * 400) - 0.8) < 0.02
    assert 0.0 <= xmin < xmax <= 1.0
    assert 0.0 <= ymin < ymax <= 1.0
    # Degenerate box -> valid centered rect of target aspect
    box2 = PhotoEngine.fit_crop_box_to_aspect(
        [0.4, 0.4, 0.4, 0.4], (1, 1), (400, 600)
    )
    assert abs(((box2[3] - box2[1]) * 600) / ((box2[2] - box2[0]) * 400) - 1.0) < 0.02


def test_auto_plan_fields_and_ranges():
    engine = PhotoEngine()
    rng = np.random.default_rng(1)
    # Dark, noisy, warm-ish synthetic tabletop shot
    img = np.clip(
        rng.normal(60, 30, (400, 600, 3)) + np.array([0, 0, 40]), 0, 255
    ).astype(np.uint8)
    plan = engine.auto_plan(img, (4, 5))
    assert set(plan.keys()) == {
        "crop_focus", "crop_box_normalized", "apply_clahe",
        "clahe_clip_limit", "color_temperature_shift",
        "denoise_strength", "unsharp_strength",
    }
    assert len(plan["crop_box_normalized"]) == 4
    assert all(0.0 <= v <= 1.0 for v in plan["crop_box_normalized"])
    assert -30 <= plan["color_temperature_shift"] <= 30
    assert 0 <= plan["denoise_strength"] <= 10
    assert 0.0 <= plan["unsharp_strength"] <= 2.5
    # Dark image -> CLAHE engaged with a real clip
    assert plan["apply_clahe"] is True
    assert plan["clahe_clip_limit"] > 1.5
