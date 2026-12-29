"""локальный визуальный поиск по фотографиям на основе эмбеддингов и выделения предметов (4.13–4.17)."""

import argparse
import asyncio
import io
import json
import logging
import tempfile
import threading
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np
from PIL import Image, ImageOps
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from app.core.settings import Settings
from app.domain.items import Item
from app.domain.photos import allowed, prepare
from app.domain.search import (
    DEFAULT_CAPTION_WEIGHTS,
    CaptionWeights,
    caption_match_bonus,
    extract_caption_signals,
    extract_item_signals,
)
from app.infrastructure.photos import S3, STORAGE_ERRORS
from app.services.photos import FILE_ERRORS, Store

IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(3, 1, 1)
IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(3, 1, 1)
SIGLIP_MEAN = np.array([0.5, 0.5, 0.5], dtype=np.float32).reshape(3, 1, 1)
SIGLIP_STD = np.array([0.5, 0.5, 0.5], dtype=np.float32).reshape(3, 1, 1)
DEFAULT_SHORT_EDGE = 256
DEFAULT_CROP_SIZE = 224
DETECTOR_INPUT_SIZE = 640

# классы фона, мебели и людей из Objects365 — не вырезаем их как отдельные искомые предметы
BACKGROUND_OBJECT_LABELS = frozenset(
    {
        "person",
        "table",
        "desk",
        "dinning table",
        "dining table",
        "chair",
        "couch",
        "bed",
        "cabinet/shelf",
        "cabinet",
        "shelf",
        "wall",
        "floor",
        "carpet",
        "curtain",
        "window",
        "door",
        "bench",
        "stool",
        "counter",
        "nightstand",
        "sofa",
    }
)


class VisualSearchUnavailableError(RuntimeError):
    """локальная модель эмбеддингов недоступна или не смогла обработать кадр."""


class VisualImageReadError(ValueError):
    """не удалось прочитать или декодировать пользовательский снимок."""


class Embedder(Protocol):
    @property
    def model_version(self) -> str: ...

    def embed_path(self, path: Path) -> list[float]: ...


@dataclass(frozen=True)
class DetectedRegion:
    """выделенная область предмета в пикселях исходного изображения (x1, y1, x2, y2)."""

    box: tuple[int, int, int, int]
    score: float
    label: str = ""


class ObjectDetector(Protocol):
    @property
    def detector_version(self) -> str: ...

    def detect_image(self, img: Image.Image, *, max_boxes: int = 4) -> list[DetectedRegion]: ...


def _preprocess_dino_image(img: Image.Image) -> np.ndarray:
    rgb = img.convert("RGB")
    w, h = rgb.size
    if w <= 0 or h <= 0:
        raise VisualImageReadError("пустое изображение")
    scale = DEFAULT_SHORT_EDGE / min(w, h)
    new_w = max(DEFAULT_CROP_SIZE, round(w * scale))
    new_h = max(DEFAULT_CROP_SIZE, round(h * scale))
    resized = rgb.resize((new_w, new_h), Image.Resampling.BICUBIC)
    left = (new_w - DEFAULT_CROP_SIZE) // 2
    top = (new_h - DEFAULT_CROP_SIZE) // 2
    cropped = resized.crop((left, top, left + DEFAULT_CROP_SIZE, top + DEFAULT_CROP_SIZE))
    arr = np.asarray(cropped, dtype=np.float32) / 255.0
    chw = np.transpose(arr, (2, 0, 1))
    norm = (chw - IMAGENET_MEAN) / IMAGENET_STD
    return np.ascontiguousarray(norm[None, :, :, :], dtype=np.float32)


def _preprocess_siglip_image(img: Image.Image) -> np.ndarray:
    rgb = img.convert("RGB")
    w, h = rgb.size
    if w <= 0 or h <= 0:
        raise VisualImageReadError("пустое изображение")
    resized = rgb.resize((DEFAULT_CROP_SIZE, DEFAULT_CROP_SIZE), Image.Resampling.BICUBIC)
    arr = np.asarray(resized, dtype=np.float32) / 255.0
    chw = np.transpose(arr, (2, 0, 1))
    norm = (chw - SIGLIP_MEAN) / SIGLIP_STD
    return np.ascontiguousarray(norm[None, :, :, :], dtype=np.float32)


def preprocess_dino(path: Path) -> np.ndarray:
    """приводит локальное изображение к тензору [1, 3, 224, 224] в стиле dinov2."""
    with Image.open(path) as raw:
        img = ImageOps.exif_transpose(raw).convert("RGB")
    return _preprocess_dino_image(img)


def preprocess_siglip(path: Path) -> np.ndarray:
    """приводит локальное изображение к тензору [1, 3, 224, 224] для siglip/siglip2."""
    with Image.open(path) as raw:
        img = ImageOps.exif_transpose(raw).convert("RGB")
    return _preprocess_siglip_image(img)


def _l2_normalize(vec: np.ndarray) -> np.ndarray:
    norm = float(np.linalg.norm(vec))
    if not np.isfinite(norm) or norm <= 1e-12:
        raise VisualSearchUnavailableError("нулевой вектор эмбеддинга")
    return np.asarray(vec / norm, dtype=np.float32)


