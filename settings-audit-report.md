# Settings audit: docs/REFERENCE.md vs src/swarm/core/settings.py

Verdict: the Optional-settings table is in exact sync - no stale or missing rows among all 349 settings (294 SETTINGS + 55 lanes.NAME.*). The stale/missing settings are the config keys REFERENCE.md documents outside that table, which settings.py does not list.

Findings (documented in REFERENCE.md, absent from settings.py rows, read raw in code):
- frames.build, frames.rv, frames.scan, frames.plan, frames.deepseek_line, frames.templates - REFERENCE.md:241; read src/swarm/core/prompt.py:39-45,227; no row among settings.py:235-243, so `swarm config` never lists them.
- bounds - REFERENCE.md:230; read src/swarm/core/allocator.py:309 raw; no SETTINGS row.
- review.count, review.other_model - REFERENCE.md:201-202; validated src/swarm/core/config.py:371-372; no rows settings.py:256-260.
- landing.auto/tests/pr_only/local_auto/pass_budget_s/hold/one_resolver_per_repo - REFERENCE.md:217-224 (landing.per_tick does exist, settings.py:162).
- lanes tool/model/gateway/privacy/cap/time_limit_s/cost - REFERENCE.md:172-181 (config.py:33 LANE_KEYS) and pinned_only REFERENCE.md:181 read src/swarm/core/queue.py:801 raw; all absent from LANE_SETTINGS settings.py:358-417.
- kinds.build/review/scan REFERENCE.md:187 and repos.workspace/public/safe/private/shared_dirs/shared_inputs/parallel/unowned REFERENCE.md:188-193 absent from SETTINGS (only repos.extra_private, settings.py:233).

Stale wording: REFERENCE.md:221 `per_tick` "Most branches handled per repo in one pass" disagrees with settings.py:162 / REFERENCE.md:363 "Branches of one repo tested in one landing pass" for the same key landing.per_tick (read src/swarm/core/landing/train.py:63).

Evidence: tests/test_docs_parity.py::test_reference_settings_table_is_exact PASSED - asserts docs/REFERENCE.md's table block equals settings.reference() byte-for-byte; it does NOT cover prose keys outside the table, which is where the findings are. tests/test_settings.py::test_the_reference_page_holds_the_table and ::test_the_reference_lists_every_site_and_tuning_key PASSED likewise.
Exact command run: uv run --frozen python -m pytest tests/test_docs_parity.py tests/test_settings.py -q -p no:cacheprovider (12 passed). Not run: the full suite (boxrun ... tests -q -n 8) per host rules; nothing else in the checkout was changed.
