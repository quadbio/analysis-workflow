"""Add new keys to a shared AnnData zarr store without touching anyone else's.

Two write paths, because the on-disk encoding has two shapes. Outside ``obs``/``var`` an addition is
a new child node. In ``obs``/``var`` the column set lives in the element's ``column-order`` attribute
and readers return only the columns listed there, so adding one rewrites the dataframe, re-read fresh
to carry forward columns added since. Concurrent mapping additions are safe; concurrent ``obs``/``var``
additions fail loudly (``KeyError``), never silently.
"""

import logging
from collections.abc import Iterable, Mapping

import zarr
from anndata import AnnData
from anndata.io import read_elem, write_elem

logger = logging.getLogger(__name__)

#: Slots whose additions are independent creates.
MAPPING_SLOTS = ("obsm", "varm", "layers", "obsp", "varp", "uns")

#: Slots stored as a dataframe, where the column set lives in a ``column-order`` attribute.
FRAME_SLOTS = ("obs", "var")

SLOTS = (*FRAME_SLOTS, *MAPPING_SLOTS)

#: Why a working object must not be consolidated.
CONSOLIDATED = (
    "{path} has consolidated metadata: anndata refuses to add to it, and keys written past anndata are invisible to "
    "readers. Rewrite it with adata.write_zarr(..., consolidate_metadata=False). Why: the analysis-workflow skill, "
    "references/storage.md, 'Consolidated metadata'."
)


def _in_memory(adata: AnnData) -> dict[str, set[str]]:
    keys = {"obs": set(adata.obs.columns), "var": set(adata.var.columns)}
    for slot in MAPPING_SLOTS:
        # anndata 0.13 lists a ``None`` key in ``layers`` standing for ``X``. It is not a layer.
        keys[slot] = {k for k in getattr(adata, slot) if k is not None}
    return keys


def keys_on_disk(path) -> dict[str, set[str]]:
    """What the store at ``path`` already holds, per slot. Reads metadata only, no data."""
    return slot_keys(zarr.open_group(str(path), mode="r"))


def slot_keys(root) -> dict[str, set[str]]:
    """The keys per slot of an open AnnData group, a Zarr store's or an ``.h5ad``'s (h5py): metadata only."""
    keys = {}
    for slot in FRAME_SLOTS:
        keys[slot] = set(root[slot].attrs.get("column-order", [])) if slot in root else set()
    for slot in MAPPING_SLOTS:
        keys[slot] = set(root[slot]) if slot in root else set()
    return keys


def _describe(value) -> str:
    shape = getattr(value, "shape", None)
    return f"shape {tuple(shape)}" if shape is not None else type(value).__name__


def _refuse_taken(path, slot: str, names: list[str], on_disk) -> None:
    """Raise if any of ``names`` is already in ``slot`` on disk; checked again just before writing it."""
    if taken := [k for k in names if k in on_disk]:
        raise KeyError(
            f"Already in {path}: {', '.join(f'{slot}[{k!r}]' for k in taken)}. Use another name, or make a new "
            "dated copy to change a key."
        )


def commit_adata(adata: AnnData, path, *, keys: Mapping[str, Iterable[str]], yes: bool = False) -> dict[str, list[str]]:
    """Write the ``keys`` of ``adata`` to the zarr store at ``path``, where none of them may exist yet.

    Dry run by default: with ``yes=False`` the additions are logged and nothing is written. Only the
    listed keys are written, so ``adata`` may also hold what you read.

    Parameters
    ----------
    keys
        The keys to add, per slot: ``{"obs": ["leiden_fine"], "obsm": ["X_scvi"]}``.

    Returns
    -------
    The keys written (or that would be written), per slot.

    Raises
    ------
    KeyError
        If a key is not in ``adata``, or is already in the store: changing a key means a new dated copy.
    ValueError
        If a slot is unknown, if the store has consolidated metadata, which would make the additions
        invisible to readers, or if another session is concurrently rewriting ``obs``/``var``.
    RuntimeError
        With ``yes=True`` outside a ``writes`` block for the store, where the write would leave no record.
    """
    from analysis_workflow import provenance  # it imports this module

    if unknown := set(keys) - set(SLOTS):
        raise ValueError(f"Unknown slot(s) {sorted(unknown)}; keys go in {', '.join(SLOTS)}.")
    root = zarr.open_group(str(path), mode="a")
    if root.metadata.consolidated_metadata is not None:
        raise ValueError(CONSOLIDATED.format(path=path))

    mine, theirs = _in_memory(adata), keys_on_disk(path)
    new = {slot: sorted(set(ks)) for slot, ks in keys.items() if ks}
    if provenance.KEY in new.get("uns", ()):
        raise ValueError(f"uns[{provenance.KEY!r}] holds the store's records of who wrote what; use another name.")
    if missing := [f"{slot}[{k!r}]" for slot, ks in new.items() for k in ks if k not in mine[slot]]:
        raise KeyError(f"Not in adata: {', '.join(missing)}.")
    for slot, names in new.items():
        _refuse_taken(path, slot, names, theirs[slot])

    lines = [f"  + {slot}[{k!r}]  {_describe(getattr(adata, slot)[k])}" for slot, ks in new.items() for k in ks]
    logger.info("Committing to %s:\n%s", path, "\n".join(lines) if lines else "  nothing to write")
    if not yes or not new:
        if not yes:
            logger.info("Dry run (yes=False): %s unchanged. Re-run with yes=True to write.", path)
        return new
    if not provenance.is_open(path):
        raise RuntimeError(
            f"Not inside a `writes` block for {path}. Put the write in `with writes(path):` (in a notebook, a cell "
            "starting with `%%writes path`), so the store records which task wrote these keys."
        )

    for slot, names in new.items():
        if slot in FRAME_SLOTS:
            # The column set lives in the parent's ``column-order``, so the element is rewritten.
            # Read it fresh first, to carry forward columns another session added since.
            try:
                frame = read_elem(root[slot])
            except KeyError as err:
                raise ValueError(
                    f"Could not read {slot!r} from {path}: another session is most likely "
                    "rewriting it right now. Nothing was written; re-run in a moment."
                ) from err
            _refuse_taken(path, slot, names, frame.columns)
            for key in names:
                frame[key] = getattr(adata, slot)[key]
            write_elem(root, slot, frame)
        else:
            _refuse_taken(path, slot, names, root[slot] if slot in root else ())
            for key in names:
                write_elem(root[slot], key, getattr(adata, slot)[key])

    logger.info("Committed to %s.", path)
    return new
