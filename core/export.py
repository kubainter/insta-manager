from __future__ import annotations

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Optional, Union

from PIL import Image

from core.color_profile import srgb_icc_bytes
from core.models import BoardGame, Post

logger = logging.getLogger(__name__)


def slugify(text: str) -> str:
    """Converts game title to a clean Windows-safe filesystem slug."""
    # Transliterate basic Polish characters
    polish_map = {
        "ą": "a", "ć": "c", "ę": "e", "ł": "l", "ń": "n", "ó": "o", "ś": "s", "ź": "z", "ż": "z",
        "Ą": "A", "Ć": "C", "Ę": "E", "Ł": "L", "Ń": "N", "Ó": "O", "Ś": "S", "Ź": "Z", "Ż": "Z",
    }
    for k, v in polish_map.items():
        text = text.replace(k, v)
    slug = re.sub(r"[^\w\s-]", "", text).strip().lower()
    slug = re.sub(r"[-\s]+", "_", slug)
    return slug or "post"


class ExportPipeline:
    """
    Manages structured file exports for approved social media posts.
    Creates:
    exports/
      └── YYYY-MM-DD_slug/
          ├── render_4k_feed_4x5.png
          ├── render_story_9x16.png
          ├── caption.txt
          └── metadata.json
    """

    def __init__(self, exports_base_dir: Union[str, Path] = Path("exports")):
        self.exports_base_dir = Path(exports_base_dir)
        self.exports_base_dir.mkdir(parents=True, exist_ok=True)

    def export_post_package(
        self,
        post: Post,
        game: Optional[BoardGame] = None,
        feed_image: Optional[Image.Image] = None,
        story_image: Optional[Image.Image] = None,
        date_str: Optional[str] = None,
        story_derived_from_feed: bool = False,
    ) -> Dict[str, Any]:
        """Exports all assets of a post into an organized directory."""
        now_date = date_str or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        game_slug = slugify(game.name) if game else f"post_{post.id[:8]}"
        folder_name = f"{now_date}_{game_slug}"
        post_dir = self.exports_base_dir / folder_name
        post_dir.mkdir(parents=True, exist_ok=True)

        exported_files: Dict[str, str] = {}

        # Publishable outputs are tagged sRGB — untagged pixels get read as
        # sRGB anyway, and the tag keeps profile-aware viewers honest.
        icc = srgb_icc_bytes()
        icc_kwargs = {"icc_profile": icc} if icc else {}

        # 1. Feed Image (4:5)
        feed_path = post_dir / "render_4k_feed_4x5.png"
        if feed_image:
            feed_image.save(feed_path, format="PNG", **icc_kwargs)
            exported_files["feed_image"] = str(feed_path)

        # 2. Story Image (9:16)
        story_path = post_dir / "render_story_9x16.png"
        if story_image:
            story_image.save(story_path, format="PNG", **icc_kwargs)
            exported_files["story_image"] = str(story_path)

        # 3. Caption TXT
        caption_path = post_dir / "caption.txt"
        caption_content = post.caption or post.generated_caption or ""
        caption_path.write_text(caption_content, encoding="utf-8")
        exported_files["caption_file"] = str(caption_path)

        # 3b. Real Instagram Post Mockup PNG
        try:
            from core.renderer import Composer4K
            composer = Composer4K()
            mockup_img = composer.render_instagram_mockup(
                feed_image=feed_image,
                caption=caption_content,
                username="botan_gra_sam",
                game_title=game.name if game else None,
            )
            mockup_path = post_dir / "instagram_mockup_preview.png"
            mockup_img.save(mockup_path, format="PNG", **icc_kwargs)
            exported_files["instagram_mockup"] = str(mockup_path)
        except Exception as e:
            logger.warning(f"Failed to render instagram mockup: {e}")

        # 4. Metadata JSON
        meta_path = post_dir / "metadata.json"
        meta_dict = {
            "post_id": post.id,
            "kanban_card_id": post.kanban_card_id,
            "platform": post.platform,
            "game_id": game.id if game else None,
            "game_name": game.name if game else None,
            "hook_type": post.hook_type,
            "is_approved": post.is_approved,
            "published_at": post.published_at,
            "export_timestamp": datetime.now(timezone.utc).isoformat(),
            "files": exported_files,
        }
        if story_derived_from_feed:
            meta_dict["story_derived_from_feed"] = True
        meta_path.write_text(json.dumps(meta_dict, indent=2, ensure_ascii=False), encoding="utf-8")
        exported_files["metadata_file"] = str(meta_path)

        return {
            "folder": str(post_dir),
            "folder_name": folder_name,
            "files": exported_files,
            "caption": caption_content,
        }
