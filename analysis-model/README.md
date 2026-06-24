# Analysis Model Branch System

This directory manages the baseball analysis model like a lightweight Git workflow.

## Structure

- `main.md`: The currently approved production model.
- `branches/`: Experimental model changes that are being tested.
- `reviews/`: Game reviews used as evidence for model changes.
- `merge_log.md`: Accepted changes merged into `main.md`.
- `rejected.md`: Ideas rejected or paused after review.

## Workflow

1. Add a model idea as a branch file in `branches/`.
2. Test it against game analysis and reviews.
3. If it improves decisions, merge the rule into `main.md`.
4. Record the reason in `merge_log.md`.
5. If it fails or lacks evidence, move the idea to `rejected.md`.

