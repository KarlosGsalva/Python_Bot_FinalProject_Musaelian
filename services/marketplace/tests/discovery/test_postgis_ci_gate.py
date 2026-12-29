"""Infrastructure-free contract tests for the PostGIS integration CI gate."""

from __future__ import annotations

import re
import subprocess
import sys
import textwrap
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[4]
PYPROJECT_PATH = REPO_ROOT / "pyproject.toml"
MARKETPLACE_CI_PATH = REPO_ROOT / ".github" / "workflows" / "marketplace-ci.yml"

EXPECTED_POSTGIS_MARKER = (
    "postgis: requires disposable PostGIS-enabled Marketplace PostgreSQL test URLs"
)
EXPECTED_EXISTING_JOB_NAMES = (
    "Marketplace Core Quality Gates",
    "Marketplace Core Diagnostics",
    "Marketplace PostgreSQL Integration",
    "Marketplace Redis Integration",
    "Marketplace RabbitMQ Integration",
)
EXPECTED_CHECKOUT_PIN = (
    "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1"
)
EXPECTED_SETUP_UV_PIN = (
    "astral-sh/setup-uv@36300bab3f61b84e19f32b6bd26b7897f3c7e951 # v10.4.2"
)
EXPECTED_UV_CHECKSUM = (
    "f5721ccf97321af0b405ca7d615a830a332848e3dfb293bcd93e95c829ab37a9"
)

DB_MOD = "services.marketplace.tests.db.test_postgresql"
IDX_MOD = "services.marketplace.tests.discovery.test_postgres_spatial_index"
RAD_MOD = "services.marketplace.tests.discovery.test_postgres_spatial_radius"
SRC_MOD = "services.marketplace.tests.discovery.test_postgres_combined_search"

PAGE_MOD = "services.marketplace.tests.discovery.test_postgres_search_pagination"
REDIS_HTTP_MOD = "services.marketplace.tests.redis.test_http_discovery_search_redis"
REDIS_DETAIL_MOD = (
    "services.marketplace.tests.discovery.test_redis_public_detail_limits"
)
LIVE_HTTP_MOD = "services.marketplace.tests.http.test_discovery_search_live"
LIVE_DETAIL_MOD = "services.marketplace.tests.http.test_discovery_detail_live"

REQUIRED_REDIS_HTTP_TESTCASES: tuple[tuple[str, str], ...] = (
    (
        REDIS_HTTP_MOD,
        "test_http_disjoint_quotas_shifted_center_and_zero_db_session_on_429",
    ),
    (
        REDIS_HTTP_MOD,
        "test_http_concurrent_burst_enforces_exact_quota_without_overshoot",
    ),
    (
        REDIS_HTTP_MOD,
        "test_http_window_expiry_and_redis_outage_recovery_with_zero_db_sessions",
    ),
    (
        REDIS_HTTP_MOD,
        "test_http_post_quota_denials_consume_one_unit_and_skip_listing_query",
    ),
    (
        REDIS_DETAIL_MOD,
        "test_http_detail_30_of_60_boundary_non_sliding_ttl_actor_and_action_isolation",
    ),
    (
        REDIS_DETAIL_MOD,
        "test_http_detail_concurrent_burst_enforces_exact_30_admission",
    ),
    (
        REDIS_DETAIL_MOD,
        "test_http_detail_window_expiry_and_redis_outage_recovery_with_zero_db_sessions",
    ),
    (
        REDIS_DETAIL_MOD,
        "test_http_detail_pre_quota_invalid_zero_charge_and_post_quota_denials_charge",
    ),
)

