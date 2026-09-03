"""Raw ingest stage for product-ingest.

Responsible for:
  - Scanning raw product directories
  - Identifying product/group/leaf scopes
  - Detecting degenerate layouts (group-direct-image, root-direct-image)

Formal input semantics:
  - product: CLI input root directory
  - group: first-level subdirectory under input root
  - leaf: innermost directory directly containing images under a group

Lifetime rule:
  - Raw directories are read exactly once in this stage.
  - Downstream stages (media pipeline, manifest builder) consume
    the output scope tree and metadata-scan.json, NOT the raw dirs.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

# Supported image extensions for scope detection
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}

# Candidate document extensions for metadata
# (defined here for scope detection; actual reading is in document_readers.py)
CANDIDATE_DOC_EXTENSIONS = {".md", ".txt", ".docx"}

# Items excluded from scope recognition
_EXCLUDED_NAMES = {".DS_Store", ".git", ".gitkeep", ".svn", "__pycache__"}

# All content-bearing extensions for scope viability check
_CONTENT_EXTENSIONS = IMAGE_EXTENSIONS | CANDIDATE_DOC_EXTENSIONS


@dataclass
class LeafScope:
    """A leaf scope — the innermost directory containing images."""
    name: str
    path: Path
    is_synthetic: bool = False


@dataclass
class GroupScope:
    """A group scope — a first-level subdirectory under product."""
    name: str
    path: Path
    leaves: list[LeafScope] = field(default_factory=list)
    is_synthetic: bool = False


@dataclass
class ScopeTree:
    """Complete scope tree for one product input directory."""
    product_name: str
    product_path: Path
    groups: list[GroupScope] = field(default_factory=list)


def _is_hidden(path: Path) -> bool:
    """Return True if the path's name starts with '.' or is an excluded name."""
    return path.name.startswith(".") or path.name in _EXCLUDED_NAMES


def _has_images(dir_path: Path) -> bool:
    """Return True if directory directly contains image files, not via subdirs."""
    if not dir_path.is_dir():
        return False
    try:
        for entry in dir_path.iterdir():
            if entry.is_file() and entry.suffix.lower() in IMAGE_EXTENSIONS:
                return True
    except PermissionError:
        return False
    return False


def _has_content(dir_path: Path) -> bool:
    """Return True if directory has any content-bearing file (image or doc)."""
    if not dir_path.is_dir():
        return False
    try:
        for entry in dir_path.iterdir():
            if entry.is_file() and entry.suffix.lower() in _CONTENT_EXTENSIONS:
                return True
    except PermissionError:
        return False
    return False


def _find_leaf_dirs(group_path: Path) -> list[Path]:
    """Find all leaf directories under a group, at any depth.

    A leaf is a directory that:
      1. Is NOT hidden/excluded
      2. Directly contains at least one image file
         (doc-only directories are NOT leaves — they are metadata sources
          at the group scope level)
      3. Has no subdirectory that also directly contains images
         (i.e. it's the innermost image-containing directory at any depth)

    If group itself directly contains images AND has no deeper
    image-containing subdirectories, the group returns itself
    as the sole leaf (group-direct-image degenerate rule).
    """

    def _collect_all_image_dirs(directory: Path) -> list[Path]:
        """Recursively collect all descendant dirs directly containing images."""
        result: list[Path] = []
        try:
            for entry in sorted(directory.iterdir()):
                if not entry.is_dir() or _is_hidden(entry):
                    continue
                if entry.name.startswith("."):
                    continue
                if _has_images(entry):
                    result.append(entry)
                # Recurse deeper regardless — innermost filtering happens later
                result.extend(_collect_all_image_dirs(entry))
        except PermissionError:
            pass
        return result

    all_image_dirs = _collect_all_image_dirs(group_path)

    # Group-direct-image degenerate: group has images but no deeper dirs do
    if not all_image_dirs and _has_images(group_path):
        return [group_path]

    # Filter: keep only innermost dirs (no child directly contains images)
    leaves: list[Path] = []
    for d in all_image_dirs:
        has_deeper_images = any(
            child for child in d.iterdir()
            if child.is_dir() and not _is_hidden(child) and _has_images(child)
        )
        if not has_deeper_images:
            leaves.append(d)

    return sorted(leaves)


