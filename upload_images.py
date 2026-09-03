"""Upload all 61 hero images and trigger publish create."""
import json, time
from pathlib import Path
from mercado_ops.meli.category_api import upload_picture
from mercado_ops.runtime.publish_draft_store import read_draft, write_draft

WS = Path("mercado-ops/workspace")
STORE = "jingjing-mlc"
PK = "girls-briefs-pattern-variants"

# Read draft
draft = read_draft(STORE, PK, workspace_dir=str(WS))
media_assets = draft.get("media_assets", [])

# Upload images
print(f"Uploading {len(media_assets)} images...")
picture_uploads = []
for i, ma in enumerate(media_assets):
    src = ma["source_path"]
    fname = Path(src).name
    vk = ma.get("variant_key", "")
    print(f"  [{i+1}/{len(media_assets)}] {fname}", end="", flush=True)
    t0 = time.time()
    try:
        result = upload_picture(src, WS, STORE)
        pid = result.get("id", "")
        print(f"  {pid} ({time.time()-t0:.1f}s)")
        picture_uploads.append({
            "source_path": src,
            "picture_id": pid,
            "variant_key": vk,
        })
    except Exception as e:
        print(f"  FAIL: {e}")
        raise

# Save uploads to draft
draft["picture_uploads"] = picture_uploads
write_draft(STORE, PK, draft, workspace_dir=str(WS))
print(f"\n✅ All {len(picture_uploads)} images uploaded and saved to draft")
