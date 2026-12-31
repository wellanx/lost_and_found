"""локальный визуальный поиск v3_dense: бездетекторная локализация по плотным патчам dinov2-reg-392 + csls-верификация siglip2-224 (4.25)."""

from __future__ import annotations

import asyncio
import io
import threading
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Any, Protocol

import numpy as np
from PIL import Image
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.domain.items import Item
from app.domain.photos import allowed, prepare
from app.infrastructure.photos import STORAGE_ERRORS
from app.services.photos import FILE_ERRORS, Store

IMAGENET_MEAN = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(3, 1, 1)
IMAGENET_STD = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(3, 1, 1)
SIGLIP_MEAN = np.array([0.5, 0.5, 0.5], dtype=np.float32).reshape(3, 1, 1)
SIGLIP_STD = np.array([0.5, 0.5, 0.5], dtype=np.float32).reshape(3, 1, 1)

DENSE_INPUT_SIZE = 392
DENSE_GRID_SIDE = 28
SIGLIP_INPUT_SIZE = 224
DENSE_CHUNK_SIZE = 200


class DenseVisualUnavailableError(RuntimeError):
    """модель или справочный банк v3_dense недоступны либо вернули сбой."""


class DenseVisualReadError(ValueError):
    """не удалось прочитать или декодировать поисковый снимок для v3_dense."""


@dataclass(frozen=True)
class DenseCatalogRecord:
    """сериализованная запись плотного индекса одной фотографии каталога."""

    patch_count: int
    patch_dim: int
    patches_i8: bytes
    scales_f16: bytes
    hub_f16: bytes
    weights_f16: bytes
    sig_full: bytes
    sig_full_hub: float
    sig_fg: bytes | None
    sig_fg_hub: float | None


@dataclass(frozen=True)
class DenseQueryPhoto:
    """подготовленный в памяти поисковый снимок (плотные патчи stage 1 + очищенный jpeg для stage 2)."""

    clean_digest: str
    clean_jpeg: bytes
    width: int
    height: int
    patches: np.ndarray  # [Np, D] float32 L2-norm
    patch_hub: np.ndarray  # [Np] float32


@dataclass(frozen=True)
class DenseCatalogEntry:
    """активная разрешённая запись каталога для двухэтапного поиска v3_dense."""

    object_key: str
    listing_id: int
    photo_position: int
    item: Item
    patch_count: int
    patch_dim: int
    patches_i8: np.ndarray  # [K, D] int8
    scales_f32: np.ndarray  # [K, 1] float32
    hub_f32: np.ndarray  # [K] float32
    weights_f32: np.ndarray  # [K] float32
    sig_full: np.ndarray  # [D_sig] float32
    sig_full_hub: float
    sig_fg: np.ndarray | None  # [D_sig] float32 | None
    sig_fg_hub: float | None


@dataclass(frozen=True)
class DenseStage1Proposal:
    """кандидат после stage 1: индекс записи каталога и бездетекторная рамка в запросе."""

    entry_idx: int
    s1_score: float
    query_box: tuple[int, int, int, int] | None


class DenseV3Backend(Protocol):
    @property
    def model_version(self) -> str: ...

    @property
    def siglip_model_version(self) -> str: ...

    @property
    def index_version(self) -> str: ...

    @property
    def k_cat(self) -> int: ...

    @property
    def k_s2(self) -> int: ...

    def index_clean_jpeg(self, clean_jpeg: bytes) -> DenseCatalogRecord: ...

    def prepare_query_bytes(self, raw: bytes) -> DenseQueryPhoto: ...

    def stage1_propose(
        self,
        query: DenseQueryPhoto,
        entries: Sequence[DenseCatalogEntry],
    ) -> list[DenseStage1Proposal]: ...

    def stage2_verify(
        self,
        query: DenseQueryPhoto,
        proposals: Sequence[DenseStage1Proposal],
        entries: Sequence[DenseCatalogEntry],
    ) -> list[tuple[int, int, float]]:
        """возвращает список (listing_id, photo_position, csls_score) для прошедших stage 1 кандидатов."""
        ...


