"""Custom images: adding them, ordering them, and moderating them.

The heart of the app. A custom image is one a visitor added to a character, as
opposed to the default portrait, and every route here operates on a set of them.

Moderation is built on one property of the storage: nothing ever deletes from
ImgChest, so a "removed" image is still live at its URL forever. That makes
remove and restore symmetric and cheap, and it is why removal is soft and
scoped to the owner, hiding is per-viewer, and reporting needs two distinct
reporters before anything happens to someone else's image.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from flask import Blueprint, jsonify, request

import accent_extract
import db
import identity
import logs
import tempfiles
import thumbnails
from image_utils import (
    content_hash,
    detect_format,
    is_animated,
    legacy_content_hash,
    prepare_for_upload,
    read_image_dimensions,
    validate_image_file,
)
from imgchest_utils import (
    ImgChestError,
    delete_imgchest_file,
    delete_imgchest_post,
    fetch_imgchest_post,
    file_id_from_url,
    upload_to_imgchest,
)
from ratelimit import rate_limited
from remote_images import (
    MAX_FILE_SIZE,
    MAX_IMPORT_URLS,
    _dedupe_import_urls_preserve_order,
    _fetch_image_from_url_for_import,
    imgchest_filename,
)
from validation import validate_character_name

log = logs.get(__name__)
customs_bp = Blueprint("customs", __name__)


@dataclass
class _UploadOutcome:
    """What one upload produced.

    Exactly one of `direct_link`, `error` and `duplicate` is meaningful: a link
    on success, a message on failure, or the copy already here when the bytes
    were recognised and the upload was refused.
    """

    direct_link: str | None = None
    error: str | None = None
    dimensions: tuple[int, int] | None = None
    post_id: str | None = None
    content_hash: str | None = None
    duplicate: dict | None = None
    also_on: list = field(default_factory=list)


def _run_single_custom_upload_from_temp(
    temp_path,
    display_filename,
    upload_name=None,
    *,
    char_name=None,
    allow_duplicates=False,
):
    """Validate, convert, fingerprint and upload one temp file to ImgChest.

    The fingerprint is taken from the bytes we are about to send -- the
    normalised PNG, not the raw upload. That is deliberate: it is the same
    value the backfill gets by downloading the image again later, whereas
    hashing the raw upload would be unmatchable once the original is gone.

    A same-character duplicate returns `_UploadOutcome(duplicate=...)` and never
    reaches ImgChest, because a post whose only image is a duplicate cannot be
    deleted there. Removes temp files when done, including on that path.
    """
    conversion_created_new_file = False
    final_path = temp_path
    try:
        file_size = os.path.getsize(temp_path)
        file_size_mb = file_size / (1024 * 1024)
        log.debug("upload.received", filename=display_filename, size_mb=round(file_size_mb, 2))

        if file_size > MAX_FILE_SIZE:
            log.warning(
                "upload.rejected",
                filename=display_filename,
                reason="too_large",
                size_mb=round(file_size_mb, 2),
            )
            if os.path.exists(temp_path):
                os.remove(temp_path)
            limit_mb = MAX_FILE_SIZE / (1024 * 1024)
            return _UploadOutcome(
                error=(
                    f"{display_filename}: File is {file_size_mb:.2f} MB; "
                    f"maximum allowed is {limit_mb:.0f} MB."
                )
            )

        ok, val_err = validate_image_file(temp_path)
        if not ok:
            if os.path.exists(temp_path):
                os.remove(temp_path)
            return _UploadOutcome(error=f"{display_filename}: {val_err}")

        # Animated GIFs pass through: re-encoding them costs the animation, which
        # is usually the reason the image was chosen. Everything else is
        # normalised, decided by the file's own bytes rather than its name.
        if detect_format(temp_path) == "GIF" and is_animated(temp_path):
            log.debug("upload.kept_as_is", filename=display_filename, reason="animated_gif")
        else:
            prepared_path, convert_error = prepare_for_upload(temp_path)
            if prepared_path:
                conversion_created_new_file = prepared_path != temp_path
                final_path = prepared_path
                log.debug("upload.prepared", filename=display_filename)
            else:
                err_msg = f"{display_filename}: {convert_error or 'Could not process image'}"
                log.warning(
                    "upload.rejected", filename=display_filename, reason="preparation_failed"
                )
                if os.path.exists(temp_path):
                    os.remove(temp_path)
                return _UploadOutcome(error=err_msg)

        final_size = os.path.getsize(final_path)
        if final_size > MAX_FILE_SIZE:
            final_mb = final_size / (1024 * 1024)
            limit_mb = MAX_FILE_SIZE / (1024 * 1024)
            log.warning(
                "upload.rejected",
                filename=display_filename,
                reason="too_large_after_processing",
                bytes=final_size,
            )
            return _UploadOutcome(
                error=(
                    f"{display_filename}: After processing the file is {final_mb:.2f} MB, "
                    f"which exceeds ImgChest's limit of {limit_mb:.0f} MB."
                )
            )

        # The duplicate check sits here: after normalisation, so the fingerprint
        # matches a backfilled one, and before the upload, so a refused copy is
        # never orphaned on ImgChest.
        digest = content_hash(final_path)
        # Images added while uploads were WebP are known by that encoding's
        # hash, or by the original file's own when it already was a WebP.
        older = (
            [content_hash(temp_path), legacy_content_hash(final_path)]
            if conversion_created_new_file
            else []
        )
        blocked, elsewhere = _find_duplicate(char_name, [digest, *older], allow_duplicates)
        if blocked:
            return _UploadOutcome(content_hash=digest, duplicate=blocked, also_on=elsewhere)

        # Measured here because the file is already on disk; the alternative is
        # every browser rediscovering it by downloading the image, which is what
        # made the gallery reflow as it loaded.
        dimensions = read_image_dimensions(final_path)

        try:
            log.debug("upload.sending", filename=display_filename)
            result = upload_to_imgchest(final_path, upload_name=upload_name)
            if result:
                post_link, direct_link, post_id = result
                log.info("upload.succeeded", filename=display_filename)
                return _UploadOutcome(
                    direct_link=direct_link,
                    dimensions=dimensions,
                    post_id=post_id,
                    content_hash=digest,
                    also_on=elsewhere,
                )
            log.warning("upload.failed", filename=display_filename, reason="imgchest_no_result")
            return _UploadOutcome(
                error=(
                    f"{display_filename}: Image host did not return a link (unexpected). Try again."
                )
            )
        except ImgChestError as e:
            log.warning(
                "upload.failed", filename=display_filename, reason="imgchest_error", error=str(e)
            )
            return _UploadOutcome(error=str(e))
        except Exception as e:
            log.exception("upload.failed", filename=display_filename, reason="unexpected")
            return _UploadOutcome(error=f"Error uploading {display_filename}: {str(e)}")
    finally:
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
                log.debug("upload.temp_removed", path=temp_path)
            except Exception as cleanup_e:
                log.warning("upload.temp_orphaned", path=temp_path, error=str(cleanup_e))
        if conversion_created_new_file and os.path.exists(final_path):
            try:
                os.remove(final_path)
                log.debug("upload.temp_removed", path=final_path)
            except Exception as cleanup_e:
                log.warning("upload.temp_orphaned", path=final_path, error=str(cleanup_e))


def _allow_duplicates(value) -> bool:
    """Whether the caller explicitly chose to add a copy anyway.

    Accepts the shapes a form field or JSON body actually arrive in. Anything
    else -- missing, empty, "0" -- means no, because the safe default for a
    duplicate is to stop.
    """
    return str(value or "").strip().lower() in {"1", "true", "yes", "on"}


def _add_summary(added: int, skipped: int) -> str:
    """One line for the toast: what landed, and what was already here."""
    parts = []
    if added:
        parts.append(f"{added} image{'s' if added != 1 else ''} added")
    if skipped:
        parts.append(f"{skipped} already in this gallery")
    return ", ".join(parts) or "Nothing to add"


def _dedupe_matches(matches: list[dict]) -> list[dict]:
    """The same row can match several files in a batch; report it once."""
    seen = set()
    out = []
    for match in matches:
        if match["id"] in seen:
            continue
        seen.add(match["id"])
        out.append(match)
    return out


def _find_duplicate(char_name, digests, allow_duplicates):
    """The same picture, already here? Returns (blocked, also_on).

    One lookup per fingerprint against the whole library, then split: a match on
    *this* character blocks (unless the caller overrode it), and a match
    elsewhere is only a note, because the same art on a second character is
    usually deliberate.

    The digests are of the file as it is stored now or would have been before,
    so this catches the same picture added twice -- not a re-encoded or resized
    copy. That is the documented scope; see DECISIONS.md, "Uploading the same picture twice".
    """
    digests = [digest for digest in dict.fromkeys(digests) if digest]
    if not digests or not char_name:
        return None, []
    matches = _dedupe_matches(
        [match for digest in digests for match in db.find_images_by_content_hash(digest)]
    )
    wanted = char_name.casefold()
    same = [m for m in matches if (m["character"] or "").casefold() == wanted]
    elsewhere = [m for m in matches if (m["character"] or "").casefold() != wanted]
    if same and not allow_duplicates:
        return same[0], elsewhere
    return None, elsewhere


@customs_bp.route("/api/customs", methods=["GET"])
def list_customs():
    """One page of the browse-customs list, searched and sorted server-side.

    The client used to hold the whole library in memory and filter it there,
    which is both wasteful now and unworkable later: the roster is meant to grow
    to tens of thousands of characters, at which point client-side filtering
    stops being an option.
    """
    args = request.args
    try:
        page = int(args.get("page", 1))
        per_page = int(args.get("per_page", 20))
    except ValueError:
        return jsonify({"error": "page and per_page must be integers"}), 400

    sort = args.get("sort", "recent")
    if sort not in db.CUSTOMS_SORT_KEYS:
        return jsonify({"error": f"sort must be one of: {', '.join(db.CUSTOMS_SORT_KEYS)}"}), 400

    try:
        return jsonify(
            db.list_characters_with_customs(
                query=args.get("q", ""),
                mode="series" if args.get("by") == "series" else "name",
                sort=sort,
                page=page,
                per_page=per_page,
            )
        )
    except Exception:
        log.exception("customs.list_failed")
        return jsonify({"error": "Could not load the gallery."}), 500


@customs_bp.route("/api/custom-image", methods=["POST"])
@identity.require_signed_in
@rate_limited("upload")
def add_custom_image():
    try:
        if "character_name" not in request.form:
            return jsonify({"error": "Character name is required"}), 400

        char_name = request.form["character_name"].strip()
        ok, err = validate_character_name(char_name)
        if not ok:
            return jsonify({"error": err}), 400
        allow_duplicates = _allow_duplicates(request.form.get("allow_duplicates"))

        # Handle multiple files
        files = request.files.getlist("files")
        # If no 'files' list, check for single 'file'
        if not files and "file" in request.files:
            files = [request.files["file"]]

        if not files or (len(files) == 1 and files[0].filename == ""):
            return jsonify({"error": "No files selected"}), 400

        file_count = len([f for f in files if f.filename])
        log.info("upload.batch_started", character=char_name, files=file_count)

        uploaded_links = []
        uploaded_dimensions = {}
        uploaded_post_ids = {}
        uploaded_hashes = {}
        duplicates = []
        also_on = []
        errors = []
        processed = 0
        # Numbering continues from every image this character has ever had, not
        # just the ones still showing, so a removal cannot free a number for
        # reuse. See db.count_custom_images_ever.
        next_index = db.count_custom_images_ever(char_name) + 1

        for file in files:
            fn = file.filename
            if not fn:
                continue

            processed += 1
            log.debug(
                "upload.batch_progress",
                character=char_name,
                index=processed,
                total=file_count,
                filename=fn,
            )

            temp_path = tempfiles.reserve("custom", fn)
            file.save(temp_path)

            # The helper fingerprints the stored bytes and refuses a duplicate
            # before it reaches ImgChest, where it would be undeletable alone.
            outcome = _run_single_custom_upload_from_temp(
                temp_path,
                fn,
                upload_name=imgchest_filename(char_name, next_index),
                char_name=char_name,
                allow_duplicates=allow_duplicates,
            )
            also_on.extend(outcome.also_on)
            if outcome.duplicate:
                duplicates.append(
                    {"filename": fn, "existing": outcome.duplicate, "also_on": outcome.also_on}
                )
                log.info(
                    "upload.duplicate_skipped",
                    character=char_name,
                    index=processed,
                    filename=fn,
                    existing_id=outcome.duplicate["id"],
                )
                continue

            if outcome.direct_link:
                next_index += 1
                direct_link = outcome.direct_link
                uploaded_links.append(direct_link)
                if outcome.dimensions:
                    uploaded_dimensions[direct_link] = outcome.dimensions
                if outcome.post_id:
                    uploaded_post_ids[direct_link] = outcome.post_id
                if outcome.content_hash:
                    uploaded_hashes[direct_link] = outcome.content_hash
                log.debug("upload.batch_item_ok", character=char_name, index=processed, filename=fn)
            else:
                errors.append(outcome.error or "Unknown error")
                log.info(
                    "upload.batch_item_failed", character=char_name, index=processed, filename=fn
                )

        log.info(
            "upload.batch_finished",
            character=char_name,
            succeeded=len(uploaded_links),
            duplicates=len(duplicates),
            failed=len(errors),
        )
        if not uploaded_links and not duplicates:
            main_error = errors[0] if errors else "No files were successfully uploaded"
            return jsonify({"error": main_error, "details": errors}), 500

        if uploaded_links:
            db.add_custom_images(
                char_name,
                uploaded_links,
                added_by=identity.current_identity().id,
                dimensions=uploaded_dimensions,
                post_ids=uploaded_post_ids,
                content_hashes=uploaded_hashes,
            )
            db.update_last_modified(char_name)
            log.info("customs.added", character=char_name, count=len(uploaded_links))

        return jsonify(
            {
                "success": True,
                "message": _add_summary(len(uploaded_links), len(duplicates)),
                "links": uploaded_links,
                "errors": errors,
                "duplicates": duplicates,
                "also_on": _dedupe_matches(also_on),
            }
        )
    except Exception:
        log.exception("customs.add_failed")
        return jsonify({"error": "Could not add the image. Try again in a moment."}), 500


@customs_bp.route("/api/import-custom-images-from-urls", methods=["POST"])
@identity.require_signed_in
@rate_limited("import_urls")
def import_custom_images_from_urls():
    """Fetch image URLs server-side (drag-from-web: Pinterest, etc.) and add as custom images."""
    try:
        data = request.get_json(silent=True) or {}
        char_name = (data.get("character_name") or "").strip()
        ok, err = validate_character_name(char_name)
        if not ok:
            return jsonify({"error": err}), 400
        urls = data.get("urls")
        if not isinstance(urls, list) or not urls:
            return jsonify({"error": "urls must be a non-empty array"}), 400
        urls = [str(u).strip() for u in urls if u]
        urls = _dedupe_import_urls_preserve_order(urls)[:MAX_IMPORT_URLS]
        if not urls:
            return jsonify({"error": "No valid URLs"}), 400
        allow_duplicates = _allow_duplicates(data.get("allow_duplicates"))

        uploaded_links = []
        uploaded_dimensions = {}
        uploaded_post_ids = {}
        uploaded_hashes = {}
        duplicates = []
        also_on = []
        errors = []
        next_index = db.count_custom_images_ever(char_name) + 1
        for idx, url in enumerate(urls):
            log.debug("import.fetching", index=idx + 1, total=len(urls), url=url[:200])
            try:
                temp_path, display_filename = _fetch_image_from_url_for_import(url)
            except ValueError as e:
                errors.append(f"{url}: {e}")
                continue
            except Exception as e:
                errors.append(f"{url}: {str(e)}")
                continue

            outcome = _run_single_custom_upload_from_temp(
                temp_path,
                display_filename,
                upload_name=imgchest_filename(char_name, next_index),
                char_name=char_name,
                allow_duplicates=allow_duplicates,
            )
            also_on.extend(outcome.also_on)
            if outcome.duplicate:
                duplicates.append(
                    {
                        "url": url,
                        "filename": display_filename,
                        "existing": outcome.duplicate,
                        "also_on": outcome.also_on,
                    }
                )
                log.info(
                    "import.duplicate_skipped",
                    character=char_name,
                    index=idx + 1,
                    existing_id=outcome.duplicate["id"],
                )
                continue

            if outcome.direct_link:
                next_index += 1
                direct_link = outcome.direct_link
                uploaded_links.append(direct_link)
                if outcome.dimensions:
                    uploaded_dimensions[direct_link] = outcome.dimensions
                if outcome.post_id:
                    uploaded_post_ids[direct_link] = outcome.post_id
                if outcome.content_hash:
                    uploaded_hashes[direct_link] = outcome.content_hash
            else:
                errors.append(outcome.error or "Unknown error")

        log.info(
            "import.batch_finished",
            character=char_name,
            succeeded=len(uploaded_links),
            duplicates=len(duplicates),
            failed=len(errors),
        )
        if not uploaded_links and not duplicates:
            main_error = errors[0] if errors else "No images were imported"
            return jsonify({"error": main_error, "details": errors}), 500

        if uploaded_links:
            db.add_custom_images(
                char_name,
                uploaded_links,
                added_by=identity.current_identity().id,
                dimensions=uploaded_dimensions,
                post_ids=uploaded_post_ids,
                content_hashes=uploaded_hashes,
            )
            db.update_last_modified(char_name)
            log.info(
                "customs.added", character=char_name, count=len(uploaded_links), source="url_import"
            )

        return jsonify(
            {
                "success": True,
                "message": _add_summary(len(uploaded_links), len(duplicates)),
                "links": uploaded_links,
                "errors": errors,
                "duplicates": duplicates,
                "also_on": _dedupe_matches(also_on),
            }
        )
    except Exception:
        log.exception("import.failed")
        return jsonify({"error": "Could not import those images. Try again in a moment."}), 500


@customs_bp.route("/api/custom-image/<path:char_name>", methods=["GET"])
def get_custom_images(char_name):
    """Active images for one character, annotated for the caller.

    Each entry carries `is_mine` and `hidden` because both are per-viewer: the
    client cannot work either out on its own, and ownership must be decided
    server-side regardless.

    The response also carries the character's accent seed. This endpoint is the
    one request every character page makes after any gallery change, which
    makes it the place where a stale seed gets noticed: `ensure_accent`
    compares a fingerprint of the gallery against the one stored with the seed
    and re-measures only when they disagree. Adding or removing images, or
    setting a new portrait, therefore recolours the page on the next visit
    with no cache to invalidate anywhere.

    A visitor who turned character accents off in settings never pays for this:
    the seed is neither returned nor measured, because reading pixels for a
    colour they will not see is exactly the waste the preference promises to
    avoid.
    """
    try:
        # Targeted query rather than loading every character's images and
        # discarding all but one, which is what the JSON-document layout forced.
        me = identity.current_identity()
        rows = db.get_custom_image_rows(char_name, me.id, viewer_is_staff=me.is_moderator)
        accent_seed = None
        if db.get_identity_settings(me.id)["character_accents"]:
            try:
                accent_seed = accent_extract.ensure_accent(char_name)
            except Exception:
                log.exception("customs.accent_failed", character=char_name)
        # Tells the editor whether the seed was measured or hand-picked, so it
        # can show the override state and offer to clear it.
        accent_manual = bool(db.get_accent_override(char_name))
        # This viewer's own $ai copy history, for the "select what I have
        # already used" helpers. Scoped to them and this character; never an
        # aggregate across users, which DECISIONS.md section 1 rules out.
        copied = db.copied_image_ids(char_name, me.id)
        # Whether this character still has unowned (v1-imported) images for the
        # claim banner, and this viewer's own claim state if they have one. Both
        # ride along because the character page already makes this request, and a
        # second round trip to decide whether to show a banner is waste.
        claimable = db.claimable_image_counts(char_name)
        my_claim = db.get_claim_for(char_name, me.id) if me.id else None
        return jsonify(
            {
                "rows": rows,
                "accentSeed": accent_seed,
                "accentManual": accent_manual,
                "copiedIds": copied["ids"],
                "lastBatchIds": copied["last_batch"],
                "claimable": claimable if (claimable["active"] or claimable["removed"]) else None,
                "myClaim": my_claim,
            }
        )
    except Exception:
        log.exception("customs.read_failed")
    return jsonify(
        {
            "rows": [],
            "accentSeed": None,
            "copiedIds": [],
            "lastBatchIds": [],
            "claimable": None,
            "myClaim": None,
        }
    )


@customs_bp.route("/api/reorder-custom-images", methods=["POST"])
@identity.require_signed_in(action="reorder a gallery")
@rate_limited("reorder")
def reorder_custom_images():
    """Save a new gallery order.

    Signed-in only: a reorder changes what everyone sees, which `DECISIONS.md` §1
    treats as removal's equal, and an account is what a suspension or ban can be
    held to (a cookie can be cleared for free). Rate limited for the same reason.
    `db.reorder_custom_images` already stamps the character inside its own
    transaction, so there is no second write here.
    """
    try:
        req_data = request.json
        char_name = req_data.get("character_name")
        new_order = req_data.get("new_order")
        if not char_name or not new_order:
            return jsonify({"error": "Missing required fields"}), 400

        if not db.reorder_custom_images(char_name, new_order):
            return jsonify({"error": "Character not found"}), 404
        log.info("customs.reordered", character=char_name, images=len(new_order))
        return jsonify({"message": "Order updated successfully"})

    except Exception:
        log.exception("customs.reorder_failed")
        return jsonify({"error": "Could not save the new order."}), 500


@customs_bp.route("/api/delete-custom-image", methods=["POST"])
@rate_limited("remove")
def delete_custom_image():
    """Remove a single image. 403 when it is not the caller's to remove."""
    data = request.get_json()
    if not data or "character_name" not in data or "image_url" not in data:
        return jsonify({"error": "Missing data"}), 400
    char_name = data["character_name"]
    image_url = data["image_url"]
    me = identity.current_identity()

    try:
        report = db.remove_custom_images(
            char_name, [image_url], me.id, is_moderator=me.is_moderator
        )
        if report is None:
            return jsonify({"error": "Character not found"}), 404
        if report["missing"]:
            return jsonify({"error": "Image not found"}), 404
        if report["denied"]:
            return jsonify(
                {
                    "error": "You can only remove images you added. Hide it instead.",
                    "denied": report["denied"],
                }
            ), 403
        db.update_last_modified(char_name)
        return jsonify({"success": True, "message": "Image removed"})
    except Exception:
        log.exception("customs.remove_failed")
        return jsonify({"error": "Could not remove that image."}), 500


