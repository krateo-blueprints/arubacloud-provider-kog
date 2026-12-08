# DRAFT — consolidated Aruba Cloud follow-up

**Not sent. For Diego to review, edit and send.** Claude drafted this and has sent nothing to Aruba,
opened no portal, and entered no credentials.

Four items, each individually too small to chase, all currently blocking work on our side. Three are
questions; one is a request to clear a stuck state.

---

## 1. A resource stuck in `Deleting` for 17+ days

A resource remains in a vendor-side `Deleting` state that has never completed. It has been observed
stuck for **17 days**. From our side the deletion request was accepted and the state never advanced.

**What we are asking:** whether the state can be cleared, and whether there is a supported way for a
customer to tell a genuinely-stuck `Deleting` from one that is merely slow.

**Why it matters to us:** the resource cannot be finalised while the state is held, so anything
depending on it stays blocked indefinitely with no timeout and no error from the API.

**Note on diagnosing it from our side:** the error text visible in our system was a **cached reading
days old**, not a live one — so "the error says X" was misleading about the current state. We mention
it only so that if you ask us what the API is returning now, we will re-read rather than quote.

---

## 2. Two collection `GET` endpoints answer 404

Two collection endpoints return **404** where we expect an empty or populated collection:

- the alert-rules collection
- the HPC collection

This is already filed on the public tracker as **`Arubacloud/api#24`**.

**What we are asking:** whether a 404 on these collections is intended (for example when the
collection is empty, or when the feature is not enabled on the account), or a defect.

**Why it matters to us:** we cannot read back the identifier for resources of these two types, so two
fields stay unverifiable. **If 404-on-empty is intended, that is a complete answer** and we will
handle it — we just need to know which it is.

---

## 3. Eight OpenAPI documents declare `type: apiKey` for what is a bearer token

An upstream tracker issue asks for **8** `type: apiKey` security-scheme declarations to be aligned to
`type: http, scheme: bearer`.

**What we are asking:** whether that correction is planned, and roughly when the documents would be
republished.

**Why it matters to us:** we vendor the documents **byte-for-byte and never modify them** — our
tooling adapts to whatever the documents say. So we are not asking for a workaround; we are asking
when the snapshot is worth refreshing. **No answer is needed if the answer is "not planned"** — we
will simply keep the current snapshot.

---

## 4. The open case on the retained volume

We are holding one block-storage volume specifically as evidence for the existing support case and
have deliberately not deleted it.

**What we are asking:** whether the case still needs the volume retained, or whether we may release
it.

**Why it matters to us:** it is billing while retained, and we would rather release it than hold it
indefinitely — but not before the case no longer needs it.

---

## What we are NOT asking for

- **No code change on your side for item 3.** We adapt to the documents as published.
- **No access to our account** beyond what the existing case already covers.
- Items 2 and 3 are answerable with a yes/no plus intent; only item 1 needs an action.
