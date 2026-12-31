# Media

Worker attachment creation, retention and lookup are defined in the [attachment reference](../../references/observe-and-decide.md#maestro-attach).

## Photos in the chat box

(#219, #1387) The paperclip button by the box picks any file (several at once, at most 4 a message). Each one uploads
at once and shows as a thumbnail (images) or file chip (other files) with a × to take it off before sending.

**Upload: `POST /api/photo`.** Its body is the file's raw bytes, `Content-Type: application/octet-stream`, at most
25 MB (`photos.MAX_UPLOAD_BYTES`), judged from `Content-Length` before anything is read. An optional URL-encoded
`X-Maestro-Filename` header carries the original filename. It passes the same token, Origin and tailnet checks as every
POST. Empty bodies and truncated bodies (fewer bytes received than `Content-Length`) are refused (400). Store-budget
exhaustion and out-of-space Python writes return 507, and other server storage errors return 500; an external image
converter (`sips`/`magick`) failure returns 422 when it exits without a structured storage error. The first bytes decide
whether an upload is an image (JPEG, PNG, HEIC/HEIF, WebP or GIF) or a raw file; images are converted and stored as
`<sha256>.<jpg|png>`, and any other file is stored raw as `<sha256>-<safe_filename>` without running an image converter.
The response is `{id, url, name, kind}` (`kind` is `"image"` or `"file"`).

**Image conversion: `/usr/bin/sips` (macOS) or `/usr/bin/magick` (Linux).** The longest side is shrunk to 1600 px (`MAX_SIDE`), enough to keep a phone
screenshot's text readable, and a smaller photo is never enlarged.

A stored photo is at most 250,000 bytes (`MAX_STORED_BYTES`, #229). Claude Code drops an @-mentioned image over
262,144 bytes on disk without a word: no attachment and no notice (measured on 2.1.326). A phone screenshot as PNG is
megabytes, so:
- A PNG that fits after the shrink stays PNG, so a screenshot's text stays sharp.
- Anything else becomes a JPEG. Its quality steps down 85, 75, 65, 55, 45 at each longest side of 1600, 1280, 1024
  and 800 px, until it fits.
- A photo that doesn't fit even at 800 px and quality 45 is refused (422).

sips keeps an EXIF orientation tag without turning the pixels, a HEIC's included. So the server turns them upright
itself (`ORIENTATION_STEPS`) and drops the EXIF block from every stored photo. A file the converter can't read is refused (422).

**Store: `chat-photos/` beside the outbox.**
- The folder is mode 700, and each file is mode 600, named `<sha256>.<jpg|png>` (converted image) or
  `<sha256>-<safe_filename>` (raw file).
- It is this server's own store: bin/maestro never reads it, and it is not `maestro attach`'s store.
- Each upload, and the server's start, prunes files whose mtime is over 7 days old. Uploading the same file again
  refreshes its mtime. Total stored bytes are capped at 250 MB (`MAX_STORE_BYTES`).
- Each upload works in a `.upload-*` folder inside the store. A folder a crash leaves behind goes after an hour.

**The message.** Send takes `photos`, a list of ids, never paths. `photos.message` checks each id against the store
(the regex, then a regular file in the store's real path; a symlink doesn't count) and appends one line per upload to
the owner's text:

```
Photo 1: @/abs/path/chat-photos/<sha256>.jpg (attached; if it isn't, Read that file).
File 2 (report.pdf, application/pdf): @/abs/path/chat-photos/<sha256>-report.pdf (attached; if it isn't, Read that file).
```

- **The text after the mention.** An `@path` at a line's end can lose the paste's Enter: the text stays in Claude
  Code's box, unsent (seen live, Claude Code 2.1.326). So the mention is always mid-line.
- **The Read fallback.** When Claude Code takes a message in mid-turn (a `queued_command`), it attaches nothing (also
  seen live), so the line asks for a Read then.
- **What counts as the text.** The composed whole is the outbox entry's text. Every text rule, the length cap
  included, applies to it, and delivery matches it unchanged.
- **Uploads alone and `!` commands.** A message can be uploads with no words. A `!` command can't carry uploads.

**Shown.** `/api/chat` takes an owner message's trailing photo and file lines off its text, if they name this store, and
gives their ids as `photos`, and the same for outbox entries. `photo_urls` maps every upload the conversation names to
its URL, while the file is still stored. The page draws thumbnails that open in the lightbox for images, download links
with the filename for non-image files, and "removed" for a pruned upload.

**Serving: `GET /api/photo/<id>`.** It uses the attachments' media response: the same security headers (`nosniff`,
`sandbox; default-src 'none'`), the token or (in loopback mode) a signed URL signed as `photo/<id>`, so an attachment's
signature never opens a chat upload. It opens only a regular file in the store, with `O_NOFOLLOW`. Converted images
(`<sha256>.<jpg|png>`) are verified by magic bytes and served inline as `image/jpeg` or `image/png`; non-image files
(`<sha256>-<safe_filename>`) are always served as `Content-Type: application/octet-stream` with
`Content-Disposition: attachment; filename="<safe_filename>"`, so HTML, SVG or other active content never renders on the
page's origin.

## Attachments

A worker shows the owner an image, video, markdown file or PDF with [`maestro attach`](../../references/observe-and-decide.md#maestro-attach). The detail pane shows them for the selected agent; an open question shows small thumbnails of the ones naming
it.

**Sources.** `status --json` gives each session `attachments` (the latest 20, `{id, kind, mime, bytes, width, height,
turn, at, caption}`) and `attachments_total`. Only two facts are read from them: the total and the newest id, the key
(`data.attachments_brief`). The rows come from `maestro attachments SESSION --json`: every row for that agent, newest
first, with `present`, `item`, `linked_items`, `caption` and `title`. `source_path` is provenance only: it is
dropped before anything reaches the page and never read.

**The refresher.** One background thread (`App.attachments_loop`, single flight) runs `attachments SESSION --json` with a
60 s timeout, and only for sessions a page asked for in the last 10 minutes (at most 8), at most 3 per pass. A session's
rows are fetched again only when its key in status changed, or when they're 10 minutes old (a prune turns a row's
`present` false without changing the key); a total of 0 needs no fetch. It runs every 30 s and is woken
after each status refresh and when a page asks for rows the cache doesn't have. A failed fetch keeps the last good rows,
with the error, and is tried again on the next pass. `GET /api/attachments?session=SID` answers from the cache alone (no
process runs), for a session in the current status only. `/api/state` carries each agent's `attachments: {total, latest,
rev}`; the page reads the rows again when that changes, and at least every 3 minutes while an agent stays selected
(`ATT_RENEW_MS`), so the server keeps that session wanted and a prune or a new item link still shows. `rev` moves when the cache does and, in loopback mode, when
the signing hour does (below).

**The section.** "Attachments · N of total", always open, with no chevron of its own: N rows shown (at most 200, `data.MAX_ATTACHMENT_ROWS`), total from status.
Rows are grouped by `turn` as given (attach's key for the turn, so one turn's files share a group; an older row's is the
row it was attached at, never re-keyed), newest group first; a group's heading is
its title alone (the newest row's `attach --title`), else its newest row's date and time (`at`); there's no turn
excerpt (#411). Each group is a fold of its own under that heading, open until a tap shuts it; it stays
shut across re-renders, and shutting it pauses a playing video. **Loading (#494).** A group whose files are all older
than 2 days (`ATT_OLD_MS`) starts shut, and a shut group builds no tiles at all, so none of its files load until it's
opened; a group with any newer file starts open. That start is fixed the first time the page draws the group
(`attStarts`), so a group that ages past 2 days while the page is open keeps whatever the owner tapped. A group
shut by a tap drops its tiles too, so a video in it starts over when it's opened again. Images are `loading="lazy"`, so with the newest group at the top the
newest load first and the rest wait until they're scrolled near. **Versions (#460).** A later group from the
same agent with the same title is a new version (`data.attachment_versions`). Only the newest shows; the older ones
leave the list and fold under it, newest first, in "Earlier versions · N". That fold is shut until tapped, and each
version in it is a fold of its own, headed by its newest row's date and time. An untitled group never versions. A
question's thumbnails come from the newest version that names the item (`attachments_by_item`). The 200-row cap
(`MAX_ATTACHMENT_ROWS`) still counts every row, so a version past it isn't listed. A group shut by age builds its earlier versions only once it's opened. Images are inline `<img>`s, videos `<video controls
preload="metadata">`, each with its caption and size (bytes, width×height, duration, codec). A click on an image, or a
video's Enlarge button (a click on a video belongs to its own controls), opens it enlarged in a lightbox, with the row that place shows (the
same bytes attached twice keep their own captions); Esc, × or a click outside the picture closes it. A row with `present: false` shows "removed" with its caption, and no media URL is
ever built for it. A video whose `codec` is `hvc1` or `hev1` notes "HEVC: may not play in Chrome; Safari plays it", and a
video whose player errors gets a download link to the same URL. Every place an attachment shows gets its own media
element, keyed by place (a turn's tiles or a question's thumbnails), id and occurrence, since a DOM node has one parent:
the same bytes attached in two turns, or one attachment under two questions, each keep theirs. Those elements are kept
across the page's 5 s re-renders (one no render shows any more is dropped), so a playing video keeps playing; a playing
one keeps its element even when its URL is re-signed. Captions and headings reach the DOM as text only.

**Documents (#84).** Which a row is comes from its id's extension, never its `kind`, so a `.pdf` is never handed to a
media element. A markdown tile shows the start of the file (`MD_PREVIEW_CHARS`) with two icon actions: an eye (Read), which opens it
whole in the lightbox, and a download arrow (Download). The page fetches it once per id through the media route, with the token and `Range: bytes=0-`
up to `MD_FETCH_BYTES` (256 KB): a bigger file shows that much and says so, with a download for the rest. The fetched
text is kept by id, since the URL's signature changes hourly and the bytes never do; a failed read says so and is tried
again after a minute. `markdownNode` renders it a line at a time from text alone: headings, paragraphs, lists, block
quotes, fenced code, rules, pipe tables, and inline `code`, **bold**, *em* and links. A link is a link only to
`https://github.com/` (`prUrl`, as a PR's); any other shows its text, with the address as its title. Nothing is parsed
as HTML, so a `<script>` or `<img onerror>` in the file shows as those characters. A PDF tile is a link that opens it in
a new tab (`target=_blank`, `rel="noopener noreferrer"`), in the browser's own viewer, with an eye (Open) to do the same and a download arrow (Download) beside it;
the page never fetches a PDF itself and never shows one in the lightbox. Chrome's viewer renders it under the media
route's sandbox CSP; a browser with no viewer downloads it. The icons (#260) are inline SVGs drawn in `currentColor`,
so they follow the theme; each keeps its word as its `aria-label` and `title`. "Download it all" in the lightbox stays text.

**Open questions.** An item whose id is a row's `item` (given at attach) or in its `linked_items` (linked later) shows
the same rows as small thumbnails under the question; a click opens the lightbox. A PDF's thumbnail is a "PDF" link to
it, a markdown file's an "MD" button that opens it in the lightbox.

**Serving: `GET /api/attachment/<id>`**, behind the same owner checks as every route ([Security](operations.md#security)), and then, in
order (`server.open_attachment`):

1. The id matches `^[0-9a-f]{64}\.(png|jpg|gif|webp|mp4|webm|mov|md|pdf|html)$`.
2. bin/maestro has the optional names (below).
3. bin/maestro's `attachment_path(id)` gives a path: it does only for an id an index row holds.
4. That path's realpath is strictly inside the store's realpath (`MAESTRO_ATTACHMENTS`, else
   `attachments` in the project's Maestro folder, read by the UI itself).
5. It opens with `O_NOFOLLOW` (a symlink is refused, never followed) as a regular, non-empty file.
6. Its first bytes are, by bin/maestro's `detect_type`, the type its id names. The read is the same 64 KiB window attach
   checks (`MAGIC_HEAD_BYTES`, pinned equal to bin/maestro's `ATTACHMENT_HEAD_BYTES`), so a WebM whose DocType follows
   kilobytes of EBML Void padding is served, not refused.

Any refusal is a 404 with JSON (`not found`, or `not served: its bytes aren't a png`); a missing file is a 404 `{"error":
"removed", "present": false}`. The `Content-Type` is the id's extension's mime (`data.MEDIA_TYPES`, pinned equal to
bin/maestro's `ATTACHMENT_TYPES`), which is the row's: bin/maestro refuses a row whose mime differs. So only
`image/png`, `image/jpeg`, `image/gif`, `image/webp`, `video/mp4`, `video/webm`, `video/quicktime`, `text/markdown;
charset=utf-8`, `application/pdf` and `text/html; charset=utf-8` are ever sent, never SVG. A non-HTML media response
carries `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox; default-src 'none'` (in place of the
page's, never both), `Content-Disposition: inline` (for a document `inline; filename="attachment-<first 12 hex>.<ext>"`,
so a save from the viewer keeps its type; `server.media_disposition`), `Cache-Control: private, max-age=3600`,
`Cross-Origin-Resource-Policy: same-origin`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` and
`Accept-Ranges: bytes`. An HTML attachment (`text/html; charset=utf-8`, #1666) sends the same headers without a
`Content-Security-Policy`, so its styles, scripts and external libraries run in its own tab. One `Range: bytes=a-b`, `a-` or `-n` gets a 206 with `Content-Range` (Safari won't play video
without it); one past the end gets a 416 with `Content-Range: bytes */SIZE`; several ranges, another unit or a
malformed one get the whole file. The body is streamed in 256 KiB reads from the open file. The page's own CSP adds
`media-src 'self'` and keeps `img-src 'self'`.

**Auth for media URLs.** An `<img>` or `<video>` can't send `X-Maestro-Token`. In tailnet mode the login header covers
it: a media URL is plain `/api/attachment/<id>`. In loopback mode each URL the server hands the page carries
`?exp=E&sig=S`, `S = HMAC-SHA256(token, "<id>|E")`, accepted in place of the header for a GET under
`/api/attachment/` only, for that id only, while `E` is in the future and at most 3 hours ahead (`media_sig_ok`). `E` is
the hour boundary 1 to 2 hours ahead (`media_exp`), so a URL stays the same for an hour (the browser's cache works, and
the page doesn't reload every thumbnail every 5 s) and one handed out just before a boundary still has an hour left for
a video's Range requests. Why not a cookie: the page is served without the token (it's in the URL's fragment), cookies
on 127.0.0.1 are shared by every port there, and a cookie would be an ambient credential for every attachment; a
signed URL is scoped to one id and one hour, needs no state, and works unchanged for Range requests. A leaked URL shows
one file for at most two hours, and still needs this server's Host and a same-origin fetch.

**The optional borrow.** `attachment_path` and `detect_type` are `maestro_lib.OPTIONAL`, read through `optional()`, and
never join `BORROWED`, `SEND_NAMES` or `CHAT_NAMES`. Without either (an older bin/maestro) the attachments are hidden
quietly: no section, no thumbnails, no `attachments` fetch, `/api/attachments` answers `{"available": false}`, the media
route 404s, and Send and the conversation are unchanged (`test_attachments.OptionalBorrow`). Status without the
attachments fields hides them the same way.