def _sq_pad_edge(img: Image.Image) -> Image.Image:
    rgb = img.convert("RGB")
    w, h = rgb.size
    if w == h:
        return rgb
    arr = np.asarray(rgb, dtype=np.float32)
    border = np.concatenate([arr[0, :], arr[-1, :], arr[:, 0], arr[:, -1]], axis=0)
    med = np.median(border, axis=0).tolist()
    fill = (round(med[0]), round(med[1]), round(med[2]))
    side = max(w, h)
    out = Image.new("RGB", (side, side), fill)
    out.paste(rgb, ((side - w) // 2, (side - h) // 2))
    return out


def _sq_pad_135(img: Image.Image) -> Image.Image:
    w, h = img.size
    if w <= 0 or h <= 0 or max(w, h) / max(min(w, h), 1) <= 1.35:
        return img
    return _sq_pad_edge(img)


def box_blur_3x3(grid: np.ndarray) -> np.ndarray:
    """чистое numpy-размытие 3x3 с отражением границ (эквивалент cv2.blur без зависимости от opencv)."""
    padded = np.pad(grid.astype(np.float32), 1, mode="reflect")
    res = (
        padded[:-2, :-2]
        + padded[:-2, 1:-1]
        + padded[:-2, 2:]
        + padded[1:-1, :-2]
        + padded[1:-1, 1:-1]
        + padded[1:-1, 2:]
        + padded[2:, :-2]
        + padded[2:, 1:-1]
        + padded[2:, 2:]
    ) / 9.0
    return np.asarray(res, dtype=np.float32)


def fwhm_peak_box_px(
    resp_grid: np.ndarray,
    w: int,
    h: int,
    *,
    frac: float = 0.55,
) -> tuple[int, int, int, int] | None:
    """выделяет связную область вокруг пика карты отклика патчей (FWHM >= frac*peak) в пикселях кадра."""
    grid_side = int(resp_grid.shape[0])
    sm = box_blur_3x3(resp_grid)
    peak_idx = int(sm.argmax())
    py, px = divmod(peak_idx, grid_side)
    peak_val = float(sm[py, px])
    if not np.isfinite(peak_val) or peak_val <= 1e-4:
        return None
    active = sm >= (frac * peak_val)
    vis = np.zeros((grid_side, grid_side), dtype=bool)
    queue: deque[tuple[int, int]] = deque([(py, px)])
    vis[py, px] = True
    xs = [px]
    ys = [py]
    while queue:
        cy, cx = queue.popleft()
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                ny, nx = cy + dy, cx + dx
                if (
                    0 <= ny < grid_side
                    and 0 <= nx < grid_side
                    and not vis[ny, nx]
                    and bool(active[ny, nx])
                ):
                    vis[ny, nx] = True
                    queue.append((ny, nx))
                    xs.append(nx)
                    ys.append(ny)
    gx1, gx2 = max(0, min(xs) - 1), min(grid_side, max(xs) + 2)
    gy1, gy2 = max(0, min(ys) - 1), min(grid_side, max(ys) + 2)
    side = max(w, h)
    ox, oy = (side - w) // 2, (side - h) // 2
    x1 = max(0, min(w - 1, round(gx1 / grid_side * side - ox)))
    y1 = max(0, min(h - 1, round(gy1 / grid_side * side - oy)))
    x2 = max(x1 + 1, min(w, round(gx2 / grid_side * side - ox)))
    y2 = max(y1 + 1, min(h, round(gy2 / grid_side * side - oy)))
    if (x2 - x1) < 16 or (y2 - y1) < 16:
        cx_px = round((px + 0.5) / grid_side * side - ox)
        cy_px = round((py + 0.5) / grid_side * side - oy)
        x1 = max(0, min(max(0, w - 32), cx_px - 24))
        y1 = max(0, min(max(0, h - 32), cy_px - 24))
        x2 = min(w, x1 + 48)
        y2 = min(h, y1 + 48)
    return (x1, y1, x2, y2)


class OnnxDenseV3Backend:
    """ленивый локальный onnx-бэкенд v3_small (dinov2-vits14-reg-392 + siglip2-base-224 + ref_bank csls)."""

    def __init__(
        self,
        dino_model_path: Path,
        siglip_model_path: Path,
        ref_bank_path: Path,
        *,
        model_version: str = "dinov2-vits14-reg-392-v1",
        siglip_model_version: str = "siglip2-base-v1",
        index_version: str = "v3-dense-int8-k128-v1",
        k_cat: int = 128,
        k_s2: int = 8,
        threads: int = 4,
    ) -> None:
        self._dino_path = dino_model_path
        self._siglip_path = siglip_model_path
        self._ref_path = ref_bank_path
        self._model_version = model_version
        self._siglip_version = siglip_model_version
        self._index_version = index_version
        self._k_cat = max(16, int(k_cat))
        self._k_s2 = max(1, int(k_s2))
        self._threads = max(1, int(threads))
        self._lock = threading.Lock()
        self._dino_sess: Any = None
        self._dino_in: str = ""
        self._sig_sess: Any = None
        self._sig_in: str = ""
        self._ref_sig: np.ndarray | None = None
        self._ref_dino: np.ndarray | None = None

    @property
    def model_version(self) -> str:
        return self._model_version

    @property
    def siglip_model_version(self) -> str:
        return self._siglip_version

    @property
    def index_version(self) -> str:
        return self._index_version

    @property
    def k_cat(self) -> int:
        return self._k_cat

    @property
    def k_s2(self) -> int:
        return self._k_s2

    @property
    def is_loaded(self) -> bool:
        return self._dino_sess is not None or self._sig_sess is not None

    def _ensure_loaded(self) -> None:
        if self._dino_sess is not None and self._sig_sess is not None:
            return
        with self._lock:
            if self._dino_sess is not None and self._sig_sess is not None:
                return
            for p, title in (
                (self._dino_path, "файл модели dinov2 не найден"),
                (self._siglip_path, "файл модели siglip2 не найден"),
                (self._ref_path, "файл референсного банка csls не найден"),
            ):
                if not p.is_file():
                    raise DenseVisualUnavailableError(f"{title}: {p}")
            try:
                import onnxruntime as ort  # type: ignore[import-untyped]

                opts = ort.SessionOptions()
                opts.intra_op_num_threads = self._threads
                opts.inter_op_num_threads = 1
                opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
                dino_sess = ort.InferenceSession(
                    str(self._dino_path),
                    sess_options=opts,
                    providers=["CPUExecutionProvider"],
                )
                sig_sess = ort.InferenceSession(
                    str(self._siglip_path),
                    sess_options=opts,
                    providers=["CPUExecutionProvider"],
                )
                with np.load(self._ref_path) as ref:
                    ref_sig = ref["siglip_ref_f16"].astype(np.float32)
                    ref_dino = (
                        ref["dino_ref_i8"].astype(np.float32)
                        * ref["dino_ref_scale_f16"].astype(np.float32)[:, None]
                    )
                    ref_dino /= np.linalg.norm(ref_dino, axis=1, keepdims=True).clip(min=1e-12)
                self._dino_in = str(dino_sess.get_inputs()[0].name)
                self._sig_in = str(sig_sess.get_inputs()[0].name)
                self._ref_sig = np.ascontiguousarray(ref_sig, dtype=np.float32)
                self._ref_dino = np.ascontiguousarray(ref_dino, dtype=np.float32)
                self._dino_sess = dino_sess
                self._sig_sess = sig_sess
            except DenseVisualUnavailableError:
                raise
            except Exception as err:  # noqa: BLE001
                raise DenseVisualUnavailableError(type(err).__name__) from None

    def _encode_dino(self, img: Image.Image) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        self._ensure_loaded()
        assert self._ref_dino is not None
        sq = _sq_pad_edge(img).resize(
            (DENSE_INPUT_SIZE, DENSE_INPUT_SIZE), Image.Resampling.BICUBIC
        )
        arr = np.asarray(sq, dtype=np.float32) / 255.0
        norm = (np.transpose(arr, (2, 0, 1)) - IMAGENET_MEAN) / IMAGENET_STD
        tensor = np.ascontiguousarray(norm[None, :, :, :], dtype=np.float32)
        try:
            outputs = self._dino_sess.run(None, {self._dino_in: tensor})
        except Exception as err:  # noqa: BLE001
            raise DenseVisualUnavailableError(type(err).__name__) from None
        patches = np.asarray(outputs[0][0], dtype=np.float32)
        cls_attn = np.asarray(outputs[1][0], dtype=np.float32)
        if patches.ndim != 2 or cls_attn.ndim != 1 or patches.shape[0] != cls_attn.shape[0]:
            raise DenseVisualUnavailableError("неожиданная форма выхода dinov2")
        sim = patches @ self._ref_dino.T
        k_hub = min(32, int(self._ref_dino.shape[0]))
        patch_hub = np.partition(sim, -k_hub, axis=1)[:, -k_hub:].mean(axis=1).astype(np.float32)
        return patches, cls_attn, patch_hub

    def _encode_siglip_batch(self, images: Sequence[Image.Image]) -> tuple[np.ndarray, np.ndarray]:
        self._ensure_loaded()
        assert self._ref_sig is not None
        if not images:
            return np.zeros((0, 768), dtype=np.float32), np.zeros((0,), dtype=np.float32)
        arrs: list[np.ndarray] = []
        for im in images:
            resized = im.convert("RGB").resize(
                (SIGLIP_INPUT_SIZE, SIGLIP_INPUT_SIZE), Image.Resampling.BICUBIC
            )
            arr = np.asarray(resized, dtype=np.float32) / 255.0
            arrs.append((np.transpose(arr, (2, 0, 1)) - SIGLIP_MEAN) / SIGLIP_STD)
        tensor = np.ascontiguousarray(np.stack(arrs, axis=0), dtype=np.float32)
        try:
            outputs = self._sig_sess.run(None, {self._sig_in: tensor})
        except Exception as err:  # noqa: BLE001
            raise DenseVisualUnavailableError(type(err).__name__) from None
        pooled = np.asarray(outputs[1] if len(outputs) > 1 else outputs[0], dtype=np.float32)
        if pooled.ndim == 3:
            pooled = pooled.mean(axis=1)
        pooled = pooled / np.linalg.norm(pooled, axis=1, keepdims=True).clip(min=1e-12)
        sim_r = pooled @ self._ref_sig.T
        k_hub = min(10, int(self._ref_sig.shape[0]))
        hub = np.partition(sim_r, -k_hub, axis=1)[:, -k_hub:].mean(axis=1).astype(np.float32)
        return pooled.astype(np.float32), hub

    def index_clean_jpeg(self, clean_jpeg: bytes) -> DenseCatalogRecord:
        try:
            with Image.open(io.BytesIO(clean_jpeg)) as opened:
                im = opened.convert("RGB")
        except (*FILE_ERRORS, OSError, ValueError) as err:
            raise DenseVisualReadError(type(err).__name__) from None

        patches, attn, hub = self._encode_dino(im)
        fg = (attn / max(float(attn.max()), 1e-9)) * np.clip(1.0 - hub, 0.05, 1.0)
        k_keep = min(self._k_cat, int(fg.shape[0]))
        top_idx = np.argpartition(-fg, k_keep - 1)[:k_keep]
        p_keep = patches[top_idx]
        scales = np.max(np.abs(p_keep), axis=1, keepdims=True).clip(min=1e-8) / 127.0
        p_i8 = np.round(p_keep / scales).clip(-127, 127).astype(np.int8)
        weights = fg[top_idx]
        weights = (weights / max(float(weights.sum()), 1e-9)).astype(np.float16)

        w, h = im.size
        grid_side = round(fg.shape[0] ** 0.5)
        cat_fg_box = (
            fwhm_peak_box_px(fg.reshape(grid_side, grid_side), w, h, frac=0.35)
            if grid_side * grid_side == int(fg.shape[0])
            else None
        )
        sig_imgs = [im]
        if cat_fg_box is not None:
            sig_imgs.append(_sq_pad_135(im.crop(cat_fg_box)))
        sig_vecs, sig_hubs = self._encode_siglip_batch(sig_imgs)
        sig_full = np.ascontiguousarray(sig_vecs[0], dtype=np.float32)
        sig_fg = np.ascontiguousarray(sig_vecs[1], dtype=np.float32) if len(sig_vecs) > 1 else None
        return DenseCatalogRecord(
            patch_count=k_keep,
            patch_dim=int(p_keep.shape[1]),
            patches_i8=p_i8.tobytes(),
            scales_f16=scales.squeeze(1).astype(np.float16).tobytes(),
            hub_f16=hub[top_idx].astype(np.float16).tobytes(),
            weights_f16=weights.tobytes(),
            sig_full=sig_full.tobytes(),
            sig_full_hub=float(sig_hubs[0]),
            sig_fg=sig_fg.tobytes() if sig_fg is not None else None,
            sig_fg_hub=float(sig_hubs[1]) if len(sig_hubs) > 1 else None,
        )

    def prepare_query_bytes(self, raw: bytes) -> DenseQueryPhoto:
        try:
            photo = prepare(raw)
        except (*FILE_ERRORS, ValueError) as err:
            raise DenseVisualReadError(type(err).__name__) from None
        try:
            with Image.open(io.BytesIO(photo.full)) as opened:
                im = opened.convert("RGB")
        except (*FILE_ERRORS, OSError, ValueError) as err:
            raise DenseVisualReadError(type(err).__name__) from None
        patches, _, patch_hub = self._encode_dino(im)
        w, h = im.size
        return DenseQueryPhoto(
            clean_digest=sha256(photo.full).hexdigest(),
            clean_jpeg=photo.full,
            width=w,
            height=h,
            patches=patches,
            patch_hub=patch_hub,
        )

    def stage1_propose(
        self,
        query: DenseQueryPhoto,
        entries: Sequence[DenseCatalogEntry],
    ) -> list[DenseStage1Proposal]:
        n_entries = len(entries)
        if n_entries == 0:
            return []
        q_patches = query.patches
        q_hub = query.patch_hub
        n_p, q_dim = int(q_patches.shape[0]), int(q_patches.shape[1])
        grid_side = round(n_p**0.5)

        # группируем совместимые по (patch_count, patch_dim) записи каталога
        compatible = [
            i for i, e in enumerate(entries) if e.patch_dim == q_dim and e.patch_count > 0
        ]
        if not compatible:
            return []
        k_cat = entries[compatible[0]].patch_count
        compat_idxs = [i for i in compatible if entries[i].patch_count == k_cat]
        if not compat_idxs:
            return []

        m_top = max(8, k_cat // 3)
        s1_scores = np.empty(len(compat_idxs), dtype=np.float32)

        for s0 in range(0, len(compat_idxs), DENSE_CHUNK_SIZE):
            chunk_ids = compat_idxs[s0 : s0 + DENSE_CHUNK_SIZE]
            n_ch = len(chunk_ids)
            p_i8 = np.stack([entries[i].patches_i8 for i in chunk_ids], axis=0)
            sc = np.stack([entries[i].scales_f32 for i in chunk_ids], axis=0)
            c_hub = np.stack([entries[i].hub_f32 for i in chunk_ids], axis=0)
            c_w = np.stack([entries[i].weights_f32 for i in chunk_ids], axis=0)

            c_f = (p_i8.astype(np.float32) * sc).reshape(-1, q_dim)
            c_f /= np.linalg.norm(c_f, axis=1, keepdims=True).clip(min=1e-12)
            sim = (c_f @ q_patches.T).reshape(n_ch, k_cat, n_p)
            sim -= 0.55 * q_hub[None, None, :]
            mv = sim.max(axis=2) - 0.45 * c_hub
            k_part = min(m_top, k_cat)
            pi = np.argpartition(-mv, k_part - 1, axis=1)[:, :k_part]
            tv = np.take_along_axis(mv, pi, axis=1)
            tw = np.take_along_axis(c_w, pi, axis=1)
            s1_scores[s0 : s0 + n_ch] = (tv * tw).sum(axis=1) / np.maximum(tw.sum(axis=1), 1e-6)

        top_n = min(self._k_s2, len(compat_idxs))
        top_local = np.argsort(-s1_scores)[:top_n].tolist()
        top_entry_idxs = [compat_idxs[pos] for pos in top_local]

        # пересчитываем карту отклика только для top_k_s2 кандидатов и строим FWHM-рамки в запросе
        p_top = np.stack([entries[i].patches_i8 for i in top_entry_idxs], axis=0)
        sc_top = np.stack([entries[i].scales_f32 for i in top_entry_idxs], axis=0)
        hub_top = np.stack([entries[i].hub_f32 for i in top_entry_idxs], axis=0)
        c_top = (p_top.astype(np.float32) * sc_top).reshape(-1, q_dim)
        c_top /= np.linalg.norm(c_top, axis=1, keepdims=True).clip(min=1e-12)
        sim_top = (
            (c_top @ q_patches.T).reshape(len(top_entry_idxs), k_cat, n_p)
            - 0.55 * q_hub[None, None, :]
            - 0.45 * hub_top[:, :, None]
        )

        proposals: list[DenseStage1Proposal] = []
        k_resp = min(8, k_cat)
        for j, (loc_i, entry_i) in enumerate(zip(top_local, top_entry_idxs, strict=True)):
            box: tuple[int, int, int, int] | None = None
            if grid_side * grid_side == n_p:
                s_ci = np.maximum(sim_top[j], 0.0)
                resp = (
                    np.partition(s_ci, -k_resp, axis=0)[-k_resp:, :]
                    .mean(axis=0)
                    .reshape(grid_side, grid_side)
                )
                box = fwhm_peak_box_px(resp, query.width, query.height, frac=0.55)
            proposals.append(
                DenseStage1Proposal(
                    entry_idx=entry_i,
                    s1_score=float(s1_scores[loc_i]),
                    query_box=box,
                )
            )
        return proposals

    def stage2_verify(
        self,
        query: DenseQueryPhoto,
        proposals: Sequence[DenseStage1Proposal],
        entries: Sequence[DenseCatalogEntry],
    ) -> list[tuple[int, int, float]]:
        if not proposals:
            return []
        try:
            with Image.open(io.BytesIO(query.clean_jpeg)) as opened:
                full_im = opened.convert("RGB")
        except (*FILE_ERRORS, OSError, ValueError) as err:
            raise DenseVisualReadError(type(err).__name__) from None

        crops: list[Image.Image] = [full_im]
        box_to_idx: dict[tuple[int, int, int, int], int] = {}
        try:
            for prop in proposals:
                if prop.query_box is not None and prop.query_box not in box_to_idx:
                    box_to_idx[prop.query_box] = len(crops)
                    crops.append(_sq_pad_135(full_im.crop(prop.query_box)))
            q_vecs, q_hubs = self._encode_siglip_batch(crops)
        finally:
            crops.clear()

        scored: list[tuple[int, int, float]] = []
        for prop in proposals:
            ent = entries[prop.entry_idx]
            q_idxs = [0]
            if prop.query_box is not None and prop.query_box in box_to_idx:
                q_idxs.append(box_to_idx[prop.query_box])
            best_s = -1e9
            for qi in q_idxs:
                s_full = (
                    float(np.dot(q_vecs[qi], ent.sig_full))
                    - 0.5 * float(q_hubs[qi])
                    - 0.5 * ent.sig_full_hub
                )
                best_s = max(best_s, s_full)
                if ent.sig_fg is not None and ent.sig_fg_hub is not None:
                    s_fg = (
                        float(np.dot(q_vecs[qi], ent.sig_fg))
                        - 0.5 * float(q_hubs[qi])
                        - 0.5 * ent.sig_fg_hub
                    )
                    best_s = max(best_s, s_fg)
            scored.append((ent.listing_id, ent.photo_position, best_s))
        return scored


def _parse_dense_entry(row: Any) -> DenseCatalogEntry | None:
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
        return None
    k_cnt = int(row["patch_count"])
    p_dim = int(row["patch_dim"])
    if k_cnt <= 0 or p_dim <= 0:
        return None
    try:
        patches_i8 = np.frombuffer(bytes(row["patches_i8"]), dtype=np.int8).reshape(k_cnt, p_dim)
        scales_f32 = (
            np.frombuffer(bytes(row["scales_f16"]), dtype=np.float16)
            .astype(np.float32)
            .reshape(k_cnt, 1)
        )
        hub_f32 = (
            np.frombuffer(bytes(row["hub_f16"]), dtype=np.float16).astype(np.float32).reshape(k_cnt)
        )
        weights_f32 = (
            np.frombuffer(bytes(row["weights_f16"]), dtype=np.float16)
            .astype(np.float32)
            .reshape(k_cnt)
        )
        sig_full = np.frombuffer(bytes(row["sig_full"]), dtype=np.float32).copy()
        sig_fg_raw = row["sig_fg"]
        sig_fg = (
            np.frombuffer(bytes(sig_fg_raw), dtype=np.float32).copy()
            if sig_fg_raw is not None
            else None
        )
    except ValueError:
        return None
    return DenseCatalogEntry(
        object_key=str(row["object_key"]),
        listing_id=int(row["listing_id"]),
        photo_position=int(row["position"]),
        item=item,
        patch_count=k_cnt,
        patch_dim=p_dim,
        patches_i8=patches_i8.copy(),
        scales_f32=scales_f32,
        hub_f32=hub_f32,
        weights_f32=weights_f32,
        sig_full=sig_full,
        sig_full_hub=float(row["sig_full_hub"]),
        sig_fg=sig_fg,
        sig_fg_hub=float(row["sig_fg_hub"]) if row["sig_fg_hub"] is not None else None,
    )


async def load_dense_catalog(
    conn: AsyncConnection,
    backend: DenseV3Backend,
) -> list[DenseCatalogEntry]:
    """загружает актуальные разрешённые записи плотного индекса активных находок."""
    if not await conn.scalar(text("SELECT to_regclass('public.photo_dense_indexes') IS NOT NULL")):
        return []
    rows = (
        await conn.execute(
            text("""
                SELECT idx.object_key, lp.listing_id, lp.position,
                       idx.patch_count, idx.patch_dim,
                       idx.patches_i8, idx.scales_f16, idx.hub_f16, idx.weights_f16,
                       idx.sig_full, idx.sig_full_hub, idx.sig_fg, idx.sig_fg_hub,
                       l.id, l.author_id, l.title, l.place, l.storage, l.version,
                       l.status, l.found_on, l.inventoried_on, l.features, l.published_at,
                       l.kind, l.resolution, l.staff_confirmed, l.needs_check,
                       l.merged_into_id
                FROM photo_dense_indexes idx
                JOIN listing_photos lp ON lp.object_key = idx.object_key
                JOIN listings l ON l.id = lp.listing_id
                WHERE idx.model_version = :model_version
                  AND idx.siglip_model_version = :siglip_model_version
                  AND idx.index_version = :index_version
                  AND idx.photo_digest = lp.digest
                  AND lp.state = 'approved'
                  AND l.status = 'active'
                  AND l.kind = 'found'
                ORDER BY lp.listing_id ASC, lp.position ASC
            """),
            {
                "model_version": backend.model_version,
                "siglip_model_version": backend.siglip_model_version,
                "index_version": backend.index_version,
            },
        )
    ).mappings()

    entries: list[DenseCatalogEntry] = []
    for row in rows:
        parsed = _parse_dense_entry(row)
        if parsed is not None:
            entries.append(parsed)
    return entries


async def index_missing_dense(
    engine: AsyncEngine,
    store: Store,
    backend: DenseV3Backend,
    *,
    limit: int = 20,
) -> int:
    """фоновая индексация плотных патчей и csls-векторов активных разрешённых фото находок."""
    async with engine.connect() as conn:
        if not await conn.scalar(
            text("SELECT to_regclass('public.photo_dense_indexes') IS NOT NULL")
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
                        FROM listing_photos lp
                        JOIN listings l ON l.id = lp.listing_id
                        LEFT JOIN photo_dense_indexes idx ON idx.object_key = lp.object_key
                        WHERE lp.state = 'approved'
                          AND l.status = 'active'
                          AND l.kind = 'found'
                          AND (
                              idx.object_key IS NULL
                              OR idx.model_version <> :model_version
                              OR idx.siglip_model_version <> :siglip_model_version
                              OR idx.index_version <> :index_version
                              OR idx.photo_digest <> lp.digest
                          )
                        ORDER BY lp.listing_id DESC, lp.position ASC
                        LIMIT :limit
                    """),
                    {
                        "model_version": backend.model_version,
                        "siglip_model_version": backend.siglip_model_version,
                        "index_version": backend.index_version,
                        "limit": limit,
                    },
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
            rec = await asyncio.to_thread(backend.index_clean_jpeg, data)
        except (DenseVisualUnavailableError, DenseVisualReadError):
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
                text("""
                    INSERT INTO photo_dense_indexes(
                        object_key, model_version, siglip_model_version, index_version,
                        photo_digest, patch_count, patch_dim,
                        patches_i8, scales_f16, hub_f16, weights_f16,
                        sig_full, sig_full_hub, sig_fg, sig_fg_hub, indexed_at
                    )
                    VALUES (
                        :key, :mver, :sver, :iver,
                        :digest, :pcnt, :pdim,
                        :pi8, :sc, :hub, :w,
                        :sf, :sfh, :sfg, :sfgh, now()
                    )
                    ON CONFLICT (object_key) DO UPDATE SET
                        model_version = excluded.model_version,
                        siglip_model_version = excluded.siglip_model_version,
                        index_version = excluded.index_version,
                        photo_digest = excluded.photo_digest,
                        patch_count = excluded.patch_count,
                        patch_dim = excluded.patch_dim,
                        patches_i8 = excluded.patches_i8,
                        scales_f16 = excluded.scales_f16,
                        hub_f16 = excluded.hub_f16,
                        weights_f16 = excluded.weights_f16,
                        sig_full = excluded.sig_full,
                        sig_full_hub = excluded.sig_full_hub,
                        sig_fg = excluded.sig_fg,
                        sig_fg_hub = excluded.sig_fg_hub,
                        indexed_at = now()
                """),
                {
                    "key": object_key,
                    "mver": backend.model_version,
                    "sver": backend.siglip_model_version,
                    "iver": backend.index_version,
                    "digest": digest,
                    "pcnt": rec.patch_count,
                    "pdim": rec.patch_dim,
                    "pi8": rec.patches_i8,
                    "sc": rec.scales_f16,
                    "hub": rec.hub_f16,
                    "w": rec.weights_f16,
                    "sf": rec.sig_full,
                    "sfh": rec.sig_full_hub,
                    "sfg": rec.sig_fg,
                    "sfgh": rec.sig_fg_hub,
                },
            )
            indexed += 1
    return indexed
