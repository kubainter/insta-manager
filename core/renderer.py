from __future__ import annotations

import math
from pathlib import Path
from typing import List, Optional, Tuple, Union

from PIL import Image, ImageDraw, ImageFilter, ImageFont

from core.models import BoardGame


def create_god_rays(
    width: int,
    height: int,
    ray_count: int = 12,
    angle_offset: float = -0.5,
    glow_color: Tuple[int, int, int] = (255, 215, 0),
    opacity: float = 0.18,
) -> Image.Image:
    """
    Generates atmospheric volumetric god-rays from top-center / corner.
    """
    rays_layer = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(rays_layer)

    origin_x = width // 2
    origin_y = -int(height * 0.1)
    max_len = math.hypot(width, height) * 1.5

    for i in range(ray_count):
        base_angle = (math.pi / (ray_count + 1)) * (i + 1) + angle_offset
        spread = 0.08
        angle1 = base_angle - spread
        angle2 = base_angle + spread

        p1 = (origin_x, origin_y)
        p2 = (origin_x + int(max_len * math.cos(angle1)), origin_y + int(max_len * math.sin(angle1)))
        p3 = (origin_x + int(max_len * math.cos(angle2)), origin_y + int(max_len * math.sin(angle2)))

        alpha = int(255 * opacity * (0.6 + 0.4 * math.sin(i * 1.5)))
        fill_rgba = (*glow_color, alpha)
        draw.polygon([p1, p2, p3], fill=fill_rgba)

    # Soften rays with Gaussian blur
    rays_layer = rays_layer.filter(ImageFilter.GaussianBlur(radius=int(width * 0.04)))
    return rays_layer


def draw_squircle_border(
    draw: ImageDraw.ImageDraw,
    box: Tuple[int, int, int, int],
    radius: int = 40,
    border_width: int = 6,
    border_color: Tuple[int, int, int, int] = (212, 175, 55, 255),
) -> None:
    """Draws rounded rectangle / squircle border."""
    x1, y1, x2, y2 = box
    draw.rounded_rectangle([x1, y1, x2, y2], radius=radius, outline=border_color, width=border_width)


def make_squircle_mask(size: Tuple[int, int], radius: int = 40) -> Image.Image:
    """Generates anti-aliased squircle mask for image clipping."""
    # Render at 2x for antialiasing
    w, h = size
    mask = Image.new("L", (w * 2, h * 2), 0)
    draw = ImageDraw.Draw(mask)
    draw.rounded_rectangle([0, 0, w * 2, h * 2], radius=radius * 2, fill=255)
    return mask.resize((w, h), Image.Resampling.LANCZOS)


