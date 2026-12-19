# PB970 illustrated article compiler (RFC #201)

Use complete, editorially reviewed Markdown. A figure is optional and should
reduce reading effort. Supply format `version: 1`, a title, Markdown and a
`figures` array. Put each ID in one unindented, standalone
`{{figure:ID}}` paragraph with a blank line on either side. Code fences and
inline code stay literal. For a plain answer, the usual Markdown route is
simpler. See the [synthetic article](../tests/fixtures/illustrated/article.json)
and [uneven numeric-x fixture](../tests/fixtures/illustrated/numeric-x.json).

Each visual requires a short ID, an alt description, a visible caption and a
source name (no URL). Four version-1 forms:

- `bars`: one unit, period and common upper bound/denominator; 1–6 exact
  labeled values. Send a separate figure for each incomparable metric.
- `lines`: one common unit, period, denominator and labeled axes. Supply
  2–6 ordered x labels and 1–2 equally long series. Without `x_values` the
  axis is explicitly ordinal: every neighboring label takes one equal step.
  To show actual distances between measurements, also supply `x_values`,
  one number per label in strictly increasing order, within ±10¹².
  The x-axis label should state the unit (e.g. "Время, минуты"). Exact values
  appear with the matching numbered group and series symbol. Connected segments
  guide the eye; no intermediate values are generated.
- `branch`: 2–8 identified nodes and up to 8 labeled directed edges.
  The graphic uses readable rows; the same source can branch to distinct
  destinations. Cycles are allowed, isolated nodes are not.
- `cards`: 1–6 left/right peers in aligned rows, with a neutral divider.
  Use `branch` for explicitly directed relationships and a Markdown table
  if exact cell comparison is more useful.

Figure limits: 8 figures maximum; labels have template-specific limits;
caption/alt/source 180 characters; at most 40 chapters. DejaVu Sans is the
existing runtime font. Figures use fixed minimum text sizing and actual
font measurement; text wraps or the compiler refuses dense layouts.
Missing values are invalid, not zero. Decimal literals must fit 80 characters
and preserve their decimal value on a binary64 shortest-decimal round trip;
unsupported precision is rejected, never silently rounded in a label.
Numeric clusters whose tick labels cannot fit within three rows are rejected.
SVGs are generated from templates only;
neither the renderer nor the packager fetches remote assets. The existing
offline Markdown policy preserves link labels and technical identifiers as
inert text; it refuses an article if essential content cannot be kept.
H1/H2 start chapters; the in-book TOC remains local.

## Local build and verification

```sh
python -m illustrated_epub tests/fixtures/illustrated/article.json synthetic.epub
python ready_epub.py --preflight synthetic.epub --sha256 <printed-sha256>
python -m pytest -q tests/test_illustrated_acceptance.py
```

Local build needs no credentials and never publishes. It writes one EPUB
atomically after preflight and prints bounded JSON. Builds repeat byte for
byte with the same versioned input and pinned runtime. Compare the digest
rather than the path. On a render/EPUB error the CLI leaves no new artifact;
existing output is not replaced. Extra JSON keys, duplicate keys, unsafe
figure data and placeholders that cannot be resolved are rejected.

## Explicit publication

`POST /internal/publish-illustrated` accepts the same UTF-8 JSON, less than
256 KiB, through the existing authenticated Unix listener, with the same
single slot and request read deadline. Final EPUB is capped at 8 MiB and
archive expansion at 64 MiB by the existing validator. The compiler calls
offline preflight before invoking the existing byte/hash-verified ready uploader
in single-attempt mode for this route only.
Identical bytes resolve to one content-addressed Dropbox artifact. Checked
receipt: `uploaded`, `filename`, `bytes`, `sha256`. An unconfirmed upload
reports artifact identity when available. Illustrated publication sends at
most one upload request; timeouts, rate limits, auth errors, redirects and
server errors do not replay it. Never infer PocketBook sync or physical
readability from Dropbox success.

The old rapid Markdown and ready-EPUB routes, Telegram bot/userbot, and
credentials are unchanged. Review this backend and its linked Toolset
adapter together. After owner approval only, rollout order is tg2book then
Toolset. Revert/disable the new client route first if rolling back; old
clients keep using their old endpoints. The existing master workflow may
deploy automatically; do not merge to obtain review.

## Replay and review evidence

Optional review tooling, not installed by the compiler or server:
`python -m pip install CairoSVG==2.8.2`.

```sh
PYTHONPATH=. python tools/illustrated/preview.py synthetic.epub /tmp/pb970-preview
PYTHONPATH=. python tools/illustrated/benchmark.py tests/fixtures/illustrated/article.json
```

The benchmark is three repeats per article (three visual cases and one
text-only control), local Linux x86-64 cloud workspace, Python 3.12.16,
CairoSVG 2.8.2. No live Dropbox; the last phase simulates verifying the
published bytes. See [timestamps and sizes](illustrated-benchmark.jsonl).
First preview pays font startup, later repetitions are warm; the benchmark
stores phases separately. After the review fixes, median totals were about
8.8/14.6/9.3 ms for replayed manual assets and 11.8/16.1/38.2 ms compiled
(trend/comparison/routing). The text-only control was 1.8 vs 1.9 ms.
The executable path is **not faster than the warm pre-authored replay**
on these fixtures.
The replay deliberately does not pretend that typing SVG, making visual
corrections or composing prose was timed. For an illustrated answer, the
operator's export, preview/correction, packaging and preflight steps are
internalized in one command or publication request; this is a workflow-step
reduction, not a measured wall-clock claim for human or agent authoring.
Next evidence: paired timed authoring runs from the same complete prose,
then a physical device reading/sync check after authorized rollout.

The preview tool shows figures at 825×1200 in 16-level grayscale with normal
and ×1.35 caption text; a figure's image typography is fixed to its SVG.
Inspect the fixture before uploading. Chrome/Cairo/font rendering is not
PocketBook certification. No QR, external assets or real user content.

Review build evidence for `pb970-illustrated/1.1`: the four-figure fixture
passes independent preflight at 6,318 bytes, SHA-256
`3be4890458b24ed02e0d59a9b19829ed71bd8e330a439f8a910aaf6a16ce1a22`.
The uneven 0/1/100-minute fixture passes at 4,079 bytes, SHA-256
`4f41556cff81c57947289db43a66e1f1541cb94edfa8a1e55c8319fb4d050b1e`.