REQUIRED_COMBINED_DISCOVERY_HTTP_TESTCASES: tuple[tuple[str, str], ...] = (
    (
        LIVE_HTTP_MOD,
        "test_live_runtime_transaction_isolation_single_session_and_read_only_enforcement",
    ),
    (
        LIVE_HTTP_MOD,
        "test_live_bounded_pool_recovery_across_init_cancel_cleanup_and_query_failures",
    ),
    (
        LIVE_HTTP_MOD,
        "test_live_combined_filters_pagination_transitions_reauth_and_privacy",
    ),
    (
        LIVE_HTTP_MOD,
        "test_live_persisted_super_moderator_obeys_uniform_http_quotas_with_zero_db_on_429",
    ),
    (
        LIVE_DETAIL_MOD,
        "test_live_detail_runtime_transaction_isolation_single_session_and_read_only_enforcement",
    ),
    (
        LIVE_DETAIL_MOD,
        "test_live_detail_bounded_pool_recovery_across_init_cancel_cleanup_and_query_failures",
    ),
    (
        LIVE_DETAIL_MOD,
        "test_live_detail_eligibility_transitions_reauth_uniform_404_and_privacy",
    ),
    (
        LIVE_DETAIL_MOD,
        "test_live_detail_persisted_super_moderator_obeys_uniform_http_quotas_with_zero_db_on_429_and_503",
    ),
)

REQUIRED_POSTGIS_TESTCASES: tuple[tuple[str, str], ...] = (
    (DB_MOD, "test_migration_round_trip"),
    (DB_MOD, "test_migrator_can_use_postgis"),
    (DB_MOD, "test_runtime_access"),
    (IDX_MOD, "test_spatial_index_catalog_metadata_and_predicate"),
    (IDX_MOD, "test_axis_order_srid_and_boundary_coordinates"),
    (IDX_MOD, "test_planner_uses_spatial_gist_index_with_bound_parameters"),
    (IDX_MOD, "test_eligibility_transitions_and_populated_round_trip"),
    (
        IDX_MOD,
        "test_runtime_role_cannot_alter_or_drop_spatial_index"
        "[DROP INDEX marketplace.ix_listings_public_eligible_location]",
    ),
    (
        IDX_MOD,
        "test_runtime_role_cannot_alter_or_drop_spatial_index"
        "[ALTER INDEX marketplace.ix_listings_public_eligible_location "
        "RENAME TO forbidden_index]",
    ),
    (
        IDX_MOD,
        "test_runtime_role_cannot_alter_or_drop_spatial_index"
        "[DELETE FROM marketplace.listings]",
    ),
    (
        IDX_MOD,
        "test_runtime_role_cannot_alter_or_drop_spatial_index"
        "[CREATE TABLE public.forbidden_spatial (id integer)]",
    ),
    (
        IDX_MOD,
        "test_runtime_role_cannot_alter_or_drop_spatial_index[DROP EXTENSION postgis]",
    ),
    (RAD_MOD, "test_mean_sphere_agrees_with_domain_within_one_millimeter"),
    (RAD_MOD, "test_all_boundaries_and_same_point"),
    (RAD_MOD, "test_spheroid_counterexample_and_composable_predicate"),
    (RAD_MOD, "test_date_line_and_antipodes"),
    (RAD_MOD, "test_only_current_public_listings_with_coordinates"),
    (
        RAD_MOD,
        "test_material_coordinate_edit_invalidates_approval_and_excludes_listing",
    ),
    (RAD_MOD, "test_permanent_deletion_excludes_listing"),
    (RAD_MOD, "test_production_plan_uses_partial_gist[default]"),
    (RAD_MOD, "test_production_plan_uses_partial_gist[generic]"),
    (RAD_MOD, "test_aborted_transaction_is_not_an_empty_search"),
    (SRC_MOD, "test_migration_0010_bounded_backfill_constraints_and_round_trip"),
    (
        SRC_MOD,
        "test_write_paths_preserve_normalized_text_across_rollback_and_conflict",
    ),
    (SRC_MOD, "test_core_parity_matrix_for_all_filters_and_unicode_semantics"),
    (
        SRC_MOD,
        "test_single_statement_city_validation_concurrent_transition_and_historical_cities",
    ),
    (SRC_MOD, "test_lifecycle_reapproval_and_isolated_deletion_exclusion"),
    (SRC_MOD, "test_combined_radius_plan_uses_partial_gist_index[default]"),
    (SRC_MOD, "test_combined_radius_plan_uses_partial_gist_index[generic]"),
    (
        SRC_MOD,
        "test_privacy_read_only_aborted_transaction_and_corrupted_approved_rows",
    ),
    (PAGE_MOD, "test_ordered_navigation_against_reference[999]"),
    (PAGE_MOD, "test_ordered_navigation_against_reference[1000]"),
    (PAGE_MOD, "test_ordered_navigation_against_reference[1001]"),
    (PAGE_MOD, "test_ordered_navigation_against_reference[1021]"),
    (PAGE_MOD, "test_all_filters_and_public_projection"),
    (PAGE_MOD, "test_visibility_and_catalog_transitions"),
    (PAGE_MOD, "test_populated_ordering_index_migration"),
    (PAGE_MOD, "test_bound_ordering_plans[default]"),
    (PAGE_MOD, "test_bound_ordering_plans[generic]"),
)


