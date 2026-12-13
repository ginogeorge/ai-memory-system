# Using Paperless-ngx as the document source

If you already run [Paperless-ngx](https://docs.paperless-ngx.com/), the `doc_ingest` job can read your documents from it. This repo does not start a Paperless service: Paperless needs its own database, a broker and storage, and most people who want it already have it.

## Set it up

1. In Paperless, open your profile and create an API token. Treat it like a password.
2. Put the address and the token in the environment (for compose, in `.env`):

   ```
   PAPERLESS_URL=https://paperless.example.com
   PAPERLESS_TOKEN=change-me
   ```

3. Dry run first. It reads every page and prints what would change, and writes nothing:

   ```bash
   python -m memory.doc_ingest --source paperless --dry-run
   ```

4. Run it for real:

   ```bash
   python -m memory.doc_ingest --source paperless
   ```

To run it nightly against Paperless, change the `doc_ingest` line in `runner/crontab` to add `--source paperless`.

## What it does

- Reads `GET /api/documents/?page=N&page_size=100` with the header `Authorization: Token <token>`. Nothing else is called, and nothing is written to Paperless.
- Each document becomes `doc:paperless:<id>` with its OCR text, title, tag ids, correspondent, type and date. Tag ids are stored as they come; they are numbers, not names.
- It follows the `next` link only while it stays on the same scheme and host as `PAPERLESS_URL`. A link to anywhere else stops the job with an error, so the token is never sent to another host.
- A page limit stops a runaway loop.
- Text goes through the redaction scanner like everything else, so a token in an OCR'd note is redacted before it is stored.

## Things to know

- **A changed OCR text re-embeds that document; a changed title or tag only updates its metadata.** Re-running on an unchanged library embeds nothing.
- **The delete guard applies.** If a document leaves Paperless, it leaves the memory on the next run, but not more than ten at once (documents that came back with no text count too), not more than a fifth of the stored chunks at once, and not "all of them" because Paperless answered with an empty list or with documents that have no content. If you really removed many, the error message tells you the exact `--allow-mass-delete N` to pass.
- **Large libraries.** The first run embeds everything, which can take a while. Run it by hand once and watch the count; the nightly runs after that are small. `max_chunks` caps a single document at 300 chunks and marks the run `degraded` when it truncates one.
- **Paperless over HTTPS with a private certificate** may need your CA in the system store; the adapter uses the standard library only.
- **Privacy.** Paperless usually holds the most sensitive documents you own. Decide before you ingest them whether a vector copy of their text belongs in this system. Redaction will not catch a bank account number written as plain digits.