@customs_bp.route("/api/delete-custom-images", methods=["POST"])
@rate_limited("remove")
def delete_custom_images():
    """Remove the caller's own images from a selection.

    Returns the full breakdown rather than a bare success, because a mixed
    selection is the normal case: the UI has to be able to say "removed 3, 2
    were not yours" instead of silently dropping half the request.
    """
    data = request.get_json()
    if not data or "character_name" not in data or "image_urls" not in data:
        return jsonify({"error": "Missing data"}), 400
    char_name = data["character_name"]
    image_urls = data["image_urls"]
    if not isinstance(image_urls, list):
        return jsonify({"error": "image_urls must be a list"}), 400
    me = identity.current_identity()

    try:
        report = db.remove_custom_images(char_name, image_urls, me.id, is_moderator=me.is_moderator)
        if report is None:
            return jsonify({"error": "Character not found"}), 404
        if report["removed"]:
            db.update_last_modified(char_name)
        return jsonify(
            {
                "success": True,
                "removed": report["removed"],
                "denied": report["denied"],
                "missing": report["missing"],
            }
        )
    except Exception:
        log.exception("customs.remove_failed")
        return jsonify({"error": "Could not remove those images."}), 500


@customs_bp.route("/api/removed/<path:char_name>", methods=["GET"])
def get_removed_images(char_name):
    """The Removed drawer. Nothing is ever hard-deleted, so this is never empty
    by accident -- if an image is gone from the gallery it is in here."""
    try:
        return jsonify(db.get_removed_for(char_name))
    except Exception:
        log.exception("customs.removed_read_failed")
        return jsonify([])


