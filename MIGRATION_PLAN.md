# Migration Plan: Cloudinary → Cloudflare R2

_Last updated: 2026-12-15_

## Scope

- Replace Cloudinary with Cloudflare R2 for all uploads and deletes.
- **Out of scope:** copying existing assets from Cloudinary to R2. This is done **manually** by the team. The code only needs the copied files to follow the key scheme below.
- **No dual-write and no Cloudinary fallback.** After cutover, Cloudinary is removed completely: SDK, settings, env vars and adapter.
- Stored Cloudinary URLs in the database are still rewritten to R2 URLs by a script (task 10).

## Current Cloudinary usage

All SDK calls are in `app/integrations/cloudinary.py` (`upload_image`, `delete_image`, `upload_document`, `delete_document`). Every upload goes through the server. The code uses no transformations, eager transforms, upload presets, signed client uploads or Cloudinary webhooks. The webhook and signature code in the repo belongs to PayHere, Stripe and Clerk, not Cloudinary.

| Location | What | Kind |
|---|---|---|
| `requirements.txt:26` | `cloudinary==1.36.0` | config |
| `.env.example:44-48`, `app/config/settings.py:110-115` | `CLOUDINARY_CLOUD_NAME/API_KEY/API_SECRET/FOLDER` | config |
| `README.md:3, 55` | names Cloudinary as a dependency and env var | docs |
| `app/integrations/cloudinary.py` | SDK wrapper (upload/delete image and document) | upload, delete |
| `app/services/media_service.py:10, 113-117, 159-178, 253, 264-269` | admin listing gallery upload and delete; folder `{base}/listings/{id}` | upload, delete, stored URL |
| `app/api/v1/admin/listings.py:476-488` | `POST /{category}/{listing_id}/media` | entry point |
| `app/api/v1/admin/packages.py:61-69` | package media upload (the service raises `NotImplementedError`) | dead code |
| `app/services/driver_avatar_service.py:16, 131, 145-157, 168, 218-224` | driver avatar upload and discard; folder `driver_avatars/{id}` (no base prefix) | upload, delete, stored URL |
| `app/api/v1/drivers.py:49-61` | `POST/DELETE /drivers/me/avatar` | entry point |
| `app/api/v1/vendor_stays.py:13, 107, 140-175, 188, 228` | `POST /images`; folder hardcoded to `tour-ceylon/vendor-stays/{user}`; returns `cloudinaryPublicId` | upload, API contract |
| `app/repositories/stay_repo.py:11, 228, 370-377, 471-515, 572, 626, 830-862` | turns base64 data-URLs into uploads; writes stay and room JSONB; copies stay media into `media_assets` as `listing-projection/...` | upload, stored URL |
| `app/services/stay_inventory_service.py:107-127` | room-type image uploads | upload |
| `app/api/v1/auth.py:312-396` | driver signup documents, folder `{base}/drivers/{email_slug}` | upload, delete |
| `app/api/v1/users.py:508-625` | vendor business documents, folder `{base}/vendors/{user_id}`; stores the URL only | upload, delete, stored URL |
| `app/models/media.py:8, 18-19` | `media_assets.cloudinary_public_id` (unique, NOT NULL), `secure_url` | data model |
| `app/models/driver.py:55-59, 175-176` | `drivers.*_url` (5 columns); `driver_avatar_submissions.image_url`, `cloudinary_public_id` | data model |
| `app/models/user.py:63` | `users.business_profile` JSONB (documents) | data model |
| `app/models/stay.py:30, 136` | `stay_properties.media`, `stay_room_types.images` JSONB | data model |
| `app/models/listingMedia.py:20`, `app/models/vehicleCategory.py:24`, `app/models/vendor_finance.py:130` | URL columns the client supplies | data model (may hold Cloudinary URLs) |
| `app/models/listing.py:100-128`, `app/schemas/media_schema.py:16` | build `cover_image` and `gallery` from `secure_url` | read path |
| `test_driver_endpoints.py:262-297` | patches `upload_document` | test |