def _extract_job_block(workflow_text: str, job_id: str) -> str:
    pattern = re.compile(
        rf"^  {re.escape(job_id)}:\n(.*?)(?=^  [a-z0-9-]+:\n|\Z)",
        flags=re.MULTILINE | re.DOTALL,
    )
    match = pattern.search(workflow_text)
    assert match is not None, f"Missing job {job_id!r} in marketplace-ci.yml"
    return match.group(0)


def _extract_junit_gate_script(
    job_block: str, junit_filename: str = "postgis-junit.xml"
) -> str:
    pattern = re.compile(
        r'"\$UV_PROJECT_ENVIRONMENT/bin/python" -I -B - '
        rf'"\$RUNNER_TEMP/{re.escape(junit_filename)}" <<\'PY\'\n(.*?)\n\s+PY',
        flags=re.DOTALL,
    )
    match = pattern.search(job_block)
    assert match is not None, f"Missing embedded JUnit XML gate for {junit_filename}"
    return textwrap.dedent(match.group(1))


def _write_junit_xml(
    path: Path,
    cases: list[tuple[str, str, str | None]],
) -> None:
    root = ET.Element("testsuites")
    skipped = sum(1 for _, _, status in cases if status == "skipped")
    failures = sum(1 for _, _, status in cases if status == "failure")
    errors = sum(1 for _, _, status in cases if status == "error")
    suite = ET.SubElement(
        root,
        "testsuite",
        attrib={
            "name": "pytest",
            "tests": str(len(cases)),
            "skipped": str(skipped),
            "failures": str(failures),
            "errors": str(errors),
        },
    )
    for classname, name, status in cases:
        tc = ET.SubElement(
            suite, "testcase", attrib={"classname": classname, "name": name}
        )
        if status is not None:
            ET.SubElement(tc, status, attrib={"message": f"synthetic {status}"})
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def test_pyproject_registers_strict_postgis_marker() -> None:
    config = tomllib.loads(PYPROJECT_PATH.read_text(encoding="utf-8"))
    pytest_cfg = config["tool"]["pytest"]
    assert pytest_cfg["strict_markers"] is True
    markers = pytest_cfg["markers"]
    assert EXPECTED_POSTGIS_MARKER in markers
    for prefix in ("postgres:", "redis:", "rabbitmq:", "postgis:"):
        assert any(marker.startswith(prefix) for marker in markers)


def test_marketplace_ci_preserves_triggers_permissions_and_existing_jobs() -> None:
    workflow = MARKETPLACE_CI_PATH.read_text(encoding="utf-8")
    assert "permissions:\n  contents: read" in workflow
    assert "branches: [refactor/rebuild-marketplace]" in workflow
    assert "workflow_dispatch:" in workflow
    assert "paths:" not in workflow
    assert "paths-ignore:" not in workflow
    for display_name in EXPECTED_EXISTING_JOB_NAMES:
        assert f"name: {display_name}" in workflow