def scan_scopes(input_path: Path) -> ScopeTree:
    """Scan input directory and return product/group/leaf scope tree.

    Args:
        input_path: Root directory of product images/docs.

    Returns:
        ScopeTree with product, groups, and leaves identified.

    Raises:
        ValueError: If input_path doesn't exist or isn't a directory.
    """
    if not input_path.exists():
        raise ValueError(f"Input path does not exist: {input_path}")
    if not input_path.is_dir():
        raise ValueError(f"Input path is not a directory: {input_path}")

    product_name = input_path.name
    groups: list[GroupScope] = []

    # ── Root-direct-image check ──
    # If root has direct images and no image-bearing groups exist,
    # generate a synthetic group-1/leaf-1 alongside any doc-only groups.
    root_has_direct_images = _has_images(input_path)
    image_groups_exist = any(
        d for d in sorted(input_path.iterdir())
        if d.is_dir() and not _is_hidden(d)
        and (_find_leaf_dirs(d) or _has_images(d))
    )
    needs_synthetic_root_leaf = root_has_direct_images and not image_groups_exist

    # ── Standard: scan first-level directories as groups ──
    for d in sorted(input_path.iterdir()):
        if not d.is_dir() or _is_hidden(d):
            continue

        leaf_dirs = _find_leaf_dirs(d)
        has_direct_images = _has_images(d)
        has_direct_docs = _has_content(d)

        if not leaf_dirs and not has_direct_images and not has_direct_docs:
            # No viable content at all under this directory — skip
            continue

        leaves: list[LeafScope] = []
        for leaf_path in leaf_dirs:
            is_synthetic = leaf_path == d  # group-direct-image degenerate
            leaves.append(
                LeafScope(
                    name=leaf_path.name,
                    path=leaf_path,
                    is_synthetic=is_synthetic,
                )
            )

        groups.append(
            GroupScope(
                name=d.name,
                path=d,
                leaves=leaves,
            )
        )

    # ── Add synthetic root leaf if needed (root-direct-image degenerate) ──
    # This ensures root-level images are represented even when doc-only
    # groups exist but no image-bearing groups.
    if needs_synthetic_root_leaf:
        synth = GroupScope(
            name="group-1",
            path=input_path,
            is_synthetic=True,
            leaves=[LeafScope(name="leaf-1", path=input_path, is_synthetic=True)],
        )
        groups.insert(0, synth)  # synthetic group first, then real groups

    return ScopeTree(
        product_name=product_name,
        product_path=input_path,
        groups=groups,
    )


# ── Document scanning ──


def scan_scope_documents(scope_path: Path) -> list[dict]:
    """Collect and read all candidate documents in a scope directory."""
    from document_readers import collect_candidates
    return collect_candidates(scope_path)


def build_metadata_scan(
    scopes: ScopeTree,
    run_id: str,
) -> dict:
    """Build the metadata-scan.json structure from a ScopeTree.

    For each scope (product, group, leaf), scans the directory for
    candidate .md/.txt/.docx files and reads them.

    Returns a dict suitable for JSON serialization as metadata-scan.json.
    """
    # Product-level candidates
    product_candidates = scan_scope_documents(scopes.product_path)

    # Group-level candidates
    groups_data: list[dict] = []
    for g in scopes.groups:
        group_candidates = scan_scope_documents(g.path) if not g.is_synthetic else []

        leaves_data: list[dict] = []
        for leaf in g.leaves:
            leaf_candidates = scan_scope_documents(leaf.path) if not leaf.is_synthetic else []
            leaves_data.append({
                "name": leaf.name,
                "path": str(leaf.path),
                "is_synthetic": leaf.is_synthetic,
                "candidates": leaf_candidates,
            })

        groups_data.append({
            "name": g.name,
            "path": str(g.path),
            "is_synthetic": g.is_synthetic,
            "candidates": group_candidates,
            "leaves": leaves_data,
        })

    return {
        "source_input_root": str(scopes.product_path),
        "run_id": run_id,
        "scopes": {
            "product": {
                "name": scopes.product_name,
                "path": str(scopes.product_path),
                "candidates": product_candidates,
            },
            "groups": groups_data,
        },
    }
