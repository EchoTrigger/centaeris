# Frozen transcript contracts

The four JSON files preserve the v1 block and envelope formats used by stored
transcripts. They include serialized examples for API and Web tests. Retain them
when adding new formats so older conversations remain readable.

Run `python scripts/workspace/transcript-schema.py --check` from the repository
root to verify the original bytes. No exporter or running service is required.
The API checks JSON Schema plus identities, decimal ranges, UTF-8 byte budgets,
content references, ordering and request binding. The Web reader tests exercise
the same block samples.