def _pool_dino(hidden: np.ndarray, pooling: str = "cls") -> np.ndarray:
    """извлекает L2-нормированный дескриптор из last_hidden_state [1, tokens, dim]."""
    if hidden.ndim == 3:
        cls_tok = hidden[0, 0, :].astype(np.float32)
        if pooling == "cls_mean" and hidden.shape[1] > 1:
            patch_mean = hidden[0, 1:, :].mean(axis=0).astype(np.float32)
            combined = np.concatenate([_l2_normalize(cls_tok), _l2_normalize(patch_mean)])
            return _l2_normalize(combined)
        return _l2_normalize(cls_tok)
    if hidden.ndim == 2:
        return _l2_normalize(hidden[0].astype(np.float32))
    raise VisualSearchUnavailableError(f"неожиданная форма выхода модели: {hidden.shape}")


def _box_iou(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    return inter / max(area_a + area_b - inter, 1e-9)


def _box_ios(a: tuple[float, float, float, float], b: tuple[float, float, float, float]) -> float:
    """доля пересечения от площади меньшей рамки (отсеивает вложенные части одного предмета)."""
    ix1, iy1 = max(a[0], b[0]), max(a[1], b[1])
    ix2, iy2 = min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, ix2 - ix1) * max(0.0, iy2 - iy1)
    if inter <= 0.0:
        return 0.0
    area_a = max(0.0, a[2] - a[0]) * max(0.0, a[3] - a[1])
    area_b = max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])
    return inter / max(min(area_a, area_b), 1e-9)


def _sigmoid(arr: np.ndarray) -> np.ndarray:
    return np.asarray(1.0 / (1.0 + np.exp(-np.clip(arr, -30.0, 30.0))), dtype=np.float32)


class OnnxDfineObjectDetector:
    """локальный ONNX-детектор предметов (D-FINE-S-Obj365) без внешних вызовов (задача 4.17)."""

    def __init__(
        self,
        model_path: Path,
        detector_version: str = "dfine-s-obj365-v1",
        *,
        conf_threshold: float = 0.30,
        input_size: int = DETECTOR_INPUT_SIZE,
        skip_single_large_area: float = 0.45,
        nms_iou: float = 0.55,
    ) -> None:
        self._model_path = model_path
        self._detector_version = detector_version
        self._conf_threshold = conf_threshold
        self._input_size = input_size
        self._skip_single_large_area = skip_single_large_area
        self._nms_iou = nms_iou
        self._lock = threading.Lock()
        self._session: object | None = None
        self._input_name: str = "pixel_values"
        self._id2label: dict[int, str] = {}
        self._bg_ids: set[int] = set()

    @property
    def detector_version(self) -> str:
        return self._detector_version

    def _ensure_session(self) -> tuple[object, str]:
        if self._session is not None:
            return self._session, self._input_name
        with self._lock:
            if self._session is not None:
                return self._session, self._input_name
            if not self._model_path.is_file():
                raise VisualSearchUnavailableError(f"файл детектора не найден: {self._model_path}")
            import onnxruntime as ort  # type: ignore[import-untyped]

            ort.set_default_logger_severity(3)
            opts = ort.SessionOptions()
            opts.log_severity_level = 3
            session = ort.InferenceSession(
                str(self._model_path),
                sess_options=opts,
                providers=["CPUExecutionProvider"],
            )
            inputs = session.get_inputs()
            self._input_name = str(inputs[0].name) if inputs else "pixel_values"
            cfg_path = self._model_path.with_name("config.json")
            if cfg_path.is_file():
                try:
                    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
                    self._id2label = {
                        int(k): str(v) for k, v in (cfg.get("id2label") or {}).items()
                    }
                    self._bg_ids = {
                        cid
                        for cid, name in self._id2label.items()
                        if name.casefold() in BACKGROUND_OBJECT_LABELS
                    }
                except (OSError, ValueError, TypeError):
                    self._id2label = {}
                    self._bg_ids = set()
            self._session = session
            return self._session, self._input_name

    def detect_image(
        self,
        img: Image.Image,
        *,
        max_boxes: int = 4,
        min_confidence: float | None = None,
    ) -> list[DetectedRegion]:
        if max_boxes <= 0:
            return []
        rgb = img.convert("RGB")
        w, h = rgb.size
        if w < 48 or h < 48:
            return []
        session, input_name = self._ensure_session()
        conf_floor = self._conf_threshold if min_confidence is None else min_confidence
        resized = rgb.resize((self._input_size, self._input_size), Image.Resampling.BILINEAR)
        arr = np.asarray(resized, dtype=np.float32) / 255.0
        tensor = np.ascontiguousarray(np.transpose(arr, (2, 0, 1))[None, :, :, :], dtype=np.float32)
        logits, pred_boxes = session.run(["logits", "pred_boxes"], {input_name: tensor})  # type: ignore[attr-defined]
        probs = _sigmoid(np.asarray(logits[0], dtype=np.float32))
        boxes = np.asarray(pred_boxes[0], dtype=np.float32)

        scores = probs.max(axis=1)
        class_ids = probs.argmax(axis=1)
        order = np.argsort(-scores)

        raw: list[tuple[float, float, float, float, float, str]] = []
        for idx in order.tolist():
            sc = float(scores[idx])
            if sc < conf_floor:
                break
            cid = int(class_ids[idx])
            if cid in self._bg_ids:
                continue
            cx, cy, bw, bh = boxes[idx].tolist()
            if bw <= 0.05 or bh <= 0.05:
                continue
            x1 = max(0.0, cx - 0.5 * bw)
            y1 = max(0.0, cy - 0.5 * bh)
            x2 = min(1.0, cx + 0.5 * bw)
            y2 = min(1.0, cy + 0.5 * bh)
            if (x2 - x1) * (y2 - y1) < 0.025:
                continue
            raw.append((x1, y1, x2, y2, sc, self._id2label.get(cid, "")))

        kept: list[tuple[float, float, float, float, float, str]] = []
        for cand in raw:
            if any(
                _box_iou(cand[:4], k[:4]) >= self._nms_iou or _box_ios(cand[:4], k[:4]) >= 0.75
                for k in kept
            ):
                continue
            kept.append(cand)
            if len(kept) >= max_boxes + 2:
                break

        if not kept:
            return []

        # если найден один крупный предмет на большую часть кадра — не дублируем полный кадр
        if len(kept) == 1:
            x1, y1, x2, y2, _, _ = kept[0]
            if (x2 - x1) * (y2 - y1) >= self._skip_single_large_area:
                return []

        regions: list[DetectedRegion] = []
        for x1, y1, x2, y2, sc, label in kept:
            bw, bh = x2 - x1, y2 - y1
            px, py = max(0.02, bw * 0.08), max(0.02, bh * 0.08)
            nx1, ny1 = max(0.0, x1 - px), max(0.0, y1 - py)
            nx2, ny2 = min(1.0, x2 + px), min(1.0, y2 + py)
            if (nx2 - nx1) * (ny2 - ny1) > 0.80:
                continue
            ix1, iy1 = round(nx1 * w), round(ny1 * h)
            ix2, iy2 = round(nx2 * w), round(ny2 * h)
            if ix2 - ix1 >= 40 and iy2 - iy1 >= 40:
                regions.append(DetectedRegion((ix1, iy1, ix2, iy2), sc, label))
            if len(regions) >= max_boxes:
                break
        return regions


