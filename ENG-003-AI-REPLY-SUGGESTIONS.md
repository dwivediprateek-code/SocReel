# ENG-003 — AI reply suggestions

**Status:** Implemented for the comments that already wait on Analytics. This is
not a full unified inbox; it adds a reviewed suggestion layer to the existing
question and complaint list.

## Flow

1. Analytics lists waiting questions and complaints from `comment_hold`.
2. **Suggest reply** asks the local model for sentiment, a sensitive flag, a
   short reason, and one reply.
3. The suggestion is stored in `comment_suggestion` and shown in an editable
   textarea.
4. A person reviews, edits, saves, and copies the reply into the comment.

Nothing is sent, liked, queued, or published by this feature.

## Escalation

A complaint is always sensitive. A question is also sensitive when the comment
mentions money, billing, refunds, legal action, police, threats, safety, health,
medical treatment, medicine, side effects, or an emergency. The page says
"Sensitive case. Review before replying." even when the model disagrees.

## Context

The prompt includes the selected Page's reply tone, brand profile, and matching
approved brand knowledge sources. The model is told not to invent prices,
refunds, medical outcomes, or timelines.

## Isolation and storage

`comment_suggestion` is unique on `(workspace_id, account_id, comment_id)`.
Listing, generation, and edits all filter workspace and Page. A suggestion for
another Page or workspace is not shown.

Schema version 21.

## Auditing

- `comment_reply_suggest` records generation.
- `comment_reply_edit` records a saved edit.

## Limits

- No send button and no automatic posting.
- No full inbox, assignment, SLA, or thread view.
- One suggestion per waiting comment; saving replaces the previous text.
- Keyword escalation is a safety net, not a legal or medical classifier.
