# Attempts at improving the agents

Every change tried through the `improve-agents` skill, kept or dropped, newest first. Read it before proposing
one, so a dropped idea isn't tried again without a new reason. No transaction rows here, only patterns and counts.

| Date | Weakness | Change | Worked on | Held out | Outcome |
|---|---|---|---|---|---|
| 2026-12-21 | Unflagged misses at stores that sell many things: a new store or order number makes a known merchant look new to `History.is_split` | Also check the split by merchant (the text before the first number), at 90%, 95% and "any second account" | January–August: caught none of the 11 unflagged misses a pass, and flagged 5–6 more rows | Not run | **Dropped.** It looked right only from the September–November misses, which had already been read |

**Months already read:** September–November 2026 (the replay baseline's misses were read on 2026-12-21). They
still catch regressions, but they aren't a clean test. December 2026 is the first month that will be.
