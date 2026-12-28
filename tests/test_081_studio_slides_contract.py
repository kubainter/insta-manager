"""Plan 081: Studio slide-manager frontend contract tests.

String-level contract assertions over frontend/js/app.js and
frontend/index.html (pattern: tests/test_076_video_studio_bypass.py).
"""
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "frontend/js/app.js"
INDEX_HTML = ROOT / "frontend/index.html"


def _app_js() -> str:
    return APP_JS.read_text(encoding="utf-8")


def _index_html() -> str:
    return INDEX_HTML.read_text(encoding="utf-8")


def _function_body(src: str, signature: str, length: int = 4000) -> str:
    start = src.index(signature)
    return src[start:start + length]


def test_slide_manager_state_and_helpers_wired():
    src = _app_js()
    for marker in (
        "const isUploadingMedia = ref(false);",
        "const isSavingSlides = ref(false);",
        "const currentSlidePaths = computed(",
        "const slidePreviewIndex = ref(0);",
        "const slideDetails = ref({});",
        "const mediaReplacePrompt = ref(null);",
        "const lastSlideSourcePath = ref('');",
        "const saveSlides = async",
        "const moveSlide = async",
        "const removeSlide = async",
        "const setFirstSlide = async",
        "const requestRemoveSlide =",
        "const askMediaReplace =",
        "const resolveMediaReplace =",
        "const loadSlideDetails = async",
        "const slideMeta =",
        "const slideUrl =",
        "/api/posts/${postId}/slides",
        "base_media_paths",
        "base_slides",
    ):
        assert marker in src, f"missing marker: {marker}"


def test_setup_return_exposes_slide_manager_bindings():
    src = _app_js()
    setup_return = src[src.rfind("    return {"):]
    for name in (
        "isVideoPath",
        "isUploadingMedia",
        "isSavingSlides",
        "currentSlidePaths",
        "slidePreviewIndex",
        "slidePreviewPath",
        "slideDetails",
        "slideUrl",
        "slideFileName",
        "slideKind",
        "slideKindLabel",
        "slideMeta",
        "loadSlideDetails",
        "saveSlides",
        "moveSlide",
        "removeSlide",
        "setFirstSlide",
        "requestRemoveSlide",
        "slideConfirmDeleteIndex",
        "mediaReplacePrompt",
        "resolveMediaReplace",
        "lastSlideSourcePath",
    ):
        assert f"      {name}," in setup_return, f"{name} missing from setup() return"


def test_index_html_slide_panel_and_controls():
    html = _index_html()
    for marker in (
        'data-testid="studio-slides-panel"',
        'data-testid="slide-preview"',
        'data-testid="slide-prev"',
        'data-testid="slide-next"',
        'data-testid="studio-slides-list"',
        "slide-up-",
        "slide-down-",
        "slide-delete-",
        "slide-first-",
        'data-testid="slide-preview-video"',
        'data-testid="media-replace-confirm"',
        'data-testid="media-append-slide"',
        "mediaReplacePrompt",
        "requestRemoveSlide",
        "slideConfirmDeleteIndex",
        "resolveMediaReplace",
        "currentSlidePaths",
        "slideUrl(",
        "isVideoPath(",
        "studioMode === 'feed'",
    ):
        assert marker in html, f"missing marker in index.html: {marker}"


def test_media_buttons_disabled_while_uploading():
    html = _index_html()
    # Both media buttons must include isUploadingMedia in :disabled.
    primary = html.index("useProcessedPhoto(false)")
    append = html.index("useProcessedPhoto(true)")
    for pos in (primary, append):
        window = html[pos:pos + 700]
        assert "isUploadingMedia" in window, (
            f"button near offset {pos} lacks isUploadingMedia in disabled binding"
        )


def test_processphoto_auto_save_is_first_media_only_with_base():
    src = _app_js()
    body = _function_body(src, "const processPhotoFile = async", 8000)
    assert "if (isUploadingMedia.value) return;" in body
    assert "isUploadingMedia.value = true;" in body
    # Auto-save must only fire when no slides exist yet.
    assert "if (existing.length === 0)" in body
    assert "base_media_paths: existing" in body
    # lastSlideSourcePath reset on new upload.
    assert "lastSlideSourcePath.value = '';" in body