@customs_bp.route("/api/restore-images", methods=["POST"])
@rate_limited("restore")
def restore_images():
    """Put removed images back.

    Open to anyone on purpose: restoring is not destructive, and a removal that
    was wrong should be cheap for the next person to undo.
    """
    data = request.get_json()
    if not data or "character_name" not in data or "image_urls" not in data:
        return jsonify({"error": "Missing data"}), 400
    if not isinstance(data["image_urls"], list):
        return jsonify({"error": "image_urls must be a list"}), 400

    try:
        restored = db.restore_custom_images(data["character_name"], data["image_urls"])
        if restored:
            db.update_last_modified(data["character_name"])
        return jsonify({"success": True, "restored": restored})
    except Exception:
        log.exception("customs.restore_failed")
        return jsonify({"error": "Could not restore those images."}), 500


@customs_bp.route("/api/purge-custom-image", methods=["POST"])
@identity.require_moderator
@rate_limited("remove")
def purge_custom_image():
    """Permanently delete one image from ImgChest, then tombstone the row.

    Staff only, and the one irreversible act in the app. The post's image count
    decides the call: a single-image post is deleted whole, a post with siblings
    loses only the file, so nothing else goes with it.
    """
    data = request.get_json(silent=True) or {}
    char_name = (data.get("character_name") or "").strip()
    url = (data.get("url") or "").strip()
    if not char_name or not url:
        return jsonify({"error": "character_name and url are required"}), 400

    row = db.get_image_for_purge(char_name, url)
    if row is None:
        return jsonify({"error": "Image not found"}), 404
    if row["purged_at"]:
        return jsonify({"error": "Already permanently deleted"}), 400

    file_id = file_id_from_url(url)
    try:
        if row["imgchest_post_id"]:
            # A post with more than one image must lose only the one file, or its
            # siblings go with it; a single-image post is deleted whole. A post
            # that is already gone makes the post delete a no-op.
            post = fetch_imgchest_post(row["imgchest_post_id"])
            image_count = (post or {}).get("image_count") or len((post or {}).get("images") or [])
            if image_count > 1:
                if not file_id:
                    return (
                        jsonify({"error": "Could not read the file id from this image's URL."}),
                        500,
                    )
                delete_imgchest_file(file_id)
            else:
                delete_imgchest_post(row["imgchest_post_id"])
        elif file_id:
            # No post id: either a non-first image of a multi-image post -- the
            # listing only exposes the first, so the backfill missed it -- or one
            # we could never map. A file delete settles it, because it succeeds
            # exactly when the post has siblings. The only-image refusal means a
            # single-image post whose id we do not know, which we cannot touch.
            try:
                delete_imgchest_file(file_id)
            except ImgChestError as e:
                if "only image" in str(e).lower():
                    return (
                        jsonify(
                            {
                                "error": "This image is the only one in a post we could not "
                                "identify, so it cannot be removed from ImgChest."
                            }
                        ),
                        400,
                    )
                raise
        else:
            return jsonify({"error": "Could not read the file id from this image's URL."}), 500
    except ImgChestError:
        return jsonify({"error": "Could not delete the image from ImgChest."}), 502

    db.purge_custom_image(char_name, url, identity.current_identity().id)

    # The cached thumbnail points at a source that no longer exists.
    try:
        thumbnails.cache_path(row["id"]).unlink(missing_ok=True)
    except OSError as e:
        log.warning("customs.purge_thumb_failed", image_id=row["id"], error=str(e))

    # And the mirrored copy: a permanent delete has to take the derived WebP with
    # it, or it outlives the source it was made from. Best effort, and the row's
    # key is already cleared by the tombstone above, so a failure here leaves an
    # inert object rather than a dangling reference. Note that the edge cache is
    # out of reach either way -- the URL is served `immutable`, so a copy
    # Cloudflare has already cached can outlive the delete by up to a year, the
    # same exposure the origin-only thumbnail always had.
    if row["thumb_key"]:
        thumbnails.delete_mirror(row["thumb_key"])

    log.info("customs.purged", character=char_name, image_id=row["id"])
    return jsonify({"success": True})


