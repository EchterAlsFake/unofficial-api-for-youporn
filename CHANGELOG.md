# 2.2.0 — 2026-12-24

- Keep the duration and thumbnail from video cards and resolve author links when available. The playback source now loads the variants and sets `is_hls` and `m3u8_base_url`. MP4 fallback remains available.
- Use `await client.get_video(url, load_playback=False)` to defer stream resolution. The default call still loads playback. If you load `"html"` directly, request `await video.load_sources("playback")` before reading stream fields, or let `video.download()` resolve them.
- Requires `eaf-base-api>=5.1.0`.

# 2.1.0

- Access your collections, favorites, performer and channel subscriptions, and watch history with `Client.get_account(cookies)`.
- Verify a session, export a scoped cookie jar, and clear session cookies from the account handle and its media objects.

# 2.0.0

Release 2.0.0

Update pagination handling, validation, and documentation.

Changes since v1.8.4:

```text
README.md          |  13 +++++++
 pyproject.toml     |   4 +--
 youporn_api/api.py | 100 ++++++++++++++++++++++++++++++-----------------------
 3 files changed, 72 insertions(+), 45 deletions(-)
```

# Changelog

## 1.8.4 - 2026-11-14

- Retain scene cast link labels alongside existing performer URLs for metadata export.

## 1.8.3 — 2026-10-27

- Fetch search results with default arguments and encode search queries correctly.
- Handle empty listing pages, partial collections and users without public collections safely.
- Resolve absolute collection links without adding a second site prefix.
- Let author, performer and collection helpers work without loading unrelated title or name fields for logging.
- Close CLI sessions reliably and report unsuccessful downloads as errors.
- Use the published `eaf-base-api>=4.2.5` dependency.

