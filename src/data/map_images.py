"""Optional community map images for display. Navigation uses the bundled reference."""

import logging
import statistics
from concurrent.futures import Future
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Lock, Thread
from urllib.request import Request, urlopen
from weakref import WeakValueDictionary

from PIL import Image, ImageChops, ImageFilter

from src.data.game_map import MapArea

_LOG = logging.getLogger(__name__)
_CACHE = Path("cache/maps")
_MAX_BYTES = 12 * 1024 * 1024

# Use complete, unmarked WebP maps. Some older world maps hide terrain under clouds.
_PRIMARY = {
    100000: "https://promilia.ennead.cc/images/ui/texture/minimap/tex_minimap_100000.webp",
    101000: "https://promilia.ennead.cc/images/ui/texture/minimap/tex_minimap_101000.webp",
    200000: "https://azurpromilia.org/assets/map/scene-200.webp",
    701001: "https://azurpromilia.org/assets/map/scene-701.webp",
}
_DATABASE = {
    100000: "map-100.c8db5ebafc.webp",
    101000: "map-101.bb5c23ef77.webp",
    200000: "map-200.c8071e9eec.webp",
    701001: "map-701.3afb2dd7b6.webp",
}


def _sources(area: MapArea):
    if area.id in _PRIMARY:
        yield _PRIMARY[area.id]
    yield f"https://promiliadex.com/media/map/{area.scene_id}/overview.webp"
    if area.id in _DATABASE:
        yield "https://azurpromiliadb.com/_a/" + _DATABASE[area.id]


def _detail(grey: Image.Image) -> bytes:
    # Remove broad changes in brightness to compare coastlines, paths and other local detail.
    return ImageChops.subtract(grey, grey.filter(ImageFilter.GaussianBlur(2)), offset=128).tobytes()


def _decode(area: MapArea, data: bytes) -> Image.Image:
    if len(data) > _MAX_BYTES:
        raise ValueError("Oversized map")
    with Image.open(BytesIO(data), formats=("WEBP",)) as source:
        projection = area.projection
        ratio = (source.width / source.height) / (projection.width / projection.height)
        if not 0.99 <= ratio <= 1.01 or min(source.size) < 512 or max(source.size) > 4096:
            raise ValueError(f"Unexpected map dimensions {source.size}")
        if "A" in source.getbands():
            image = Image.new("RGB", source.size, (55, 55, 55))
            image.paste(source, mask=source.getchannel("A"))
        else:
            image = source.convert("RGB")

    # Compare the overall layout and the location of terrain features at a common
    # scale. Compression, palette and small local differences are expected.
    sample = image.resize((192, 192), Image.Resampling.LANCZOS)
    r, g, b = sample.split()
    if max(ImageChops.difference(r, g).tobytes() + ImageChops.difference(g, b).tobytes()) < 8:
        raise ValueError("Expected a color map")
    grey = sample.convert("L")
    with Image.open(area.reference) as reference:
        expected = reference.convert("L").resize(grey.size, Image.Resampling.LANCZOS)
    layout = statistics.correlation(expected.tobytes(), grey.tobytes())
    detail = statistics.correlation(_detail(expected), _detail(grey))
    if layout < 0.80 or detail < 0.55:
        raise ValueError(f"Terrain does not align (layout={layout:.3f}, detail={detail:.3f})")
    return image


def _save(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as folder:
        temp = Path(folder) / path.name
        temp.write_bytes(data)
        temp.replace(path)


def _load(area: MapArea, path: Path, *, download: bool) -> Image.Image | None:
    try:
        with path.open("rb") as stream:
            return _decode(area, stream.read(_MAX_BYTES + 1))
    except FileNotFoundError:
        pass
    except Exception as exc:
        _LOG.warning("Ignoring invalid map cache %s: %s", path, exc)
    if not download:
        return None
    for url in _sources(area):
        try:
            request = Request(
                url, headers={"User-Agent": "ok-ap (+https://github.com/longer-sausage/ok-ap)", "Accept": "image/webp"}
            )
            with urlopen(request, timeout=10) as response:
                data = response.read(_MAX_BYTES + 1)
            image = _decode(area, data)
        except Exception as exc:
            _LOG.warning("Skipping community map %s: %s", url, exc)
            continue
        try:
            _save(path, data)
        except OSError as exc:
            _LOG.warning("Cannot cache map %s: %s", path, exc)
        return image
    return None


# The editor and scheduler share a download. Reports and workshop covers only
# use an available image, so they work offline and never wait for the network.
_lock = Lock()
_pending: dict[Path, Future[Image.Image | None]] = {}
_ready: WeakValueDictionary[Path, Image.Image] = WeakValueDictionary()


def _path(area: MapArea) -> Path:
    return (_CACHE / f"{area.id}.webp").resolve()


def cached_map(area: MapArea) -> Image.Image | None:
    path = _path(area)
    with _lock:
        if (image := _ready.get(path)) is not None:
            return image
        if path in _pending:
            return None
    return _load(area, path, download=False)


def request_map(area: MapArea) -> Future[Image.Image | None]:
    path = _path(area)
    future: Future[Image.Image | None] = Future()
    with _lock:
        if path in _pending:
            return _pending[path]
        if (image := _ready.get(path)) is not None:
            future.set_result(image)
            return future
        _pending[path] = future

    def work():
        result = None
        try:
            result = _load(area, path, download=True)
        except Exception as exc:
            _LOG.warning("Using bundled terrain for map %s: %s", area.id, exc)
        finally:
            with _lock:
                if result is not None:
                    _ready[path] = result
                del _pending[path]
            future.set_result(result)

    Thread(target=work, name=f"map-{area.id}", daemon=True).start()
    return future