def _image_ids_from(data):
    """Validate an image_ids payload. Returns (ids, error_response)."""
    ids = data.get("image_ids")
    if not isinstance(ids, list):
        return None, (jsonify({"error": "image_ids must be a list"}), 400)
    try:
        return [int(i) for i in ids], None
    except (TypeError, ValueError):
        return None, (jsonify({"error": "image_ids must be integers"}), 400)


@customs_bp.route("/api/hide-images", methods=["POST"])
@rate_limited("hide")
def hide_images():
    """Hide images for the caller only.

    This is the pressure valve that removes the reason to delete other people's
    images: instant, unlimited, and with no effect on anyone else's view.
    """
    data = request.get_json() or {}
    ids, error = _image_ids_from(data)
    if error:
        return error
    try:
        return jsonify(
            {"success": True, "hidden": db.hide_images(identity.current_identity().id, ids)}
        )
    except Exception:
        log.exception("customs.hide_failed")
        return jsonify({"error": "Could not hide those images."}), 500


@customs_bp.route("/api/unhide-images", methods=["POST"])
@rate_limited("hide")
def unhide_images():
    data = request.get_json() or {}
    ids, error = _image_ids_from(data)
    if error:
        return error
    try:
        return jsonify(
            {"success": True, "unhidden": db.unhide_images(identity.current_identity().id, ids)}
        )
    except Exception:
        log.exception("customs.unhide_failed")
        return jsonify({"error": "Could not unhide those images."}), 500


