# Patent claim → prior-art paragraph dataset (v9: strict test, large training set)

Built from public USPTO Open Data Portal data (public domain). Every row is one rejected patent claim paired with
the paragraphs the examiner cited against it.

## Task

Input: a rejected claim, with the full text of every claim it depends on. Output: one (reference publication,
paragraph) that the examiner cited against it. Any one of the cited pairs counts as correct. The answer options are
every paragraph in `corpus/`, so the model must find both the right reference and the right paragraph.

## Files

| Folder | Contents |
|---|---|
| `train/` | training claims: office actions **before** the test cutoff date (see `stats.json`), from families not in test. Labels from the large, looser tier (see below). |
| `train_after_cutoff/` | extra training claims from office actions **on or after** the cutoff (families not in test). Leave these out when you measure on `test/` with a strict time split; add them for a final production model. |
| `test/` | held-out claims: the newest office actions (on or after the cutoff), **strict labels only**, whole patent families held out. |
| `corpus/` | the answer bank: every paragraph of every cited publication, one line per publication: `{"pub", "kind", "date", "paragraphs": {"1": text, ...}}`. `date` is the publication date. |
| `evaluate.py` | scorer: `python3 evaluate.py predictions.jsonl test/` |
| `stats.json` | counts from the build, including `test_cutoff_office_action_date` |
| `audit/audit.jsonl.gz` | ~1,000 rows (≈70% test, ≈30% train) with the office-action text and cited paragraph text, for hand checks |

`work/` and `state/` are build internals.

## Row fields

- `id`: `<application>-<claim number>`
- `claim_text_with_parents`: the claim with every claim it depends on, root first. Use this as the model input.
- `claim_text`: the claim alone, as published.
- `answers`: list of `[publication, paragraph]`. `publication` is the 11-digit US pre-grant publication number
  (`20150109202` = US 2015/0109202); `paragraph` is the printed paragraph number ([0009] → 9) and is a key in
  that publication's `corpus` entry. Every answer exists in the corpus.
- `strict_answers`: the strict-tier answers when this office action passed the strict parser, else `null`. In
  `test/` they equal `answers`. In training files they let you compare training on strict vs. loose labels.
- `quote_verified`: answers where the examiner quoted the paragraph and the quote was found in its text.
- `filed`: the application's filing date. `effective_date`: the earliest of the filing date and any parent /
  provisional filing date the publication claims. **Filter candidates to publications dated before
  `effective_date`** (corpus `date`) in training and evaluation: an examiner could not cite anything later.
- `office_action_date`, `art_unit`, `independent`, `application`, `publication`, `family`.

## Two label tiers

Both come only from first-action non-final 35 U.S.C. 102/103 rejections whose claims are still the published
claims (no amendment, no cancelled claims, filed after the office-action archive starts in July 2007).

- **Strict (test set):** a paragraph citation is kept only when its reference is named unambiguously right before
  it; any ambiguous citation anywhere in the office action drops the whole action. Any quoted citation that
  doesn't match its paragraph text, or any cited paragraph missing from the corpus, removes the strict tier for
  that claim. A hand check of 1,000 office actions found the strict parser's citations 111 correct, 0 wrong, 1
  unclear; a later 100-row check of the delivered data found 0 extraction errors in 212 answers.
- **Loose (training):** where the strict tier exists it is used; otherwise citations are attributed to the nearest
  named reference in the claim's section (the earlier parser, measured at roughly 94% citation accuracy).
  Individual answers whose examiner quote doesn't match the paragraph, or whose paragraph is missing, are dropped;
  the claim is kept if any answer remains.

## Things to know

- Measured accuracy is a lower bound: the examiner's citations are one correct set, not the only one, and about
  1 in 200 examiner citations is itself wrong (e.g. a mistyped publication number).
- Only US pre-grant publications are answers; citations to granted patents, foreign references and admitted prior
  art are not used (their text is not in the corpus).
