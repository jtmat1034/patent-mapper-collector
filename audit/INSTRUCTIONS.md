# Audit instructions: patent claim → cited paragraph dataset

You are checking rows of a dataset built automatically from USPTO office actions. Each row is one rejected patent
claim and the (publication, paragraph) answers the scraper extracted as the examiner's citations against that claim.
Your job is to decide, for every answer, whether the office action really cites that paragraph of that publication
against that claim. You are checking the **extraction**, not whether the examiner was right.

## Input

Your batch file is a JSON list of rows. Each row has:
- `id` (`<application>-<claim number>`), `split` (`test` or `train`), `claim_number`
- `claim_text_with_parents`: the claim and the claims it depends on
- `answers`: up to 6 of `{reference, paragraph, paragraph_text}`. `reference` is an 11-digit US pre-grant publication
  number (`20150232681` = US 2015/0232681); `paragraph` is the printed paragraph number ([0042] → 42);
  `paragraph_text` is that paragraph's text from the publication. `n_answers` is the full count.
- `office_action_excerpts`: the parts of the office action that matter: rejection statements (which name is which
  publication number), the claim's own section, and every place a cited paragraph number appears. Excerpts are
  joined with "...".

Read the batch with Python if it is large.

## Verdict for each answer (pick exactly one)

- `CORRECT`: the office action cites this paragraph number of this publication for this claim (or for a claim
  group explicitly including it, or for a parent claim's limitation that this claim's section expressly relies on).
  The publication is identified either by its number or by a name that the rejection statement ties to that number.
- `WRONG_REFERENCE`: the paragraph number is cited, but for a different reference than this publication.
- `WRONG_CLAIM`: the citation exists but is given for other claims, not this one.
- `NOT_A_CITATION`: the number is not a citation to a prior-art publication (e.g. a paragraph of the applicant's own
  specification, of the office action itself, a claim number, a figure label, part of a range read wrongly).
- `NOT_FOUND`: you cannot find this paragraph cited anywhere in the excerpts for this claim.
- `UNCLEAR`: the excerpts are insufficient or genuinely ambiguous. Explain why in `note`.

Do not mark an answer wrong because the examiner's citation seems weak: if the examiner cited it, it is `CORRECT`.
If the examiner obviously made a typo (wrong publication named), the scraper reproducing it is `CORRECT`; say so in
`note`.

## Content check for each answer (pick one)

- `CONSISTENT`: `paragraph_text` plausibly supports what the examiner says it shows.
- `INCONSISTENT`: the text clearly does not match what the examiner says (a sign of a numbering or reference error).
- `CANT_TELL`: the text is missing or truncated, or the examiner's statement isn't visible.

## Row verdict

- `CORRECT` if every checked answer is `CORRECT`; `ERROR` if any is `WRONG_REFERENCE`, `WRONG_CLAIM` or
  `NOT_A_CITATION`; otherwise `UNCLEAR`.

## Output

Write one JSON line per row, in batch order, to the results path given in your task:

```
{"id": "...", "split": "...", "row_verdict": "CORRECT|ERROR|UNCLEAR",
 "answers": [{"reference": "...", "paragraph": 42, "verdict": "...", "content": "...", "note": "..."}],
 "note": "short evidence: the quoted office-action phrase that supports or contradicts the answer"}
```

Every answer in the row (up to 6) must appear. Keep notes short and quote the office action for anything that is
not `CORRECT`. Finish with a summary: counts of row verdicts, counts of answer verdicts, and each non-CORRECT answer
in one line.
