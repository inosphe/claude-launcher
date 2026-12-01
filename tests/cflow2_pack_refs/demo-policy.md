---
title: Demo policy (fixture for tests/test_cflow2_pack_refs.py)
description: A pack whose sections a v2 workflow inlines with ${pack:demo-policy#<id>}.
---
## Demo policy

Intro text that belongs to no addressed section.

### Run the targeted tests first {#targeted-first}

Run the targeted modules before the full sweep.

```bash
# a comment line, not a heading {#not-a-section}
pytest tests/test_x.py
```

#### Exception for docs-only rounds {#docs-only}

A round that changes only docs skips the run.

### Report the receipt {#receipt}

Quote the receipt path in the report.