@customs_bp.route("/api/report-image", methods=["POST"])
@rate_limited("report")
def report_image():
    """Report an image for an objective problem.

    Objective only -- wrong character, dead link, NSFW, duplicate. Taste is what
    hide-for-me is for, and conflating the two is how a report queue turns into
    a popularity contest (DECISIONS.md section 1).
    """
    data = request.get_json() or {}
    image_id = data.get("image_id")
    reason = data.get("reason")
    if image_id is None or reason is None:
        return jsonify({"error": "Missing image_id or reason"}), 400
    try:
        image_id = int(image_id)
    except (TypeError, ValueError):
        return jsonify({"error": "image_id must be an integer"}), 400
    if reason not in db.REPORT_REASONS:
        return jsonify({"error": f"reason must be one of: {', '.join(db.REPORT_REASONS)}"}), 400

    try:
        result = db.report_image(image_id, identity.current_identity().id, reason)
        if result is None:
            return jsonify({"error": "Image not found"}), 404
        return jsonify({"success": True, **result})
    except Exception:
        log.exception("customs.report_failed")
        return jsonify({"error": "Could not submit that report."}), 500


@customs_bp.route("/api/claim-character", methods=["POST"])
@identity.require_signed_in(action="claim a character")
@rate_limited("claim")
def claim_character():
    """Ask a moderator to hand this character's unowned images to the caller.

    Filing grants nothing -- it puts a row in the moderation queue, and only a
    moderator approving it performs the transfer (see migration 025 and
    `db.file_ownership_claim`). Sign-in is required because this is a request to
    own things, and an account is what makes a ban able to stop someone abusing
    it; a cookie-only visitor is told to sign in rather than silently ignored.

    Refuses when there is nothing unowned left, so the answer agrees with the
    banner the page did or did not render.
    """
    data = request.get_json(silent=True) or {}
    char_name = (data.get("character_name") or "").strip()
    ok, err = validate_character_name(char_name)
    if not ok:
        return jsonify({"error": err}), 400

    try:
        result = db.file_ownership_claim(char_name, identity.current_identity().id)
        if result is None:
            return jsonify({"error": "Character not found"}), 404
        if result["status"] == "nothing_to_claim":
            return jsonify({"error": "There are no unowned images left on this character."}), 409
        return jsonify({"success": True, **result})
    except Exception:
        log.exception("customs.claim_failed", character=char_name)
        return jsonify({"error": "Could not file that claim."}), 500


@customs_bp.route("/api/takes", methods=["POST"])
def record_takes():
    """Log that images were downloaded or copied into an $ai command.

    Fire-and-forget on purpose: this drives nothing, so a failure here must
    never surface to the user or block the action they actually asked for.

    One request that copies images is **one batch**: the id is minted here and
    shared by every row, so "the images I copied last time" is an exact set
    rather than a guess at a time window. The client sends this on the first
    click of "Copy $ai command", before any Discord length split, so the batch
    is what the user selected at that moment regardless of how many parts the
    paste becomes.
    """
    data = request.get_json() or {}
    kind = data.get("kind")
    ids, error = _image_ids_from(data)
    if error:
        return error
    if kind not in ("download", "copy_command"):
        return jsonify({"error": "kind must be 'download' or 'copy_command'"}), 400

    me = identity.current_identity()
    batch_id = db.new_take_batch_id() if kind == "copy_command" else None
    logged = 0
    for image_id in ids:
        try:
            if db.log_take(image_id, me.id, kind, batch_id):
                logged += 1
        except Exception:
            log.exception("customs.take_failed", image_id=image_id)
    return jsonify({"success": True, "logged": logged, "batch_id": batch_id})