## Feature replacements

| Cloudinary feature | R2 replacement |
|---|---|
| Upload returns `secure_url` | Build the URL from `R2_PUBLIC_BASE_URL` plus the key (custom domain on the bucket). |
| Upload returns width, height, format, bytes | Measure on the server with Pillow or `imagesize`; bytes = `len(data)`. |
| `resource_type` image, raw or auto | Not needed. Set `ContentType` from the sniffed bytes; one `delete_object` covers every type. |
| `overwrite=False`, unique public_id | Generate a uuid4 key on the server. |
| Folders | Key prefixes. |
| CDN delivery | R2 custom domain with Cloudflare cache. |

## Key scheme (manual copy must follow this)

- **New uploads:** `{STORAGE_KEY_PREFIX}/{kind}/{owner_id}/{uuid4}.{ext}`
- **Existing assets copied manually:**
  - images: `{cloudinary_public_id}.{format}`
  - raw files: `{cloudinary_public_id}`, which already includes the extension
- With this scheme, a stored URL can be rewritten by a pure function:
  `https://res.cloudinary.com/{cloud}/{image|raw}/upload/(v\d+/)?{rest}` → `{R2_PUBLIC_BASE_URL}/{rest}`
- Copy **both** root folders: `tour-ceylon/` and `driver_avatars/`.

## Tasks

### Phase 1: R2 setup
1. **Infrastructure (ops task, no code).** Create the R2 bucket, a custom domain (for example `media.<domain>`), CORS for GET, and a scoped read/write API token. Done when a curl to the custom domain returns a test object.
2. **Config.**
   - Add `R2_ACCOUNT_ID`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`, `R2_PUBLIC_BASE_URL` and `STORAGE_KEY_PREFIX` (default `tour-ceylon`).
   - Add `boto3` and `imagesize` (or Pillow) to `requirements.txt`, and check the Vercel bundle size.
   - Files: `app/config/settings.py`, `.env.example`, `requirements.txt`.

### Phase 2: Storage module
3. **R2 storage module.** New `app/integrations/storage.py`:
   - `put(data, key, content_type) -> StoredObject(key, url, bytes, width, height, format, content_type)`
   - `delete(key)`
   - `public_url(key)`
   - `build_key(kind, owner_id, ext)`
   - `StorageError`

   It uses a cached boto3 client (`endpoint_url=https://{account}.r2.cloudflarestorage.com`, `region_name="auto"`) and sets `CacheControl: public, max-age=31536000, immutable`. Unit tests use botocore Stubber or moto.

### Phase 3: Schema
4. **Alembic migration.**
   - Rename `media_assets.cloudinary_public_id` → `storage_key` (keep it unique).
   - Rename `driver_avatar_submissions.cloudinary_public_id` → `storage_key`.
   - Add a table `storage_url_rewrite_log(id, table_name, pk, column_name, json_path, old_value, new_value, rewritten_at)`.
   - Update `app/models/media.py` and `app/models/driver.py`.
   - Done when upgrade and downgrade both work on a copy of prod.
   - First confirm prod is on the latest Alembic migration. These tables were created outside Alembic.

### Phase 4: Switch callers to R2 (one PR per item is fine)
5. **Listing media.** `app/services/media_service.py`: use `storage.put`/`delete` and `build_key("listings", listing_id, ext)`. Never delete the object behind a `listing-projection/...` row. `legacy/...` rows remain no-ops.
6. **Driver avatars.** `app/services/driver_avatar_service.py`: use `build_key("driver-avatars", driver_id, ext)`.
7. **Vendor stays.** `app/api/v1/vendor_stays.py`, `app/repositories/stay_repo.py` and `app/services/stay_inventory_service.py`:
   - Replace the hardcoded `tour-ceylon/` folder.
   - Write `storageKey` in the JSONB and also emit `cloudinaryPublicId` as a deprecated alias until the vendor portal is updated.