def test_isolated_runtime_wheel_verifies_spatial_modules() -> None:
    workflow = MARKETPLACE_CI_PATH.read_text(encoding="utf-8")
    core_job = _extract_job_block(workflow, "marketplace-core")
    for module in (
        "search_pagination",
        "search_rows",
        "search_runner",
        "detail_query",
        "detail_runner",
    ):
        assert (
            f'"marketplace.discovery.infrastructure.{module}": '
            f'"marketplace/discovery/infrastructure/{module}.py"' in core_job
        )
    for http_mod in ("discovery_schemas", "discovery"):
        assert (
            f'"marketplace.http.{http_mod}": "marketplace/http/{http_mod}.py"'
            in core_job
        )
    assert (
        '"marketplace.discovery.domain.radius_matching": '
        '"marketplace/discovery/domain/radius_matching.py"' in core_job
    )
    assert (
        '"marketplace.discovery.infrastructure.spatial": '
        '"marketplace/discovery/infrastructure/spatial.py"' in core_job
    )
    assert (
        '"marketplace.discovery.infrastructure.search_filters": '
        '"marketplace/discovery/infrastructure/search_filters.py"' in core_job
    )
    assert (
        '"marketplace.discovery.infrastructure.search_query": '
        '"marketplace/discovery/infrastructure/search_query.py"' in core_job
    )


def test_postgis_ci_job_contract_security_and_cleanup_ordering() -> None:
    workflow = MARKETPLACE_CI_PATH.read_text(encoding="utf-8")
    pg_job = _extract_job_block(workflow, "marketplace-postgres-integration")
    redis_job = _extract_job_block(workflow, "marketplace-redis-integration")
    job = _extract_job_block(workflow, "marketplace-postgis-integration")

    # Single-backend jobs exclude combined PostGIS+Redis tests cleanly.
    assert '-m "postgres and not redis and not rabbitmq"' in pg_job
    assert '-m "redis and not postgres and not postgis and not rabbitmq"' in redis_job

    assert "name: Marketplace PostGIS Integration" in job
    assert "runs-on: ubuntu-latest" in job
    assert "timeout-minutes: 15" in job
    assert EXPECTED_CHECKOUT_PIN in job
    assert "persist-credentials: false" in job
    assert EXPECTED_SETUP_UV_PIN in job
    assert f"checksum: {EXPECTED_UV_CHECKSUM}" in job
    assert "require-checksums: true" in job
    assert "enable-cache: false" in job
    assert "uv sync --locked --all-packages --group dev" in job

    # GEO09-R1: POSTGIS_DB_PROJECT must be recorded in GITHUB_ENV before Compose up.
    env_record_idx = job.index(
        'printf \'POSTGIS_DB_PROJECT=%s\\n\' "$project" >> "$GITHUB_ENV"'
    )
    compose_up_idx = job.index(
        'docker compose --env-file /dev/null -p "$project" '
        "-f docker/marketplace-db.compose.yml up -d --wait --wait-timeout 90"
    )
    assert env_record_idx < compose_up_idx

    # Synthetic credentials, loopback ephemeral port, no bootstrap password in GITHUB_ENV.
    assert "export MARKETPLACE_DB_PORT=0" in job
    assert "^127\\.0\\.0\\.1:([0-9]+)$" in job
    assert "sort -u | wc -l)" in job
    assert 'printf \'::add-mask::%s\\n\' "$app_url" "$migration_url"' in job
    github_env_blocks = re.findall(r'printf[^\n]*(?:\\\n[^\n]*)*>> "\$GITHUB_ENV"', job)
    assert len(github_env_blocks) == 5
    assert all("POSTGRES_PASSWORD" not in block for block in github_env_blocks)

    # Combined PostGIS+Redis setup records POSTGIS_REDIS_PROJECT before Compose up.
    redis_env_idx = job.index(
        'printf \'POSTGIS_REDIS_PROJECT=%s\\n\' "$redis_project" >> "$GITHUB_ENV"'
    )
    redis_up_idx = job.index(
        'docker compose --env-file /dev/null -p "$redis_project" '
        "-f docker/redis.compose.yml up -d --wait --wait-timeout 90 redis-test"
    )
    assert redis_env_idx < redis_up_idx
    assert "export REDIS_TEST_PORT=0" in job
    assert "printf '::add-mask::%s\\n' \"$redis_url\"" in job
    assert "MARKETPLACE_TEST_REDIS_URL" in job

    # GEO09-R2: Container-local bootstrap psql verifies PostGIS and maintenance/template exclusion.
    assert 'docker exec "$POSTGIS_DB_CONTAINER" psql -X -U postgres -d "$db"' in job
    assert "for db in marketplace marketplace_test; do" in job
    assert "for db in postgres template1; do" in job
    assert "public.PostGIS_Lib_Version()" in job
    assert "extowner::regrole::text" in job
    assert "extnamespace::regnamespace::text" in job

    assert "downgrade 0010" in job
    assert "check_state 0011" in job
    # Alembic 0011 -> 0010 -> 0009 -> 0008 -> base -> head search & spatial verification.
    assert "upgrade head" in job
    assert "downgrade 0009" in job
    assert "downgrade 0008" in job
    assert "downgrade base" in job
    assert "ix_listings_public_eligible_location" in job
    assert "normalized_title" in job
    assert "normalized_description" in job
    assert (
        "unset MARKETPLACE_TEST_DATABASE_URL MARKETPLACE_TEST_MIGRATION_DATABASE_URL"
        in job
    )

    # Suite execution, dev DB isolation, and always-on dual guarded teardown.
    assert (
        '-m "postgis and not redis and not rabbitmq" services/marketplace/tests' in job
    )
    assert '--junitxml="$RUNNER_TEMP/postgis-junit.xml"' in job
    assert (
        '-m "postgres and postgis and redis and not rabbitmq" services/marketplace/tests'
        in job
    )
    assert '--junitxml="$RUNNER_TEMP/discovery-http-junit.xml"' in job
    assert 'dbname="marketplace"' in job
    assert "unquote(" in job
    assert "if: always()" in job
    assert '[[ "$POSTGIS_DB_PROJECT" =~ ^ci-[a-z0-9-]+$ ]]' in job
    assert '[[ "$POSTGIS_REDIS_PROJECT" =~ ^ci-[a-z0-9-]+$ ]]' in job
    assert (
        'docker compose --env-file /dev/null -p "$POSTGIS_DB_PROJECT" '
        "-f docker/marketplace-db.compose.yml down -v" in job
    )
    assert (
        'docker compose --env-file /dev/null -p "$POSTGIS_REDIS_PROJECT" '
        "-f docker/redis.compose.yml down -v" in job
    )
    assert 'exit "$status"' in job


