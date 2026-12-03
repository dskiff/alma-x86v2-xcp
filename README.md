# image-digests

The ledger of every build of this repository's images on main, by commit:
`ledger.jsonl`, one JSON object per line, append-only. The release workflow
appends to it; see `scripts/release-ledger.py` on main for the format.

This branch shares no history with main. Don't merge it, rebase it or push to
it by hand.