class OnnxVisionEmbedder:
    """локальный ONNX-энкодер (siglip2-base или dinov2) без внешних сетевых вызовов."""

    def __init__(
        self,
        model_path: Path,
        model_version: str = "siglip2-base-v1",
        *,
        pooling: str = "cls",
    ) -> None:
        self._model_path = model_path
        self._model_version = model_version
        self._pooling = pooling
        self._lock = threading.Lock()
        self._session: object | None = None
        self._input_name: str = "pixel_values"
        self._mode: str = "dino"
        self._pooler_output: str | None = None

    @property
    def model_version(self) -> str:
        return self._model_version

    def _ensure_session(self) -> tuple[object, str, str, str | None]:
        if self._session is not None:
            return self._session, self._input_name, self._mode, self._pooler_output
        with self._lock:
            if self._session is not None:
                return self._session, self._input_name, self._mode, self._pooler_output
            if not self._model_path.is_file():
                raise VisualSearchUnavailableError(f"файл модели не найден: {self._model_path}")
            try:
                import onnxruntime as ort

                ort.set_default_logger_severity(3)
                opts = ort.SessionOptions()
                opts.log_severity_level = 3
                session = ort.InferenceSession(
                    str(self._model_path),
                    sess_options=opts,
                    providers=["CPUExecutionProvider"],
                )
                inputs = session.get_inputs()
                outputs = session.get_outputs()
                out_names = [str(o.name) for o in outputs]
                self._input_name = str(inputs[0].name) if inputs else "pixel_values"
                if "pooler_output" in out_names or "siglip" in self._model_version.casefold():
                    self._mode = "siglip"
                    self._pooler_output = (
                        "pooler_output" if "pooler_output" in out_names else out_names[-1]
                    )
                else:
                    self._mode = "dino"
                    self._pooler_output = None
                self._session = session
                return self._session, self._input_name, self._mode, self._pooler_output
            except Exception as err:  # noqa: BLE001
                raise VisualSearchUnavailableError(type(err).__name__) from None

    def embed_images(self, images: Sequence[Image.Image]) -> list[list[float]]:
        """батч-кодирование 1..N изображений в памяти без записи вырезанных областей на диск."""
        if not images:
            return []
        session, input_name, mode, pooler_output = self._ensure_session()
        try:
            tensors = [
                _preprocess_siglip_image(im) if mode == "siglip" else _preprocess_dino_image(im)
                for im in images
            ]
            batch = np.concatenate(tensors, axis=0)
        except VisualImageReadError:
            raise
        except (*FILE_ERRORS, OSError, ValueError) as err:
            raise VisualImageReadError(type(err).__name__) from None
        try:
            if mode == "siglip" and pooler_output is not None:
                outputs = session.run([pooler_output], {input_name: batch})  # type: ignore[attr-defined]
                arr = np.asarray(outputs[0], dtype=np.float32)
                result: list[list[float]] = []
                for idx in range(len(images)):
                    row = arr[idx] if arr.ndim == 2 else arr[idx].mean(axis=0)
                    result.append([float(x) for x in _l2_normalize(row).tolist()])
                return result
            outputs = session.run(None, {input_name: batch})  # type: ignore[attr-defined]
            arr = np.asarray(outputs[0], dtype=np.float32)
            return [
                [float(x) for x in _pool_dino(arr[idx : idx + 1], self._pooling).tolist()]
                for idx in range(len(images))
            ]
        except VisualSearchUnavailableError:
            raise
        except Exception as err:  # noqa: BLE001
            raise VisualSearchUnavailableError(type(err).__name__) from None

    def embed_path(self, path: Path) -> list[float]:
        try:
            with Image.open(path) as raw:
                img = ImageOps.exif_transpose(raw).convert("RGB")
        except VisualImageReadError:
            raise
        except (*FILE_ERRORS, OSError, ValueError) as err:
            raise VisualImageReadError(type(err).__name__) from None
        return self.embed_images([img])[0]