def test_postgis_junit_gate_accepts_ordering_and_existing_cases_and_rejects_failures(
    tmp_path: Path,
) -> None:
    assert len(REQUIRED_POSTGIS_TESTCASES) == 39
    workflow = MARKETPLACE_CI_PATH.read_text(encoding="utf-8")
    job = _extract_job_block(workflow, "marketplace-postgis-integration")
    gate_script = _extract_junit_gate_script(job)

    def run_gate(
        cases: list[tuple[str, str, str | None]], name: str
    ) -> subprocess.CompletedProcess[str]:
        xml_path = tmp_path / name
        _write_junit_xml(xml_path, cases)
        return subprocess.run(
            [sys.executable, "-I", "-B", "-c", gate_script, str(xml_path)],
            capture_output=True,
            text=True,
            check=False,
        )

    # Every pre-existing and newly required identity must pass.
    passing_cases = [(cls, tc, None) for cls, tc in REQUIRED_POSTGIS_TESTCASES]
    ok = run_gate(passing_cases, "all_pass.xml")
    assert ok.returncode == 0, ok.stderr + ok.stdout

    for index, (module, case) in enumerate(REQUIRED_POSTGIS_TESTCASES):
        if module == PAGE_MOD:
            assert (
                run_gate(
                    passing_cases[:index] + passing_cases[index + 1 :],
                    f"missing-{index}.xml",
                ).returncode
                != 0
            ), case

    # Negative 1: missing one spatial testcase.
    missing_one = run_gate(passing_cases[:-1], "missing_one.xml")
    assert missing_one.returncode != 0

    # Negative 2: one testcase skipped.
    one_skipped = list(passing_cases)
    one_skipped[0] = (one_skipped[0][0], one_skipped[0][1], "skipped")
    skipped_res = run_gate(one_skipped, "one_skipped.xml")
    assert skipped_res.returncode != 0

    # Negative 3: one testcase failed.
    one_failed = list(passing_cases)
    one_failed[3] = (one_failed[3][0], one_failed[3][1], "failure")
    failed_res = run_gate(one_failed, "one_failed.xml")
    assert failed_res.returncode != 0

    # Negative 4: one testcase errored.
    one_errored = list(passing_cases)
    one_errored[-1] = (one_errored[-1][0], one_errored[-1][1], "error")
    errored_res = run_gate(one_errored, "one_errored.xml")
    assert errored_res.returncode != 0

    # Negative 5: empty suite.
    empty_res = run_gate([], "empty.xml")
    assert empty_res.returncode != 0


