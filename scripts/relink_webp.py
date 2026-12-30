#!/usr/bin/env python3
"""Re-host the stills that ImgChest stored under a `.webp` link.

Between 2026-12-29 and 2026-12-30 ImgChest began taking a link's extension from
the file's bytes instead of its name. Uploads were WebP bytes under a `.png`
name, so they started coming back as `.webp` links, which Mudae's `$ai` command
refuses. The same file is not reachable under `.png` (ImgChest answers 404), so
the only repair is a fresh upload.

`prepare_for_upload` now writes real PNGs. This fixes the rows added before
that: it downloads each `.webp` image, re-encodes it losslessly as PNG, uploads
it again and points the row at the new link. The thumbnail stays, because the
picture is the same.

Dry run by default. Nothing is deleted from ImgChest unless `--delete-old`.

    uv run python scripts/relink_webp.py
    uv run python scripts/relink_webp.py --apply --id 13468
    uv run python scripts/relink_webp.py --apply
"""

import argparse
import os
import sys
import tempfile
from pathlib import Path

import requests

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import db  # noqa: E402
import image_utils  # noqa: E402
import imgchest_utils  # noqa: E402
from remote_images import imgchest_filename  # noqa: E402

HEADERS = {"User-Agent": "Mozilla/5.0 (imgmanager maintenance)"}


def _candidates() -> list[dict]:
    rows = (
        db.get_connection()
        .execute(
            "SELECT ci.id, ci.url, ci.imgchest_post_id, ci.state, c.name"
            "  FROM custom_images ci JOIN characters c ON c.id = ci.character_id"
            " WHERE lower(ci.url) LIKE '%.webp' AND ci.purged_at IS NULL"
            " ORDER BY ci.id"
        )
        .fetchall()
    )
    return [dict(row) for row in rows]


def _relink(session: requests.Session, row: dict, delete_old: bool) -> str:
    response = session.get(row["url"], timeout=120)
    response.raise_for_status()
    with tempfile.TemporaryDirectory() as folder:
        source = os.path.join(folder, "image.webp")
        Path(source).write_bytes(response.content)
        prepared, error = image_utils.prepare_for_upload(source)
        if not prepared:
            raise RuntimeError(error)
        digest = image_utils.content_hash(prepared)
        result = imgchest_utils.upload_to_imgchest(
            prepared, upload_name=imgchest_filename(row["name"])
        )
    if not result or not result[1].lower().endswith(".png"):
        raise RuntimeError(f"ImgChest did not return a .png link: {result}")
    _, new_url, post_id = result

    with db.transaction() as conn:
        updated = conn.execute(
            "UPDATE custom_images SET url = ?, imgchest_post_id = ?, content_hash = ?"
            " WHERE id = ? AND url = ?",
            (new_url, post_id, digest, row["id"], row["url"]),
        ).rowcount
    if not updated:
        raise RuntimeError("the row changed underneath; new upload left unused: " + new_url)

    if delete_old and row["imgchest_post_id"]:
        imgchest_utils.delete_imgchest_post(row["imgchest_post_id"])
    return new_url


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Re-upload and update the rows")
    parser.add_argument("--id", type=int, action="append", help="Only this image (repeatable)")
    parser.add_argument(
        "--delete-old", action="store_true", help="Also delete the old `.webp` post on ImgChest"
    )
    args = parser.parse_args()

    print(f"database: {db.database_path()}")
    session = requests.Session()
    session.headers.update(HEADERS)
    rows = [row for row in _candidates() if not args.id or row["id"] in args.id]

    failed = 0
    for row in rows:
        label = f"#{row['id']} {row['name']} ({row['state']}) {row['url']}"
        if not args.apply:
            print(f"  would relink {label}")
            continue
        try:
            print(f"  relinked {label} -> {_relink(session, row, args.delete_old)}")
        except Exception as exc:  # noqa: BLE001 -- report and carry on with the rest
            failed += 1
            print(f"  FAILED {label}: {exc}")

    verb = "relinked" if args.apply else "to relink"
    print(f"{len(rows) - failed} {verb}, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