OnnxDinoEmbedder = OnnxVisionEmbedder


def _embed_clean_jpeg(embedder: Embedder, clean_jpeg: bytes) -> list[float]:
    """записывает очищенное фото во временный файл, считает вектор и безусловно удаляет файл."""
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(prefix="cu_vsearch_", suffix=".jpg", delete=False) as tmp:
            tmp.write(clean_jpeg)
            tmp_path = Path(tmp.name)
        return embedder.embed_path(tmp_path)
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _embed_pil_crops(embedder: Embedder, crops: Sequence[Image.Image]) -> list[list[float]]:
    if not crops:
        return []
    if isinstance(embedder, OnnxVisionEmbedder):
        return embedder.embed_images(crops)
    vectors: list[list[float]] = []
    for crop in crops:
        buf = io.BytesIO()
        crop.convert("RGB").save(buf, format="JPEG", quality=90)
        vectors.append(_embed_clean_jpeg(embedder, buf.getvalue()))
    return vectors


@dataclass(frozen=True)
class QueryPhotoVectors:
    """вектор полного кадра и (опционально) векторы выделенных областей одного поискового фото."""

    full: list[float]
    regions: tuple[list[float], ...] = ()
    single_confident: bool = False


@dataclass(frozen=True)
class VisualMatch:
    listing_id: int
    score: float
    photo_position: int = 1
    caption_bonus: float = 0.0

    @property
    def combined_score(self) -> float:
        return self.score + self.caption_bonus


def _normalize_query_item(
    raw_q: Sequence[float] | QueryPhotoVectors,
) -> tuple[np.ndarray, list[np.ndarray], bool] | None:
    if isinstance(raw_q, QueryPhotoVectors):
        full_raw: Sequence[float] = raw_q.full
        reg_raws: Sequence[Sequence[float]] = raw_q.regions
        single_conf = raw_q.single_confident
    else:
        full_raw = raw_q
        reg_raws = ()
        single_conf = False
    q_full = np.asarray(full_raw, dtype=np.float32)
    q_norm = float(np.linalg.norm(q_full))
    if q_full.ndim != 1 or q_full.size == 0 or not np.isfinite(q_norm) or q_norm <= 1e-12:
        return None
    full_unit = q_full / q_norm
    dim = int(full_unit.size)
    reg_units: list[np.ndarray] = []
    for r_raw in reg_raws:
        rv = np.asarray(r_raw, dtype=np.float32)
        rn = float(np.linalg.norm(rv))
        if rv.ndim == 1 and int(rv.size) == dim and np.isfinite(rn) and rn > 1e-12:
            reg_units.append(rv / rn)
    return full_unit, reg_units, single_conf and len(reg_units) == 1


def _pair_photo_similarity(
    q_full: np.ndarray,
    q_regs: Sequence[np.ndarray],
    c_full: np.ndarray,
    c_regs: Sequence[np.ndarray],
    *,
    q_single_confident: bool = False,
) -> float:
    """сравнивает полный кадр и выделенные области; при уверенном одиночном предмете на обеих сторонах подавляет общий фон."""
    if q_single_confident and len(q_regs) == 1 and len(c_regs) == 1:
        return float(np.dot(q_regs[0], c_regs[0]))
    best = float(np.dot(q_full, c_full))
    for qr in q_regs:
        best = max(best, float(np.dot(qr, c_full)))
    for cr in c_regs:
        best = max(best, float(np.dot(q_full, cr)))
    if q_regs and c_regs:
        q_mat = np.vstack(q_regs)
        c_mat = np.vstack(c_regs)
        best = max(best, float((c_mat @ q_mat.T).max()))
    return best


