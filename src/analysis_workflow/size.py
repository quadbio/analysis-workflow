"""How much memory each part of an AnnData takes: the input to the size test for a write-back."""

import logging
from collections.abc import Mapping
from typing import Any, Literal

import numpy as np
import pandas as pd
from anndata import AnnData
from scipy.sparse import issparse

logger = logging.getLogger(__name__)

Unit = Literal["bytes", "KB", "MB", "GB"]

_DIVISORS = {"bytes": 1, "kb": 1024, "mb": 1024**2, "gb": 1024**3}


def _get_array_size(array: Any, unit: Unit = "bytes") -> float:
    """Memory size of a NumPy array, SciPy sparse matrix or pandas DataFrame, in ``unit``."""
    if isinstance(array, np.ndarray):
        size_in_bytes = array.nbytes
    elif issparse(array):
        size_in_bytes = sum(
            getattr(array, attr).nbytes for attr in ("data", "indices", "indptr", "row", "col") if hasattr(array, attr)
        )
        if size_in_bytes == 0:
            size_in_bytes = array.nnz * array.dtype.itemsize
    elif isinstance(array, pd.DataFrame):
        size_in_bytes = array.memory_usage(deep=True).sum()
    else:
        raise TypeError(f"Unsupported type: {type(array).__name__}")

    if unit.lower() not in _DIVISORS:
        raise ValueError(f"Invalid unit '{unit}'. Choose from 'bytes', 'KB', 'MB', 'GB'.")
    return size_in_bytes / _DIVISORS[unit.lower()]


def _get_mapping_size(mapping: Mapping, unit: Unit, path: str) -> float:
    """Summed size of the values of ``mapping``, nested mappings included; warns about values it cannot measure."""
    size = 0.0
    for key, value in mapping.items():
        if isinstance(value, Mapping):
            size += _get_mapping_size(value, unit, f"{path}/{key}")
        elif isinstance(value, np.ndarray | pd.DataFrame) or issparse(value):
            size += _get_array_size(value, unit)
        elif value is not None and not np.isscalar(value):
            logger.warning("%s/%s is not measured: %s", path, key, type(value).__name__)
    return size


def analyze_anndata_size(adata: AnnData, unit: Unit = "GB", *, log_result: bool = True) -> dict[str, float]:
    """Memory footprint of each component of ``adata``.

    Covers ``X``, ``obs``, ``var``, ``obsm``, ``varm``, ``obsp``, ``varp``, ``layers``, ``uns``
    and ``raw``. Dense, sparse and dataframe values are measured, at any depth of ``uns``; scalars
    count as 0, and so does anything else (e.g. dask arrays), with a warning.

    Parameters
    ----------
    adata
        AnnData object to analyze.
    unit
        Unit for the returned sizes.
    log_result
        Whether to log the result at INFO level.

    Returns
    -------
    Component name to size in ``unit``.
    """
    sizes: dict[str, float] = {
        "X": _get_array_size(adata.X, unit) if adata.X is not None else 0.0,
        "obs": _get_array_size(adata.obs, unit),
        "var": _get_array_size(adata.var, unit),
    }
    for slot in ("obsm", "varm", "obsp", "varp", "layers", "uns"):
        # anndata >= 0.13 lists X as the layer None
        values = {key: value for key, value in getattr(adata, slot).items() if key is not None}
        sizes[slot] = _get_mapping_size(values, unit, slot)

    raw = adata.raw
    sizes["raw"] = (
        0.0
        if raw is None
        else (_get_array_size(raw.X, unit) if raw.X is not None else 0.0)
        + _get_array_size(raw.var, unit)
        + _get_mapping_size(raw.varm, unit, "raw/varm")
    )

    if log_result:
        logger.info("AnnData memory usage: %.2f %s total", sum(sizes.values()), unit.upper())
        for component, size in sizes.items():
            if size > 0:
                logger.info("  %s: %.2f %s", component, size, unit.upper())
    return sizes