def test_useprocessedphoto_sends_base_media_paths_and_dedupe():
    src = _app_js()
    start = src.index("const useProcessedPhoto = async")
    end = src.index("const renderSpotlight4K", start)
    body = src[start:end]
    # Source-level dedupe at the top + re-entrancy guard.
    assert "lastSlideSourcePath.value === uploadedImagePath.value" in body
    assert "if (isSavingPhoto.value) return;" in body
    # Hoisted snapshot used as OCC base in BOTH branches.
    assert "const existing = currentSlidePaths.value;" in body
    assert body.count("base_media_paths: existing") >= 2
    # lastSlideSourcePath set on success path(s).
    assert body.count("lastSlideSourcePath.value = uploadedImagePath.value") >= 2
    # Carousel-cap guard for append.
    assert "existing.length >= 10" in body
    # Destructive replace gated by confirm modal.
    assert "askMediaReplace" in body


def test_render_writers_prompt_and_send_base_snapshot():
    src = _app_js()
    for fn in ("const renderSpotlight4K", "const renderRadarTemplate"):
        start = src.index(fn)
        # Body extends to the next top-level const or a generous window.
        body = src[start:start + 9000]
        assert "const slidesSnapshot = currentSlidePaths.value;" in body, fn
        assert "askMediaReplace" in body, fn
        assert "base_media_paths: slidesSnapshot" in body, fn
        assert "media_paths: mediaPaths" in body, fn


def test_save_slides_endpoint_contract():
    src = _app_js()
    body = _function_body(src, "const saveSlides = async", 3000)
    assert "/api/posts/${postId}/slides" in body
    assert "method: 'PUT'" in body
    assert "'Content-Type': 'application/json'" in body
    assert "base_slides: currentSlidePaths.value" in body
    # Re-entrancy + read-only guards.
    assert "isSavingSlides.value" in body
    assert "activeCardReadOnly.value" in body
    # 409 -> forced by-card refetch (getActivePostId does NOT refetch).
    assert "res.status === 409" in body
    assert "/api/posts/by-card/" in body
    # Never moves the card between columns.
    assert "moveCardDirect" not in body


def test_slide_ops_never_move_card():
    src = _app_js()
    for fn in ("const moveSlide = async", "const removeSlide = async", "const setFirstSlide = async"):
        body = _function_body(src, fn, 1200)
        assert "saveSlides(" in body, fn
        assert "moveCardDirect" not in body, fn


def test_two_tap_delete_and_immediate_details_watch():
    src = _app_js()
    assert "const slideConfirmDeleteIndex = ref(-1);" in src
    assert "slideConfirmDeleteTimer" in src
    assert "requestRemoveSlide" in src
    # Details watch must be immediate so first card load populates meta.
    assert "{ immediate: true }" in src
    assert "slideDetailsPostId.value = postId;" in src
    # Preview index clamped on length change.
    assert "currentSlidePaths.value.length" in src


def test_putpostupdate_409_forced_refresh():
    src = _app_js()
    body = _function_body(src, "const putPostUpdate = async", 2500)
    assert "res.status === 409" in body
    assert "media_paths_conflict" in body
    assert "/api/posts/by-card/" in body
    assert "activeKanbanCard.value.post = await pRes.json()" in body


def test_frontend_bundle_is_fresh():
    bundle = ROOT / "frontend/dist/app.bundle.js"
    assert bundle.exists()
    # The bundle must contain slide-manager markers (minified but strings survive).
    text = bundle.read_text(encoding="utf-8", errors="replace")
    assert "/api/posts/" in text and "/slides" in text

    node = shutil.which("node")
    if node:
        result = subprocess.run(
            [node, "--check", "frontend/js/app.js"],
            cwd=ROOT,
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr or result.stdout