@dataclass
class VisualSearch:
    embedder: Embedder
    threshold: float = 0.79
    max_results: int = 50
    detector: ObjectDetector | None = None
    max_query_regions: int = 4
    max_catalog_regions: int = 2

    @classmethod
    def configured(cls, settings: Settings) -> "VisualSearch | None":
        path_str = settings.visual_model_path.strip()
        if not path_str:
            return None
        det_path = settings.visual_detector_path.strip()
        detector: ObjectDetector | None = (
            OnnxDfineObjectDetector(
                Path(det_path),
                settings.visual_detector_version,
                conf_threshold=settings.visual_detector_threshold,
            )
            if det_path
            else None
        )
        return cls(
            OnnxVisionEmbedder(Path(path_str), settings.visual_model_version),
            threshold=settings.visual_search_threshold,
            max_results=settings.visual_search_max_results,
            detector=detector,
            max_query_regions=settings.visual_max_query_regions,
            max_catalog_regions=settings.visual_max_catalog_regions,
        )

    @property
    def model_version(self) -> str:
        return self.embedder.model_version

    @property
    def detector_version(self) -> str:
        return self.detector.detector_version if self.detector is not None else ""

    def embed_query_bytes(self, raw: bytes) -> list[float]:
        """проверяет файл, очищает exif, считает вектор полного кадра во временном файле и сразу удаляет его."""
        try:
            photo = prepare(raw)
        except (*FILE_ERRORS, ValueError) as err:
            raise VisualImageReadError(type(err).__name__) from None
        return _embed_clean_jpeg(self.embedder, photo.full)

    def embed_query_photo(self, raw: bytes) -> QueryPhotoVectors:
        """считает вектор полного кадра и (если настроен детектор) векторы выделенных областей без сохранения кропов."""
        try:
            photo = prepare(raw)
        except (*FILE_ERRORS, ValueError) as err:
            raise VisualImageReadError(type(err).__name__) from None

        if self.detector is None:
            return QueryPhotoVectors(full=_embed_clean_jpeg(self.embedder, photo.full), regions=())

        try:
            with Image.open(io.BytesIO(photo.full)) as opened:
                full_img = opened.convert("RGB")
        except (*FILE_ERRORS, OSError, ValueError) as err:
            raise VisualImageReadError(type(err).__name__) from None

        regions: list[DetectedRegion] = []
        try:
            regions = self.detector.detect_image(full_img, max_boxes=self.max_query_regions)
        except Exception:  # noqa: BLE001
            # при сбое или неуверенности детектора откатываемся на полный кадр
            regions = []

        if not regions:
            return QueryPhotoVectors(full=_embed_clean_jpeg(self.embedder, photo.full), regions=())

        crops = [full_img.crop(r.box) for r in regions]
        single_conf = len(regions) == 1 and regions[0].score >= 0.50
        if isinstance(self.embedder, OnnxVisionEmbedder):
            all_vecs = self.embedder.embed_images([full_img, *crops])
            return QueryPhotoVectors(
                full=all_vecs[0], regions=tuple(all_vecs[1:]), single_confident=single_conf
            )
        full_vec = _embed_clean_jpeg(self.embedder, photo.full)
        crop_vecs = _embed_pil_crops(self.embedder, crops)
        return QueryPhotoVectors(
            full=full_vec, regions=tuple(crop_vecs), single_confident=single_conf
        )

    async def search_similar(
        self,
        conn: AsyncConnection,
        query_vector: Sequence[float] | QueryPhotoVectors,
        *,
        caption: str = "",
        caption_weights: CaptionWeights = DEFAULT_CAPTION_WEIGHTS,
    ) -> list[VisualMatch]:
        """ищет активные находки с разрешёнными фото по одному поисковому снимку."""
        return await self.search_similar_many(
            conn, [query_vector], caption=caption, caption_weights=caption_weights
        )

    async def search_similar_many(
        self,
        conn: AsyncConnection,
        query_vectors: Sequence[Sequence[float] | QueryPhotoVectors],
        *,
        caption: str = "",
        caption_weights: CaptionWeights = DEFAULT_CAPTION_WEIGHTS,
    ) -> list[VisualMatch]:
        """ищет активные находки по 1..N снимкам запроса (полный кадр + выделенные области + подпись)."""
        norm_queries: list[tuple[np.ndarray, list[np.ndarray], bool]] = []
        dim: int | None = None
        for raw_q in query_vectors:
            parsed = _normalize_query_item(raw_q)
            if parsed is None:
                continue
            q_full, q_regs, q_sc = parsed
            if dim is None:
                dim = int(q_full.size)
            elif int(q_full.size) != dim:
                continue
            norm_queries.append((q_full, q_regs, q_sc))
        if not norm_queries or dim is None:
            return []

        rows_full = (
            await conn.execute(
                text("""
                SELECT lp.object_key, lp.listing_id, lp.position, emb.vector,
                       l.id, l.author_id, l.title, l.place, l.storage, l.version,
                       l.status, l.found_on, l.inventoried_on, l.features, l.published_at,
                       l.kind, l.resolution, l.staff_confirmed, l.needs_check,
                       l.merged_into_id
                FROM photo_embeddings emb
                JOIN listing_photos lp ON lp.object_key = emb.object_key
                JOIN listings l ON l.id = lp.listing_id
                WHERE emb.model_version = :model_version
                  AND emb.photo_digest = lp.digest
                  AND lp.state = 'approved'
                  AND l.status = 'active'
                  AND l.kind = 'found'
                ORDER BY lp.listing_id ASC, lp.position ASC
            """),
                {"model_version": self.model_version},
            )
        ).mappings()

        object_keys: list[str] = []
        listing_ids: list[int] = []
        photo_positions: list[int] = []
        vectors: list[np.ndarray] = []
        items_by_id: dict[int, Item] = {}
        for row in rows_full:
            item = Item(
                id=int(row["id"]),
                author_id=int(row["author_id"]),
                title=str(row["title"]),
                place=str(row["place"]),
                storage=row["storage"],
                version=int(row["version"]),
                status=str(row["status"]),
                found_on=row["found_on"],
                inventoried_on=row["inventoried_on"],
                features=dict(row["features"] or {}),
                published_at=row["published_at"],
                kind=str(row["kind"]),
                resolution=str(row["resolution"]),
                staff_confirmed=bool(row["staff_confirmed"]),
                needs_check=bool(row["needs_check"]),
                merged_into_id=row["merged_into_id"],
            )
            if not allowed(item):
                continue
            raw_vec = row["vector"]
            if not raw_vec or len(raw_vec) != dim:
                continue
            lid = int(row["listing_id"])
            object_keys.append(str(row["object_key"]))
            listing_ids.append(lid)
            photo_positions.append(int(row["position"]))
            vectors.append(np.asarray(raw_vec, dtype=np.float32))
            items_by_id.setdefault(lid, item)

        if not vectors:
            return []

        cat_regions: dict[str, list[np.ndarray]] = defaultdict(list)
        if self.detector is not None and await conn.scalar(
            text("SELECT to_regclass('public.photo_region_embeddings') IS NOT NULL")
        ):
            reg_rows = (
                await conn.execute(
                    text("""
                    SELECT reg.object_key, reg.vector
                    FROM photo_region_embeddings reg
                    JOIN listing_photos lp ON lp.object_key = reg.object_key
                    WHERE reg.object_key = ANY(CAST(:keys AS text[]))
                      AND reg.model_version = :model_version
                      AND reg.detector_version = :detector_version
                      AND reg.photo_digest = lp.digest
                      AND lp.state = 'approved'
                    ORDER BY reg.object_key ASC, reg.region_idx ASC
                """),
                    {
                        "keys": object_keys,
                        "model_version": self.model_version,
                        "detector_version": self.detector.detector_version,
                    },
                )
            ).mappings()
            for rrow in reg_rows:
                rv_raw = rrow["vector"]
                if not rv_raw or len(rv_raw) != dim:
                    continue
                rv = np.asarray(rv_raw, dtype=np.float32)
                rn = float(np.linalg.norm(rv))
                if np.isfinite(rn) and rn > 1e-12:
                    cat_regions[str(rrow["object_key"])].append(rv / rn)

        has_any_regions = bool(cat_regions) or any(q_regs for _, q_regs, _ in norm_queries)
        mat = np.vstack(vectors)
        norms = np.linalg.norm(mat, axis=1)
        valid = np.isfinite(norms) & (norms > 1e-12)
        if not np.any(valid):
            return []

        scores = np.full(len(listing_ids), -1.0, dtype=np.float32)
        if not has_any_regions:
            q_mat = np.vstack([qf for qf, _, _ in norm_queries])
            sim_matrix = (mat[valid] / norms[valid, None]) @ q_mat.T
            scores[valid] = sim_matrix.max(axis=1)
        else:
            unit_mat = np.zeros_like(mat)
            unit_mat[valid] = mat[valid] / norms[valid, None]
            for idx in range(len(listing_ids)):
                if not valid[idx]:
                    continue
                c_full = unit_mat[idx]
                c_regs = cat_regions.get(object_keys[idx], ())
                best_photo_score = -1.0
                for q_full, q_regs, q_sc in norm_queries:
                    best_photo_score = max(
                        best_photo_score,
                        _pair_photo_similarity(
                            q_full, q_regs, c_full, c_regs, q_single_confident=q_sc
                        ),
                    )
                scores[idx] = best_photo_score

        best_by_listing: dict[int, tuple[float, int]] = {}
        for lid, pos, score_val in zip(listing_ids, photo_positions, scores.tolist(), strict=True):
            cur = best_by_listing.get(lid)
            if cur is None or score_val > cur[0] or (score_val == cur[0] and pos < cur[1]):
                best_by_listing[lid] = (float(score_val), int(pos))

        # сначала строгий отбор по визуальному порогу — подпись сама по себе карточку не вытаскивает
        passed = [
            (lid, sc, pos) for lid, (sc, pos) in best_by_listing.items() if sc >= self.threshold
        ]
        if not passed:
            return []

        query_signals = extract_caption_signals(caption) if caption.strip() else None
        ranked: list[VisualMatch] = []
        for lid, sc, pos in passed:
            bonus = (
                caption_match_bonus(
                    query_signals, extract_item_signals(items_by_id[lid]), caption_weights
                )
                if query_signals and not query_signals.is_empty
                else 0.0
            )
            ranked.append(VisualMatch(lid, sc, pos, bonus))

        ranked.sort(key=lambda m: (-(m.score + m.caption_bonus), -m.score, -m.listing_id))
        return ranked[: self.max_results]


