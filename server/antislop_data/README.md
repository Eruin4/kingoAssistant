# Reply detection data

`en/` contains the complete upstream lists from Antislop Sampler at the revision
recorded in `en/NOTICE`, with its Apache-2.0 license. The dated JSON files and
`slop_regexes.txt` are exact copies. Runtime patterns and weights are selected by
`en/patterns.json`; its three regexes transcribe the upstream text file without
the inline `(?i)` flag because the detector supplies case-insensitive matching.

To add a language, add a directory such as `ko/` with `patterns.json`, data files,
and the appropriate license/attribution, then restart. No code change is needed:

```json
{
  "sources": [
    {"file": "words.json", "kind": "word", "weight": 1.0},
    {"file": "phrases.json", "kind": "phrase", "weight": 2.0}
  ],
  "regexes": [
    {"pattern": "매번 .{1,10} 합니다", "prefix": "매번", "weight": 2.0}
  ]
}
```

Each source is a UTF-8 JSON array of strings or `[pattern, upstream_statistic]`
pairs. The statistic is ignored; the source's positive finite weight is used.
The example regex illustrates the schema, not a validated Korean slop rule.
Regexes must start with the declared nonempty literal prefix. Use trusted,
reviewed regexes with bounded work; stdlib `re` has no execution timeout.

Lists are loaded once per server process. Matching uses Unicode case folding,
literal punctuation/spacing, and Unicode word boundaries (letters, digits and
underscore). Regexes use `re.IGNORECASE` and the same outer boundaries. Literal
duplicates after case folding count once (first pack/source entry wins). Distinct
overlapping patterns and repeated occurrences each count, including word hits
inside phrase hits. Pack order is alphabetical, source order is manifest order.

`slop_index = 1000 * sum(hit weights) / whitespace-separated word count`.
Empty/blank text scores zero. Default weights are 1 for words and 2 for phrases
or regexes. These are local heuristic weights, not the paper's benchmark score
or upstream corpus counts. Short replies can have a high index from one hit;
the default enforcement threshold is 50 and should be tuned on real replies.

Positions are zero-based Python character offsets into the original reply,
`[start, end)`, not UTF-8 byte offsets. English creative-writing lists can flag
legitimate wording and will usually miss Korean phraseology. A zero score does
not establish that a reply has good style.