def test_spatial_test_modules_declare_postgis_marker_alongside_postgres() -> None:
    spatial_modules = (
        REPO_ROOT / "services/marketplace/tests/db/test_postgresql.py",
        REPO_ROOT
        / "services/marketplace/tests/discovery/test_postgres_spatial_index.py",
        REPO_ROOT
        / "services/marketplace/tests/discovery/test_postgres_spatial_radius.py",
        REPO_ROOT
        / "services/marketplace/tests/discovery/test_postgres_combined_search.py",
    )
    for module_path in spatial_modules:
        content = module_path.read_text(encoding="utf-8")
        assert "pytestmark = [pytest.mark.postgres, pytest.mark.postgis]" in content


def test_postgis_workflow_shell_blocks_and_teardown_guard(tmp_path: Path) -> None:
    workflow = MARKETPLACE_CI_PATH.read_text(encoding="utf-8")
    job = _extract_job_block(workflow, "marketplace-postgis-integration")

    run_blocks = re.findall(
        r"^        run: \|\n((?:          .*|\s*)\n(?:(?:          .*|\s*)\n)*)",
        job,
        flags=re.MULTILINE,
    )
    assert len(run_blocks) == 9
    for idx, block in enumerate(run_blocks):
        script = textwrap.dedent(block)
        syntax = subprocess.run(
            ["bash", "-n"],
            input=script,
            text=True,
            capture_output=True,
            check=False,
        )
        assert syntax.returncode == 0, f"Step {idx} syntax error: {syntax.stderr}"

    teardown_script = textwrap.dedent(run_blocks[-1])
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    log_file = tmp_path / "docker.log"
    fake_docker = bin_dir / "docker"
    fake_docker.write_text(
        "#!/usr/bin/env bash\n"
        f'printf "%s\\n" "$*" >> "{log_file}"\n'
        'exit "${FAKE_DOCKER_EXIT:-0}"\n',
        encoding="utf-8",
    )
    fake_docker.chmod(0o755)
    base_env = {"PATH": f"{bin_dir}:/usr/bin:/bin"}

    # Unset project name exits cleanly without invoking docker.
    res_unset = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", teardown_script],
        env=base_env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_unset.returncode == 0
    assert not log_file.exists()

    # Invalid project name fails closed without invoking docker.
    res_invalid = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", teardown_script],
        env={**base_env, "POSTGIS_DB_PROJECT": "not-ci-project"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_invalid.returncode != 0
    assert not log_file.exists()

    # Invalid Redis project name fails closed without invoking docker.
    res_invalid_redis = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", teardown_script],
        env={**base_env, "POSTGIS_REDIS_PROJECT": "not-ci-redis"},
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_invalid_redis.returncode != 0
    assert not log_file.exists()

    # Valid dual project names invoke both compose down -v commands cleanly.
    res_ok = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", teardown_script],
        env={
            **base_env,
            "POSTGIS_DB_PROJECT": "ci-mp-postgis-a1b2c3d4e5f6",
            "POSTGIS_REDIS_PROJECT": "ci-mp-postgis-redis-a1b2c3d4e5f6",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_ok.returncode == 0
    assert log_file.read_text(encoding="utf-8").strip().splitlines() == [
        "compose --env-file /dev/null -p ci-mp-postgis-a1b2c3d4e5f6 "
        "-f docker/marketplace-db.compose.yml down -v",
        "compose --env-file /dev/null -p ci-mp-postgis-redis-a1b2c3d4e5f6 "
        "-f docker/redis.compose.yml down -v",
    ]

    # Valid project name propagates docker teardown failure.
    res_fail = subprocess.run(
        ["bash", "-euo", "pipefail", "-c", teardown_script],
        env={
            **base_env,
            "POSTGIS_DB_PROJECT": "ci-mp-postgis-a1b2c3d4e5f6",
            "FAKE_DOCKER_EXIT": "1",
        },
        capture_output=True,
        text=True,
        check=False,
    )
    assert res_fail.returncode != 0


def _assert_junit_gate_enforces_required(
    tmp_path: Path,
    job_id: str,
    script: str,
    required: tuple[tuple[str, str], ...],
) -> None:
    def run_gate(
        cases: list[tuple[str, str, str | None]], filename: str
    ) -> subprocess.CompletedProcess[str]:
        xml_path = tmp_path / filename
        _write_junit_xml(xml_path, cases)
        return subprocess.run(
            [sys.executable, "-I", "-B", "-c", script, str(xml_path)],
            capture_output=True,
            text=True,
            check=False,
        )

    passing = [(cls, tc, None) for cls, tc in required]
    ok = run_gate(passing, f"{job_id}-ok.xml")
    assert ok.returncode == 0, ok.stderr + ok.stdout
    for idx, (_cls, name) in enumerate(required):
        dropped = passing[:idx] + passing[idx + 1 :]
        assert run_gate(dropped, f"{job_id}-missing-{idx}.xml").returncode != 0, name
    assert (
        run_gate(
            [(passing[0][0], passing[0][1], "skipped"), *passing[1:]],
            f"{job_id}-skip.xml",
        ).returncode
        != 0
    )
    assert (
        run_gate(
            [(passing[0][0], passing[0][1], "failure"), *passing[1:]],
            f"{job_id}-fail.xml",
        ).returncode
        != 0
    )
    assert (
        run_gate(
            [(passing[0][0], passing[0][1], "error"), *passing[1:]],
            f"{job_id}-error.xml",
        ).returncode
        != 0
    )
    assert run_gate([*passing, passing[0]], f"{job_id}-dup.xml").returncode != 0
    assert run_gate([], f"{job_id}-empty.xml").returncode != 0


def test_redis_and_combined_discovery_http_junit_gates(tmp_path: Path) -> None:
    workflow = MARKETPLACE_CI_PATH.read_text(encoding="utf-8")
    specs = (
        (
            "marketplace-redis-integration",
            "redis-junit.xml",
            REQUIRED_REDIS_HTTP_TESTCASES,
        ),
        (
            "marketplace-postgis-integration",
            "discovery-http-junit.xml",
            REQUIRED_COMBINED_DISCOVERY_HTTP_TESTCASES,
        ),
    )
    for job_id, xml_name, required in specs:
        job = _extract_job_block(workflow, job_id)
        gate_script = _extract_junit_gate_script(job, xml_name)
        _assert_junit_gate_enforces_required(tmp_path, job_id, gate_script, required)


def test_live_discovery_http_modules_declare_expected_markers() -> None:
    redis_search = (
        REPO_ROOT
        / "services/marketplace/tests/redis/test_http_discovery_search_redis.py"
    ).read_text(encoding="utf-8")
    assert "pytestmark = pytest.mark.redis" in redis_search

    redis_detail = (
        REPO_ROOT
        / "services/marketplace/tests/discovery/test_redis_public_detail_limits.py"
    ).read_text(encoding="utf-8")
    assert "pytestmark = pytest.mark.redis" in redis_detail
    for mod, name in REQUIRED_REDIS_HTTP_TESTCASES:
        if mod == REDIS_DETAIL_MOD:
            assert f"def {name}(" in redis_detail

    live_search = (
        REPO_ROOT / "services/marketplace/tests/http/test_discovery_search_live.py"
    ).read_text(encoding="utf-8")
    assert (
        "pytestmark = [pytest.mark.postgres, pytest.mark.postgis, pytest.mark.redis]"
        in live_search
    )

    live_detail = (
        REPO_ROOT / "services/marketplace/tests/http/test_discovery_detail_live.py"
    ).read_text(encoding="utf-8")
    assert (
        "pytestmark = [pytest.mark.postgres, pytest.mark.postgis, pytest.mark.redis]"
        in live_detail
    )
    for mod, name in REQUIRED_COMBINED_DISCOVERY_HTTP_TESTCASES:
        if mod == LIVE_DETAIL_MOD:
            assert f"def {name}(" in live_detail