async def index_missing_embeddings(
    engine: AsyncEngine,
    store: Store,
    embedder: Embedder,
    *,
    limit: int = 20,
    detector: ObjectDetector | None = None,
    max_catalog_regions: int = 2,
) -> int:
    """индексирует разрешённые фото активных находок (полный кадр и при наличии детектора — области предметов)."""
    async with engine.connect() as conn:
        pending = (
            (
                await conn.execute(
                    text("""
                SELECT lp.object_key, lp.digest,
                       l.id, l.author_id, l.title, l.place, l.storage, l.version,
                       l.status, l.found_on, l.inventoried_on, l.features, l.published_at,
                       l.kind, l.resolution, l.staff_confirmed, l.needs_check,
                       l.merged_into_id
                FROM listing_photos lp
                JOIN listings l ON l.id = lp.listing_id
                LEFT JOIN photo_embeddings emb ON emb.object_key = lp.object_key
                WHERE lp.state = 'approved'
                  AND l.status = 'active'
                  AND l.kind = 'found'
                  AND (
                      emb.object_key IS NULL
                      OR emb.model_version <> :model_version
                      OR emb.photo_digest <> lp.digest
                  )
                ORDER BY lp.listing_id DESC, lp.position ASC
                LIMIT :limit
            """),
                    {"model_version": embedder.model_version, "limit": limit},
                )
            )
            .mappings()
            .all()
        )

    indexed = 0
    for row in pending:
        item = Item(
            id=int(row["id"]),
            author_id=int(row["author_id"]),
            title=str(row["title"]),
            place=str(row["place"]),
            storage=row["storage"],
            version=int(row["version"]),
            status=str(row["status"]),
            found_on=row["found_on"],
            inventoried_on=row["inventoried_on"],
            features=dict(row["features"] or {}),
            published_at=row["published_at"],
            kind=str(row["kind"]),
            resolution=str(row["resolution"]),
            staff_confirmed=bool(row["staff_confirmed"]),
            needs_check=bool(row["needs_check"]),
            merged_into_id=row["merged_into_id"],
        )
        if not allowed(item):
            continue
        object_key = str(row["object_key"])
        digest = str(row["digest"])
        try:
            data = await store.get(object_key, False, digest)
        except (*STORAGE_ERRORS, KeyError):
            continue
        try:
            vec = await asyncio.to_thread(_embed_clean_jpeg, embedder, data)
        except (VisualSearchUnavailableError, VisualImageReadError):
            break
        async with engine.begin() as conn:
            still_ok = await conn.scalar(
                text("""
                    SELECT EXISTS(
                        SELECT 1 FROM listing_photos lp
                        JOIN listings l ON l.id = lp.listing_id
                        WHERE lp.object_key = :key
                          AND lp.digest = :digest
                          AND lp.state = 'approved'
                          AND l.status = 'active'
                          AND l.kind = 'found'
                    )
                """),
                {"key": object_key, "digest": digest},
            )
            if not still_ok:
                continue
            has_reg_cols = bool(
                await conn.scalar(
                    text("SELECT to_regclass('public.photo_region_embeddings') IS NOT NULL")
                )
            )
            if has_reg_cols:
                await conn.execute(
                    text("""
                        INSERT INTO photo_embeddings(
                            object_key, model_version, photo_digest, vector, indexed_at,
                            regions_detector_version, regions_digest
                        )
                        VALUES (:key, :version, :digest, :vec, now(), '', '')
                        ON CONFLICT (object_key) DO UPDATE SET
                            model_version = excluded.model_version,
                            photo_digest = excluded.photo_digest,
                            vector = excluded.vector,
                            indexed_at = now(),
                            regions_detector_version = '',
                            regions_digest = ''
                    """),
                    {
                        "key": object_key,
                        "version": embedder.model_version,
                        "digest": digest,
                        "vec": vec,
                    },
                )
            else:
                await conn.execute(
                    text("""
                        INSERT INTO photo_embeddings(object_key, model_version, photo_digest, vector, indexed_at)
                        VALUES (:key, :version, :digest, :vec, now())
                        ON CONFLICT (object_key) DO UPDATE SET
                            model_version = excluded.model_version,
                            photo_digest = excluded.photo_digest,
                            vector = excluded.vector,
                            indexed_at = now()
                    """),
                    {
                        "key": object_key,
                        "version": embedder.model_version,
                        "digest": digest,
                        "vec": vec,
                    },
                )
            indexed += 1

    if detector is not None:
        indexed += await index_missing_region_embeddings(
            engine,
            store,
            embedder,
            detector,
            limit=limit,
            max_catalog_regions=max_catalog_regions,
        )
    return indexed