class Composer4K:
    """
    4K / HD social media composer producing publication-ready visuals:
    - 4:5 Feed Portrait (1080x1350 / 2160x2700)
    - 9:16 Story / Reel (1080x1920)
    Features squircle containers, golden accents, neon glow, and god-rays.
    """

    def __init__(self, fonts_dir: Path = Path("assets/fonts")):
        self.fonts_dir = fonts_dir

    def _get_font(self, size: int, bold: bool = False) -> ImageFont.ImageFont:
        """Retrieves system or bundled font, fallback to standard default."""
        font_names = ["arialbd.ttf" if bold else "arial.ttf", "segoeui.ttf", "DejaVuSans.ttf"]
        for fn in font_names:
            p = self.fonts_dir / fn
            if p.exists():
                try:
                    return ImageFont.truetype(str(p), size)
                except Exception:
                    pass
            # Try Windows system font
            win_font = Path("C:/Windows/Fonts") / fn
            if win_font.exists():
                try:
                    return ImageFont.truetype(str(win_font), size)
                except Exception:
                    pass

        return ImageFont.load_default()

    def render_spotlight(
        self,
        game: BoardGame,
        hero_image_path: Optional[Union[str, Path]] = None,
        aspect_ratio: Tuple[int, int] = (4, 5),
        high_res: bool = False,
        hook_text: Optional[str] = None,
        crop_zoom: Optional[float] = None,
        crop_cx: Optional[float] = None,
        crop_cy: Optional[float] = None,
    ) -> Image.Image:
        """
        Spotlight 1 Gra:
        - Deep atmospheric dark-carbon background
        - Volumetric golden god-rays
        - Hero component / cover photo inside gold-bordered squircle
        - Floating badge with BGG Rating & Weight
        - High-contrast typography & watermark
        """
        if aspect_ratio == (4, 5):
            w, h = (2160, 2700) if high_res else (1080, 1350)
        elif aspect_ratio == (9, 16):
            w, h = (2160, 3840) if high_res else (1080, 1920)
        elif aspect_ratio == (1, 1):
            w, h = (2160, 2160) if high_res else (1080, 1080)
        else:
            w, h = (1080, 1350)

        # 1. Base dark background with gradient
        canvas = Image.new("RGBA", (w, h), (14, 17, 24, 255))
        draw = ImageDraw.Draw(canvas)

        # Top atmospheric radial glow
        glow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        g_draw = ImageDraw.Draw(glow)
        center_x = w // 2
        g_draw.ellipse(
            [center_x - int(w * 0.7), -int(h * 0.3), center_x + int(w * 0.7), int(h * 0.5)],
            fill=(30, 42, 65, 120),
        )
        glow = glow.filter(ImageFilter.GaussianBlur(radius=int(w * 0.15)))
        canvas = Image.alpha_composite(canvas, glow)

        # 2. Add god-rays
        rays = create_god_rays(w, h, ray_count=9, opacity=0.12)
        canvas = Image.alpha_composite(canvas, rays)

        # 3. Hero image squircle box
        hero_margin_x = int(w * 0.08)
        hero_y1 = int(h * 0.12)
        hero_w = w - 2 * hero_margin_x
        hero_h = int(h * 0.52) if aspect_ratio == (4, 5) else int(h * 0.48)
        hero_box = (hero_margin_x, hero_y1, hero_margin_x + hero_w, hero_y1 + hero_h)

        # Load hero or fallback
        hero_img: Optional[Image.Image] = None
        if hero_image_path and Path(hero_image_path).exists():
            try:
                hero_img = Image.open(str(hero_image_path)).convert("RGB")
            except Exception:
                hero_img = None

        if hero_img is None and game.image_local_path and Path(game.image_local_path).exists():
            try:
                hero_img = Image.open(str(game.image_local_path)).convert("RGB")
            except Exception:
                hero_img = None

        if hero_img is None:
            # Fallback aesthetic placeholder
            hero_img = Image.new("RGB", (hero_w, hero_h), (25, 30, 42))
            ph_draw = ImageDraw.Draw(hero_img)
            ph_draw.text((hero_w // 2 - 80, hero_h // 2 - 20), game.name[:25], fill=(200, 200, 200))

        # Crop & fit hero image — manual cropper coords win over center-crop
        hw, hh = hero_img.size
        hero_aspect = hero_w / hero_h
        if crop_zoom is not None:
            zoom = max(1.0, float(crop_zoom))
            if (hw / hh) > hero_aspect:
                base_h, base_w = hh, int(round(hh * hero_aspect))
            else:
                base_w, base_h = hw, int(round(hw / hero_aspect))
            cw = min(int(round(base_w / zoom)), hw)
            ch = min(int(round(base_h / zoom)), hh)
            px = min(max(float(crop_cx or 0.5), 0.0), 1.0) * hw
            py = min(max(float(crop_cy or 0.5), 0.0), 1.0) * hh
            x1 = min(max(int(round(px - cw / 2)), 0), hw - cw)
            y1 = min(max(int(round(py - ch / 2)), 0), hh - ch)
            hero_cropped = hero_img.crop((x1, y1, x1 + cw, y1 + ch)).resize(
                (hero_w, hero_h), Image.Resampling.LANCZOS
            )
        else:
            scale = max(hero_w / hw, hero_h / hh)
            new_hw, new_hh = int(round(hw * scale)), int(round(hh * scale))
            hero_resized = hero_img.resize((new_hw, new_hh), Image.Resampling.LANCZOS)
            crop_x = (new_hw - hero_w) // 2
            crop_y = (new_hh - hero_h) // 2
            hero_cropped = hero_resized.crop((crop_x, crop_y, crop_x + hero_w, crop_y + hero_h))

        # Mask squircle
        corner_r = int(w * 0.04)
        mask = make_squircle_mask((hero_w, hero_h), radius=corner_r)
        canvas.paste(hero_cropped, (hero_margin_x, hero_y1), mask)

        # Gold border on hero box
        draw = ImageDraw.Draw(canvas)
        draw_squircle_border(
            draw,
            hero_box,
            radius=corner_r,
            border_width=max(4, int(w * 0.005)),
            border_color=(212, 175, 55, 230),
        )

        # 4. Badge: BGG Rating & Weight — skipped for games without BGG stats
        # (e.g. a custom_title render for a game still in transit)
        if game.rating_avg or game.weight:
            badge_y = hero_y1 + hero_h - int(h * 0.035)
            badge_w = int(w * 0.44)
            badge_h = int(h * 0.065)
            badge_x = (w - badge_w) // 2
            badge_box = (badge_x, badge_y, badge_x + badge_w, badge_y + badge_h)

            badge_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            b_draw = ImageDraw.Draw(badge_layer)
            b_draw.rounded_rectangle(badge_box, radius=int(badge_h * 0.5), fill=(18, 22, 32, 240), outline=(212, 175, 55, 255), width=3)

            font_badge = self._get_font(int(h * 0.024), bold=True)
            badge_parts = []
            if game.rating_avg:
                badge_parts.append(f"★ {game.rating_avg:.1f}")
            if game.weight:
                badge_parts.append(f"⚖ {game.weight:.2f}/5")
            badge_text = "  |  ".join(badge_parts)
            b_draw.text((badge_x + int(badge_w * 0.12), badge_y + int(badge_h * 0.22)), badge_text, font=font_badge, fill=(255, 220, 115, 255))
            canvas = Image.alpha_composite(canvas, badge_layer)

        # 5. Game Title & Details
        draw = ImageDraw.Draw(canvas)
        font_title = self._get_font(int(h * 0.045), bold=True)
        font_sub = self._get_font(int(h * 0.024), bold=False)
        font_small = self._get_font(int(h * 0.018), bold=False)

        title_y = hero_y1 + hero_h + int(h * 0.06)
        title_text = game.name
        if len(title_text) > 28:
            title_text = title_text[:26] + "..."

        draw.text((hero_margin_x, title_y), title_text.upper(), font=font_title, fill=(255, 255, 255, 255))

        # Year & Player count & Playtime
        details_parts = []
        if game.year_published:
            details_parts.append(str(game.year_published))
        if game.min_players and game.max_players:
            details_parts.append(f"{game.min_players}-{game.max_players} graczy")
        elif game.min_players:
            details_parts.append(f"{game.min_players}+ graczy")
        if game.playing_time:
            details_parts.append(f"{game.playing_time} min")

        details_str = " • ".join(details_parts)
        draw.text((hero_margin_x, title_y + int(h * 0.055)), details_str, font=font_sub, fill=(180, 190, 205, 255))

        # Hook / Quote snippet
        hook_y = title_y + int(h * 0.10)
        display_hook = hook_text or "Epicka solo potyczka z niesamowitą głębią decyzji."
        if len(display_hook) > 85:
            display_hook = display_hook[:82] + "..."
        draw.text((hero_margin_x, hook_y), f"„{display_hook}”", font=font_sub, fill=(212, 175, 55, 255))

        # 6. Watermark Footer (@botan_gra_sam)
        footer_y = h - int(h * 0.06)
        watermark = "@botan_gra_sam  •  SOLO BOARD GAMING"
        draw.text((hero_margin_x, footer_y), watermark, font=font_small, fill=(120, 130, 150, 200))

        return canvas.convert("RGB")

    def render_instagram_mockup(
        self,
        feed_image: Optional[Image.Image] = None,
        caption: str = "",
        username: str = "botan_gra_sam",
        game_title: Optional[str] = None,
    ) -> Image.Image:
        """
        Renders a photo-realistic Instagram mobile post mockup (1080x1920) in Dark Mode.
        Includes Instagram UI frame, avatar, action icons, likes, caption, and hashtags.
        """
        w, h = (1080, 1920)
        canvas = Image.new("RGB", (w, h), (0, 0, 0))
        draw = ImageDraw.Draw(canvas)

        # 1. Top Phone Status Bar (0 - 80px)
        font_time = self._get_font(28, bold=True)
        draw.text((65, 30), "09:41", font=font_time, fill=(255, 255, 255))
        # Signal & Battery dots/bars
        draw.rectangle([w - 120, 38, w - 70, 58], outline=(255, 255, 255), width=2)
        draw.rectangle([w - 116, 42, w - 85, 54], fill=(255, 255, 255))
        draw.rectangle([w - 68, 45, w - 66, 51], fill=(255, 255, 255))

        # 2. Instagram Top App Header (80 - 160px)
        font_header_title = self._get_font(32, bold=True)
        # Back arrow
        draw.line([(55, 120), (75, 105)], fill=(255, 255, 255), width=4)
        draw.line([(55, 120), (75, 135)], fill=(255, 255, 255), width=4)
        draw.text((115, 102), "Posty", font=font_header_title, fill=(255, 255, 255))
        draw.line([(0, 160), (w, 160)], fill=(30, 30, 30), width=1)

        # 3. Post Author Header (160 - 250px)
        # Avatar with Instagram Story gradient ring
        ring_x, ring_y, ring_r = 65, 205, 36
        draw.ellipse([ring_x - ring_r, ring_y - ring_r, ring_x + ring_r, ring_y + ring_r], outline=(245, 133, 41), width=3)
        draw.ellipse([ring_x - ring_r + 4, ring_y - ring_r + 4, ring_x + ring_r - 4, ring_y + ring_r - 4], fill=(20, 20, 20))
        font_avatar = self._get_font(28, bold=True)
        draw.text((ring_x - 10, ring_y - 16), username[0].upper(), font=font_avatar, fill=(255, 215, 0))

        # Username & Subtitle
        font_user = self._get_font(26, bold=True)
        font_sub = self._get_font(20, bold=False)
        draw.text((115, 185), username, font=font_user, fill=(255, 255, 255))
        sub_text = f"{game_title}  •  Oryginalny dźwięk" if game_title else "Oryginalny dźwięk"
        draw.text((115, 215), sub_text[:40], font=font_sub, fill=(160, 160, 160))

        # Three dots icon
        draw.ellipse([w - 75, 205, w - 71, 209], fill=(200, 200, 200))
        draw.ellipse([w - 65, 205, w - 61, 209], fill=(200, 200, 200))
        draw.ellipse([w - 55, 205, w - 51, 209], fill=(200, 200, 200))

        # 4. Main Post Image (250 - 1330px: 1080x1080 square or 4:5 centered)
        img_area_y = 250
        img_area_h = 1080
        if feed_image:
            # Scale and center image inside 1080x1080
            src_img = feed_image.convert("RGB")
            # Preserve aspect ratio
            src_img.thumbnail((w, img_area_h), Image.Resampling.LANCZOS)
            offset_x = (w - src_img.width) // 2
            offset_y = img_area_y + (img_area_h - src_img.height) // 2
            canvas.paste(src_img, (offset_x, offset_y))
        else:
            # Placeholder banner
            draw.rectangle([0, img_area_y, w, img_area_y + img_area_h], fill=(18, 22, 32))
            font_placeholder = self._get_font(36, bold=True)
            text_p = game_title or "Insta Manager 4K Visual"
            draw.text((w // 2 - 200, img_area_y + 500), text_p[:30], font=font_placeholder, fill=(212, 175, 55))

        # 5. Action Icons Bar (1340 - 1410px)
        actions_y = 1350
        # Heart
        draw.polygon([(65, actions_y + 12), (78, actions_y), (95, actions_y), (105, actions_y + 12),
                      (105, actions_y + 20), (85, actions_y + 40), (65, actions_y + 12)], fill=(255, 48, 64))
        # Comment bubble
        draw.rounded_rectangle([135, actions_y + 2, 175, actions_y + 34], radius=10, outline=(255, 255, 255), width=3)
        draw.polygon([(142, actions_y + 32), (135, actions_y + 44), (155, actions_y + 32)], fill=(255, 255, 255))
        # Share paper plane
        draw.polygon([(205, actions_y + 5), (245, actions_y + 18), (205, actions_y + 38), (218, actions_y + 22)], outline=(255, 255, 255), fill=(255, 255, 255))
        # Bookmark (right aligned)
        draw.polygon([(w - 90, actions_y + 4), (w - 60, actions_y + 4), (w - 60, actions_y + 42), (w - 75, actions_y + 30), (w - 90, actions_y + 42)], outline=(255, 255, 255), width=3)

        # 6. Likes (1415px)
        font_likes = self._get_font(24, bold=True)
        draw.text((65, 1415), "184 polubienia", font=font_likes, fill=(255, 255, 255))

        # 7. Caption Text (1455 - 1730px)
        font_cap_user = self._get_font(24, bold=True)
        font_cap_body = self._get_font(22, bold=False)

        draw.text((65, 1455), username, font=font_cap_user, fill=(255, 255, 255))
        user_width = font_cap_user.getlength(username) if hasattr(font_cap_user, "getlength") else len(username) * 14

        # Clean caption text & word wrap
        clean_caption = caption.strip() if caption else "Solo partia w toku! Jakie są Wasze ulubione strategie? #botangrasam #gryplanszowe"
        lines = []
        words = clean_caption.split()
        cur_line = ""
        max_line_width = w - 130

        for word in words:
            test_line = f"{cur_line} {word}".strip()
            w_line = font_cap_body.getlength(test_line) if hasattr(font_cap_body, "getlength") else len(test_line) * 12
            if w_line < max_line_width:
                cur_line = test_line
            else:
                lines.append(cur_line)
                cur_line = word
        if cur_line:
            lines.append(cur_line)

        # Render first 6 lines
        line_y = 1457
        for idx, line in enumerate(lines[:6]):
            if idx == 0:
                draw.text((65 + int(user_width) + 14, line_y), line, font=font_cap_body, fill=(240, 240, 240))
            else:
                draw.text((65, line_y), line, font=font_cap_body, fill=(240, 240, 240))
            line_y += 32

        # Comments prompt & timestamp
        font_meta = self._get_font(20, bold=False)
        draw.text((65, line_y + 12), "Zobacz wszystkie komentarze: 24", font=font_meta, fill=(140, 140, 140))
        draw.text((65, line_y + 44), "2 GODZINY TEMU  •  ZOBACZ TŁUMACZENIE", font=self._get_font(17, bold=False), fill=(100, 100, 100))

        # 8. Bottom Navigation Bar (1820 - 1920px)
        draw.line([(0, 1820), (w, 1820)], fill=(30, 30, 30), width=1)
        # 5 Navigation icons
        # Home
        draw.polygon([(85, 1845), (105, 1860), (65, 1860)], fill=(255, 255, 255))
        draw.rectangle([70, 1860, 100, 1885], fill=(255, 255, 255))
        # Search
        draw.ellipse([270, 1845, 295, 1870], outline=(255, 255, 255), width=3)
        draw.line([(290, 1865), (305, 1880)], fill=(255, 255, 255), width=3)
        # Create (+)
        draw.rounded_rectangle([475, 1845, 515, 1885], radius=8, outline=(255, 255, 255), width=3)
        draw.line([(495, 1853), (495, 1877)], fill=(255, 255, 255), width=3)
        draw.line([(483, 1865), (507, 1865)], fill=(255, 255, 255), width=3)
        # Reels (video)
        draw.rounded_rectangle([680, 1845, 720, 1885], radius=6, outline=(255, 255, 255), width=3)
        draw.polygon([(695, 1857), (710, 1865), (695, 1873)], fill=(255, 255, 255))
        # Profile dot
        draw.ellipse([885, 1845, 920, 1880], fill=(255, 215, 0))

        # Home Indicator bar (iPhone bottom swipe bar)
        draw.rounded_rectangle([390, 1900, 690, 1908], radius=4, fill=(255, 255, 255))

        return canvas
