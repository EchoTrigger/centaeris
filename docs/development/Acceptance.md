# Reproducible product acceptance

Record the source revision, image digests, toolchain and settings used. Use
a disposable deployment with synthetic data. Restrict endpoint access to
the evaluator. Keep secrets, cookies and document contents out of reports.

## Hosted Run

1. Sign in and select an enabled model in an authorized workspace. Send a
   short prompt with local tools disabled. Require a completed reply and a
   durable session. Confirm the model request required no local command host.
2. Reload the session and ask a follow-up that depends on the previous turn.
   Compare the final answer, event order and model receipts before and after
   reconnect. Verify that duplicate delivery does not create a second receipt.
3. In a controlled tool scenario, exercise a denied operation and verify the
   agent can finish. Withhold acknowledgement of a write and observe that the
   original operation is checked without repeating it.
4. Cancel a request. Check that the cancelled turn stays terminal and any
   subsequently reported usage settles against its original attempt.

## Document access and local tools

Upload a synthetic document with a unique phrase. Verify an authorized
answer and citation against the original passage. Repeat with a user lacking
access and confirm the content is absent. Include the configured reranker
only when testing that route.

For local command acceptance, prepare the
[Linux tool host](../../scripts/workspace/local-compute/Srt.md).
Use a synthetic workbook with known formulas. Check the downloaded output,
including cell values and preserved formulas. Confirm the temporary
environment ends when the run finishes and only published files remain.

## Deployment

Follow the [release gate](../workspace/eval/ReleaseGate.md). Report fresh
install and historical upgrade separately. Distinguish passing checks from
skipped, failed and unexecuted checks. The [testing guide](Testing.md)
describes automated scope and manual presentation review.