def _detect_and_embed_regions(
    embedder: Embedder,
    detector: ObjectDetector,
    clean_jpeg: bytes,
    max_boxes: int,
) -> list[list[float]]:
    with Image.open(io.BytesIO(clean_jpeg)) as opened:
        img = opened.convert("RGB")
    if isinstance(detector, OnnxDfineObjectDetector):
        regions = detector.detect_image(
            img, max_boxes=max_boxes, min_confidence=max(0.45, detector._conf_threshold)
        )
    else:
        regions = detector.detect_image(img, max_boxes=max_boxes)
    if not regions:
        return []
    crops = [img.crop(r.box) for r in regions]
    return _embed_pil_crops(embedder, crops)


async def index_missing_region_embeddings(
    engine: AsyncEngine,
    store: Store,
    embedder: Embedder,
    detector: ObjectDetector,
    *,
    limit: int = 20,
    max_catalog_regions: int = 2,
) -> int:
    """фоновая индексация областей предметов каталога с проверкой версии модели, детектора и дайджеста."""
    async with engine.connect() as conn:
        if not await conn.scalar(
            text("SELECT to_regclass('public.photo_region_embeddings') IS NOT NULL")
        ):
            return 0
        pending = (
            (
                await conn.execute(
                    text("""
                SELECT lp.object_key, lp.digest,
                       l.id, l.author_id, l.title, l.place, l.storage, l.version,
                       l.status, l.found_on, l.inventoried_on, l.features, l.published_at,
                       l.kind, l.resolution, l.staff_confirmed, l.needs_check,
                       l.merged_into_id
                FROM photo_embeddings emb
                JOIN listing_photos lp ON lp.object_key = emb.object_key
                JOIN listings l ON l.id = lp.listing_id
                WHERE lp.state = 'approved'
                  AND l.status = 'active'
                  AND l.kind = 'found'
                  AND emb.model_version = :model_version
                  AND emb.photo_digest = lp.digest
                  AND (
                      emb.regions_detector_version <> :det_ver
                      OR emb.regions_digest <> lp.digest
                  )
                ORDER BY lp.listing_id DESC, lp.position ASC
                LIMIT :limit
            """),
                    {
                        "model_version": embedder.model_version,
                        "det_ver": detector.detector_version,
                        "limit": limit,
                    },
                )
            )
            .mappings()
            .all()
        )

    updated = 0
    for row in pending:
        item = Item(
            id=int(row["id"]),
            author_id=int(row["author_id"]),
            title=str(row["title"]),
            place=str(row["place"]),
            storage=row["storage"],
            version=int(row["version"]),
            status=str(row["status"]),
            found_on=row["found_on"],
            inventoried_on=row["inventoried_on"],
            features=dict(row["features"] or {}),
            published_at=row["published_at"],
            kind=str(row["kind"]),
            resolution=str(row["resolution"]),
            staff_confirmed=bool(row["staff_confirmed"]),
            needs_check=bool(row["needs_check"]),
            merged_into_id=row["merged_into_id"],
        )
        if not allowed(item):
            continue
        object_key = str(row["object_key"])
        digest = str(row["digest"])
        try:
            data = await store.get(object_key, False, digest)
        except (*STORAGE_ERRORS, KeyError):
            continue
        try:
            reg_vecs = await asyncio.to_thread(
                _detect_and_embed_regions, embedder, detector, data, max_catalog_regions
            )
        except (VisualSearchUnavailableError, VisualImageReadError, OSError, ValueError):
            break
        async with engine.begin() as conn:
            still_ok = await conn.scalar(
                text("""
                    SELECT EXISTS(
                        SELECT 1 FROM listing_photos lp
                        JOIN listings l ON l.id = lp.listing_id
                        WHERE lp.object_key = :key
                          AND lp.digest = :digest
                          AND lp.state = 'approved'
                          AND l.status = 'active'
                          AND l.kind = 'found'
                    )
                """),
                {"key": object_key, "digest": digest},
            )
            if not still_ok:
                continue
            await conn.execute(
                text("DELETE FROM photo_region_embeddings WHERE object_key = :key"),
                {"key": object_key},
            )
            for idx, rvec in enumerate(reg_vecs, 1):
                await conn.execute(
                    text("""
                        INSERT INTO photo_region_embeddings(
                            object_key, region_idx, model_version, detector_version,
                            photo_digest, vector, indexed_at
                        )
                        VALUES (:key, :idx, :mver, :dver, :digest, :vec, now())
                    """),
                    {
                        "key": object_key,
                        "idx": idx,
                        "mver": embedder.model_version,
                        "dver": detector.detector_version,
                        "digest": digest,
                        "vec": rvec,
                    },
                )
            await conn.execute(
                text("""
                    UPDATE photo_embeddings
                    SET regions_detector_version = :dver, regions_digest = :digest
                    WHERE object_key = :key AND model_version = :mver AND photo_digest = :digest
                """),
                {
                    "key": object_key,
                    "mver": embedder.model_version,
                    "dver": detector.detector_version,
                    "digest": digest,
                },
            )
            updated += 1
    return updated


async def _backfill_cli(batch: int) -> None:
    settings = Settings()
    visual = VisualSearch.configured(settings)
    if visual is None:
        raise SystemExit("VISUAL_MODEL_PATH не задан")
    if not settings.s3_endpoint:
        raise SystemExit("S3_ENDPOINT не задан")
    engine = create_async_engine(settings.database(), pool_pre_ping=True, hide_parameters=True)
    store = S3(settings)
    total = 0
    try:
        while True:
            n = await index_missing_embeddings(
                engine,
                store,
                visual.embedder,
                limit=batch,
                detector=visual.detector,
                max_catalog_regions=visual.max_catalog_regions,
            )
            total += n
            if n == 0:
                break
        print(
            f"indexed={total} model_version={visual.model_version} "
            f"detector_version={visual.detector_version or 'none'}"
        )
    finally:
        await engine.dispose()


if __name__ == "__main__":
    logging.disable(logging.CRITICAL)
    parser = argparse.ArgumentParser(description="индексация эмбеддингов активных находок")
    parser.add_argument("--batch", type=int, default=50)
    args = parser.parse_args()
    asyncio.run(_backfill_cli(args.batch))
