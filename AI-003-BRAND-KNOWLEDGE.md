# AI-003 — brand knowledge library

**Status:** Implemented for text documents. Sources are scoped to the selected
Page inside the workspace, retrieved by keyword relevance, and never published.

## What it stores

Each source has a title, a type (`note`, `faq`, `product`, `brief`, or
`reference`), an optional original file name, and up to 200,000 characters of
plain text. PDFs are converted with `pdftotext`; txt, md, csv, json, and srt
files are read as UTF-8.

## Where it is used

- Prepare caption generation.
- AI Reel ideas.
- Write with AI in the composer.

Only the excerpts that match the current brief, transcript, or caption are
appended, up to 1,800 characters. The model is told these are approved brand
sources, not facts it may extend.

## Isolation and deletion

`brand_source` is keyed by `workspace_id` and `account_id`. Listing, reading,
retrieval, and deletion all filter both. A source that belongs to another Page
or workspace is not returned. Deletion is immediate, so a deleted source cannot
re-enter a later prompt.

## UI

`/settings/brand` shows the Brand profile and Brand knowledge sections. Sources
can be added by pasting text or uploading a document, listed, opened in full at
`/settings/brand/source?id=…`, and deleted. Add and delete actions are audited as
`brand_source_add` and `brand_source_delete`.

## Limits

- Keyword retrieval, not embeddings. Good for FAQs and short briefs; long
  documents may need a narrower title or a shorter excerpt.
- No version history. Re-upload to replace a source.
- No automatic crawling, URL import, or background sync.
- The brand profile text remains separate and still applies to every caption.