8. **Driver signup and vendor documents.** `app/api/v1/auth.py` and `app/api/v1/users.py`:
   - Store the key next to the URL so documents can be deleted.
   - Delete uploaded documents when driver signup fails (today they stay in storage).
9. **Errors and tests.**
   - Replace `CloudinaryIntegrationError` with `StorageError` in every `except` clause.
   - Update `test_driver_endpoints.py` to patch the new module.
   - Remove the dead package-media upload or point it at storage.

### Phase 5: Rewrite stored URLs
Run this after the manual asset copy is finished.

10. **URL rewrite script.** `scripts/storage/rewrite_urls.py`:
    - dry run by default, printing a per-column diff; `--apply` and `--revert` flags
    - batches of about 500 rows, one transaction per batch, with a checkpoint
    - every change logged to `storage_url_rewrite_log`
    - before rewriting, a HEAD request to R2 for each target key; missing objects are reported and left alone

    Targets:
    - `media_assets.secure_url` and `storage_key`
    - `driver_avatar_submissions.image_url` and `storage_key`
    - `drivers.license_photo_url`, `nic_photo_url`, `vehicle_registration_doc_url`, `insurance_doc_url`, `police_clearance_doc_url`
    - `users.business_profile->documents[].url`
    - `stay_properties.media[].url` / `cloudinaryPublicId`
    - `stay_room_types.images[].url`
    - `listing_media.url`, `vehicle_categories.image_url`, `vendor_commission_settlements.receipt_url` (only rows holding Cloudinary URLs)
    - any other column the census below finds
11. **Census check.** `scripts/storage/census.py` searches every text and JSONB column for `res.cloudinary.com`. Run it before task 10 to confirm the target list and after it to confirm there are no Cloudinary URLs left.

### Phase 6: Remove Cloudinary
12. **Delete Cloudinary from the codebase.**
    - Delete `app/integrations/cloudinary.py`.
    - Remove `cloudinary` from `requirements.txt`.
    - Remove `CLOUDINARY_*` from `app/config/settings.py` and `.env.example`, and the Cloudinary env vars from Vercel.
    - Update `README.md`.
    - Done when `grep -ri cloudinary` finds only the deprecated `cloudinaryPublicId` alias, or nothing once the portal is updated.
13. **Smoke test.** Test every upload and delete endpoint on staging, then prod:
    - listing media
    - stay images and data-URLs
    - room images
    - driver avatar
    - driver signup documents
    - vendor documents

    Check that the API returns only R2 URLs.
14. **Close the Cloudinary account** once the steps under "After cutover" below are confirmed.

## Rollback

Cloudinary is removed with no dual-write, so rollback depends on git and the rewrite log.

- **Before task 10 (URL rewrite):** revert the code PRs. Stored URLs still point to Cloudinary.
- **After task 10:**
  1. Revert the code PRs.
  2. Run `rewrite_urls.py --revert` to restore the old URLs from `storage_url_rewrite_log`.
  3. Files uploaded to R2 after cutover are **not** in Cloudinary. They keep their R2 URLs, which still work while the R2 bucket exists.
- **After task 14 (account closed):** no rollback to Cloudinary is possible. Close the account only after:
  - the census shows 0 Cloudinary URLs
  - the smoke tests pass
  - a period of stable production use with no Cloudinary reads in its usage report

## Known issues to fix during migration

- Driver signup uploads documents before creating the account, and nothing deletes them if signup fails (task 8).
- Vendor documents store only a URL, with no key (task 8).
- `vendor_stays.py:140` and `stay_repo.py:473` hardcode `tour-ceylon/` (task 7).
- Upload endpoints accept 10 MB, but Vercel rejects request bodies over about 4.5 MB (existing issue; presigned PUT is optional future work).
- Identity documents (NIC, licence, police clearance) are at public URLs. Consider a private bucket with presigned GETs later.

## Open questions

1. Does the client or the admin/vendor portal upload directly to Cloudinary, or add transforms to Cloudinary URLs? If so, those repos need changes too.
2. Can the vendor portal switch from `cloudinaryPublicId` to `storageKey`?
