# Why the storage rules are what they are

**Zarr directory stores.** Each AnnData key is its own node, so adding yours touches nothing else. An `.h5ad` is
rewritten whole, and a zip store cannot take a key in place. Two settings keep a store additive: unconsolidated
metadata (below), and `anndata.settings.auto_shard_zarr_v3` off. How `commit_adata` writes: its module docstring.

**Consolidated metadata.** A zarr store may keep a copy of all its metadata in one place, which readers open
instead of each group. A key written after it is on disk but missing from that copy. anndata and SpatialData
consolidate by default.
- An AnnData working object is written with `consolidate_metadata=False`. anndata refuses to add a key to a
  consolidated store, and a key written past anndata would be invisible, so `writes` and `commit_adata` refuse one.
- A SpatialData store keeps its default. SpatialData finds elements through the copy but reads each table's keys
  directly: a new key in a table is seen at once, a new element once the copy is redone. `write_element` redoes
  it, and so does the end of a `writes` block.

**Shared objects** (working objects, SpatialData stores, anything other code loads) have no second copy and are read
by several sessions. Additions written onto freshly re-read state commute, so concurrent sessions cannot lose each
other's work; a removal cannot be expressed that way, hence the new dated copy. Everything else is rebuilt by a
committed script, so it needs no write machinery.

**Records of who wrote what.** A `writes` block notes in the store which task added which keys:
`uns["provenance"]` in an AnnData store, the root attribute `provenance` in a SpatialData store. Kept there, the
record is made by the write itself, travels with a copy of the store, and is seen by every worktree at once; a
list kept with each task would be none of these. A file of another format has nowhere to keep such a record, so
under `data/` it is untraced. How the block works, and what it does to a copy's records: the `provenance`
module's docstring.

**SpatialData stores.** Images, labels, points and shapes usually exist once: add an element under a new name
rather than replacing one. When a table lives in both a store and a working object, the repo's `AGENTS.md` says
which one is the source.
