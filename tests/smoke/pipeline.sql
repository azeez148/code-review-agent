-- One queued review run with its outbox message, as the webhook handler would create
-- it. Used by the CI smoke test and by the recovery sweep tests.
INSERT INTO installations (github_installation_id, github_account_id, account_login, account_type)
VALUES (1, 1, 'smoke', 'User');
INSERT INTO repositories (installation_id, github_repo_id, full_name, is_private)
SELECT id, 1, 'smoke/repo', true FROM installations;
INSERT INTO pull_requests (repository_id, number, github_pr_id, author_login, author_type, state,
  is_draft, is_fork, merged, base_ref, base_sha, head_ref, head_sha, github_updated_at)
SELECT id, 1, 1, 'smoke', 'User', 'open', false, false, false, 'main', 'a', 'f', 'b', now()
FROM repositories;
INSERT INTO review_runs (pull_request_id, head_sha, base_sha, trigger, idempotency_key)
SELECT id, 'b', 'a', 'pull_request', 'smoke' FROM pull_requests;
INSERT INTO outbox_messages (topic, payload)
SELECT 'review_run', jsonb_build_object('run_id', id) FROM review_runs;
