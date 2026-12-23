"""Unittest wrapper for detached worker host transport cases."""

from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile
import unittest

from worker_host_cases import (
    abandoned_launch_removes_private_request_at_timeout,
    cleanup_waits_for_a_committed_application_and_verified_exit,
    credentials_stay_out_of_worker_results_and_logs,
    default_fixtures_ignore_inherited_native_hosts,
    hc_autostart_blocked_when_unresolved_running_worker_exists,
    hc_autostarts_on_clean_run_and_keeps_hc_status_readonly,
    hc_is_required_and_daemon_notifications_can_reach_herdr,
    lost_ack_and_live_reattachment_use_one_provider,
    maintenance_expires_abandoned_requests_with_hc_offline,
    numeric_settings_preserve_structured_evidence,
    provider_inactivity_and_unavailable_host_preserve_reservation,
    saved_result_cannot_be_substituted_between_attempts,
    saved_result_survives_reattachment,
    short_local_credential_stays_out_of_worker_evidence,
    uncertainty_cleans_requests_and_never_retries,
)


class TestRunweldWorkerHost(unittest.TestCase):
    def _run_case(self, case) -> None:
        with tempfile.TemporaryDirectory(prefix="rw11-host-") as directory:
            asyncio.run(case(Path(directory).resolve()))

    def test_hc_is_required_and_daemon_notifications_can_reach_herdr(self) -> None:
        self._run_case(hc_is_required_and_daemon_notifications_can_reach_herdr)

    def test_hc_autostarts_on_clean_run_and_keeps_hc_status_readonly(self) -> None:
        self._run_case(hc_autostarts_on_clean_run_and_keeps_hc_status_readonly)

    def test_hc_autostart_blocked_when_unresolved_running_worker_exists(self) -> None:
        self._run_case(hc_autostart_blocked_when_unresolved_running_worker_exists)

    def test_saved_result_survives_reattachment(self) -> None:
        self._run_case(saved_result_survives_reattachment)

    def test_lost_ack_and_live_reattachment_use_one_provider(self) -> None:
        self._run_case(lost_ack_and_live_reattachment_use_one_provider)

    def test_uncertainty_cleans_requests_and_never_retries(self) -> None:
        self._run_case(uncertainty_cleans_requests_and_never_retries)

    def test_provider_inactivity_and_unavailable_host_preserve_reservation(self) -> None:
        self._run_case(provider_inactivity_and_unavailable_host_preserve_reservation)

    def test_abandoned_launch_removes_private_request_at_timeout(self) -> None:
        self._run_case(abandoned_launch_removes_private_request_at_timeout)

    def test_maintenance_expires_abandoned_requests_with_hc_offline(self) -> None:
        self._run_case(maintenance_expires_abandoned_requests_with_hc_offline)

    def test_default_fixtures_ignore_inherited_native_hosts(self) -> None:
        self._run_case(default_fixtures_ignore_inherited_native_hosts)

    def test_saved_result_cannot_be_substituted_between_attempts(self) -> None:
        self._run_case(saved_result_cannot_be_substituted_between_attempts)

    def test_numeric_settings_preserve_structured_evidence(self) -> None:
        self._run_case(numeric_settings_preserve_structured_evidence)

    def test_credentials_stay_out_of_worker_results_and_logs(self) -> None:
        self._run_case(credentials_stay_out_of_worker_results_and_logs)

    def test_short_local_credential_stays_out_of_worker_evidence(self) -> None:
        self._run_case(short_local_credential_stays_out_of_worker_evidence)

    def test_cleanup_waits_for_a_committed_application_and_verified_exit(self) -> None:
        self._run_case(cleanup_waits_for_a_committed_application_and_verified_exit)


if __name__ == "__main__":
    unittest.main()
