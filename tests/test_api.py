import base64
import json
import os
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, Mock, patch

from sam_terminal.domain import (
    Campaign,
    DuplicateSubmissionError,
    GoldenRule,
    NotFoundError,
    PageExpiredError,
    PageItem,
    PageOwnershipError,
    PageUnavailableError,
    RatingInput,
    ValidationError,
)
from sam_terminal.quality import QualityDecision
from sam_terminal.repository import Page, Session, SubmissionResult
from sam_terminal.service import TerminalService
from sam_terminal.sessions import session_cookie, token_hash
from sam_terminal import handler as handler_module
from sam_terminal.handler import handler, route
from sam_terminal.ydb_repository import YdbRepository


NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def make_session(status="active", pages_submitted=0):
    return Session(
        Campaign.PILOT,
        "stored-token-hash",
        NOW,
        NOW,
        pages_submitted,
        status,
        (2, 1),
    )


def make_page():
    return Page(
        "page-1",
        Campaign.PILOT,
        (
            PageItem("story-1", "real", None, text="A story"),
            PageItem(
                "golden-1",
                "golden",
                GoldenRule(6, None, None),
                text="A control story",
            ),
        ),
        NOW,
        NOW + timedelta(hours=24),
    )


def make_result(duplicate=False, finished=False):
    return SubmissionResult(
        "page-1",
        duplicate,
        1,
        finished,
        QualityDecision(False, False, False, False, [], ()),
    )


def body(response):
    return json.loads(response["body"])


class ApiTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(os.environ, {"SAM15_CAMPAIGN": "pilot"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.service = Mock()
        self.service.health.return_value = {"status": "ok"}
        self.service.create_session.return_value = ("secret", make_session())
        self.service.session_state.side_effect = NotFoundError("missing session")
        self.service.next_page.return_value = make_page()
        self.service.submit.return_value = make_result()

    def assert_json_response(self, response, status):
        self.assertEqual(response["statusCode"], status)
        self.assertEqual(
            response["headers"]["Content-Type"], "application/json; charset=utf-8"
        )

    def test_health_does_not_expose_configuration(self):
        response = route("GET", "/api/health", {}, None, self.service)
        self.assert_json_response(response, 200)
        self.assertEqual(body(response), {"status": "ok"})
        self.assertNotIn("endpoint", response["body"])
        self.service.health.assert_called_once_with()

    def test_health_failure_is_503_without_backend_details(self):
        self.service.health.side_effect = RuntimeError(
            "grpcs://private-endpoint?database=private-database"
        )
        with self.assertLogs("sam_terminal.handler", level="ERROR") as captured:
            response = route("GET", "/api/health", {}, None, self.service)
        self.assert_json_response(response, 503)
        self.assertEqual(body(response), {"error": "Health check failed"})
        self.assertNotIn("private-endpoint", "\n".join(captured.output))
        self.assertNotIn("private-endpoint", response["body"])
        self.assertNotIn("private-database", response["body"])

    def test_session_creation_sets_campaign_cookie_exactly(self):
        response = route(
            "POST", "/api/session", {"campaign": "pilot", "consent": True}, None, self.service
        )
        self.assert_json_response(response, 201)
        self.assertEqual(
            response["headers"]["Set-Cookie"], session_cookie(Campaign.PILOT, "secret")
        )
        self.assertEqual(
            body(response),
            {"campaign": "pilot", "pages_submitted": 0, "status": "active"},
        )
        self.assertNotIn("secret", response["body"])
        self.assertNotIn("stored-token-hash", response["body"])
        self.service.create_session.assert_called_once_with(Campaign.PILOT, True)

    def test_post_session_without_campaign_defaults_to_active(self):
        response = route("POST", "/api/session", {"consent": True}, None, self.service)
        self.assert_json_response(response, 201)
        self.assertEqual(
            response["headers"]["Set-Cookie"], session_cookie(Campaign.PILOT, "secret")
        )
        self.assertEqual(body(response)["campaign"], "pilot")
        self.service.create_session.assert_called_once_with(Campaign.PILOT, True)

    def test_post_session_confirms_existing_cookie_without_creating_session(self):
        self.service.session_state.side_effect = None
        self.service.session_state.return_value = make_session(pages_submitted=2)
        cookie = f"sam15_pilot=existing-secret; sam15_main=other-secret"
        response = route(
            "POST", "/api/session", {"campaign": "pilot", "consent": True}, cookie, self.service
        )
        self.assert_json_response(response, 200)
        self.assertEqual(body(response)["pages_submitted"], 2)
        self.assertEqual(
            response["headers"]["Set-Cookie"],
            session_cookie(Campaign.PILOT, "existing-secret"),
        )
        self.assertNotIn("existing-secret", response["body"])
        self.service.create_session.assert_not_called()
        self.service.session_state.assert_called_once_with(Campaign.PILOT, "existing-secret")

    def test_post_session_replaces_stale_cookie_after_consent(self):
        response = route(
            "POST",
            "/api/session",
            {"campaign": "pilot", "consent": True},
            "sam15_pilot=stale-secret",
            self.service,
        )
        self.assert_json_response(response, 201)
        self.assertIn("sam15_pilot=secret;", response["headers"]["Set-Cookie"])
        self.service.create_session.assert_called_once_with(Campaign.PILOT, True)

    def test_consent_is_required(self):
        for consent in (False, None, 1, "true"):
            with self.subTest(consent=consent):
                response = route(
                    "POST",
                    "/api/session",
                    {"campaign": "pilot", "consent": consent},
                    None,
                    self.service,
                )
                self.assert_json_response(response, 400)
        self.service.create_session.assert_not_called()

    def test_only_active_campaign_is_accepted(self):
        response = route(
            "POST", "/api/session", {"campaign": "main", "consent": True}, None, self.service
        )
        self.assert_json_response(response, 400)
        self.assertEqual(body(response), {"error": "Campaign is not active"})
        self.service.create_session.assert_not_called()

    def test_missing_or_invalid_active_campaign_fails_closed(self):
        for configured in (None, "unknown"):
            with self.subTest(configured=configured), patch.dict(os.environ):
                os.environ.pop("SAM15_CAMPAIGN", None)
                if configured is not None:
                    os.environ["SAM15_CAMPAIGN"] = configured
                response = route(
                    "POST",
                    "/api/session",
                    {"campaign": "pilot", "consent": True},
                    None,
                    self.service,
                )
                self.assert_json_response(response, 500)
                self.assertEqual(body(response), {"error": "Internal server error"})
                self.assertNotIn("unknown", response["body"])
        self.service.create_session.assert_not_called()

    def test_invalid_campaign_is_a_json_client_error(self):
        response = route(
            "POST", "/api/session", {"campaign": "unknown", "consent": True}, None, self.service
        )
        self.assert_json_response(response, 400)
        self.service.create_session.assert_not_called()

    def test_get_session_returns_existing_state_without_creation(self):
        self.service.session_state.side_effect = None
        self.service.session_state.return_value = make_session()
        response = route(
            "GET",
            "/api/session",
            {"campaign": "pilot"},
            "sam15_pilot=existing-secret",
            self.service,
        )
        self.assert_json_response(response, 200)
        self.assertEqual(body(response)["campaign"], "pilot")
        self.assertNotIn("Set-Cookie", response["headers"])
        self.service.create_session.assert_not_called()

    def test_missing_session_is_404_not_silent_creation(self):
        response = route("GET", "/api/session", {"campaign": "pilot"}, None, self.service)
        self.assert_json_response(response, 404)
        self.service.create_session.assert_not_called()

    def test_next_page_contains_story_text_but_not_session_or_golden_secrets(self):
        response = route(
            "POST",
            "/api/pages",
            {},
            "sam15_pilot=participant-secret",
            self.service,
        )
        self.assert_json_response(response, 200)
        result = body(response)
        self.assertEqual(result["page_id"], "page-1")
        self.assertEqual(result["items"][0], {"text_id": "story-1", "text": "A story"})
        self.assertNotIn("golden_rule", response["body"])
        self.assertNotIn("participant-secret", response["body"])
        self.assertNotIn("stored-token-hash", response["body"])
        self.service.next_page.assert_called_once_with(Campaign.PILOT, "participant-secret")

    def test_finished_session_and_exhausted_texts_return_finished_state(self):
        self.service.next_page.return_value = None
        response = route(
            "POST", "/api/pages", {}, "sam15_pilot=participant-secret", self.service
        )
        self.assert_json_response(response, 200)
        self.assertEqual(body(response), {"finished": True})

    def test_finished_session_state_remains_available(self):
        self.service.session_state.side_effect = None
        self.service.session_state.return_value = make_session("finished", 8)
        response = route(
            "GET",
            "/api/session",
            {},
            "sam15_pilot=participant-secret",
            self.service,
        )
        self.assert_json_response(response, 200)
        self.assertEqual(body(response)["status"], "finished")
        self.assertEqual(body(response)["pages_submitted"], 8)

    def test_wrong_page_owner_is_403(self):
        self.service.submit.side_effect = PageOwnershipError("page belongs to participant-secret")
        response = route(
            "POST",
            "/api/pages/page-1/submit",
            {"ratings": []},
            "sam15_pilot=participant-secret",
            self.service,
        )
        self.assert_json_response(response, 403)
        self.assertEqual(body(response), {"error": "Page belongs to another session"})
        self.assertNotIn("participant-secret", response["body"])

    def test_submit_uses_gateway_path_params_for_templated_path(self):
        response = route(
            "POST",
            "/api/pages/{page_id}/submit",
            {"ratings": []},
            "sam15_pilot=participant-secret",
            self.service,
            {"page_id": "page-1"},
        )
        self.assert_json_response(response, 200)
        self.assertEqual(self.service.submit.call_args[0][2], "page-1")

    def test_all_fifteen_rating_values_are_validated(self):
        repository = Mock()
        service = TerminalService(repository, lambda: NOW)
        ratings = [
            {"text_id": f"story-{index}", "p": 5, "a": 5, "d": 5}
            for index in range(5)
        ]
        for axis in ("p", "a", "d"):
            for invalid in (0, 10, 5.0, True, "5", None):
                with self.subTest(axis=axis, invalid=invalid):
                    candidate = [rating.copy() for rating in ratings]
                    candidate[2][axis] = invalid
                    response = route(
                        "POST",
                        "/api/pages/page-1/submit",
                        {"ratings": candidate},
                        "sam15_pilot=participant-secret",
                        service,
                    )
                    self.assert_json_response(response, 400)
                    self.assertEqual(
                        body(response), {"error": "P, A and D must be integers from 1 to 9"}
                    )
                    self.assertNotIn("Traceback", response["body"])
        repository.submit_page.assert_not_called()

    def test_expired_page_is_410(self):
        self.service.submit.side_effect = PageExpiredError("page reservation has expired")
        response = route(
            "POST",
            "/api/pages/page-1/submit",
            {"ratings": []},
            "sam15_pilot=participant-secret",
            self.service,
        )
        self.assert_json_response(response, 410)
        self.assertEqual(body(response), {"error": "Page reservation has expired"})

    def test_expired_status_from_storage_is_also_410(self):
        self.service.submit.side_effect = PageExpiredError("page is expired")
        response = route(
            "POST",
            "/api/pages/page-1/submit",
            {"ratings": []},
            "sam15_pilot=participant-secret",
            self.service,
        )
        self.assert_json_response(response, 410)

    def test_duplicate_submission_is_a_successful_idempotent_response(self):
        self.service.submit.return_value = make_result(duplicate=True, finished=True)
        response = route(
            "POST",
            "/api/pages/page-1/submit",
            {"ratings": []},
            "sam15_pilot=participant-secret",
            self.service,
        )
        self.assert_json_response(response, 200)
        self.assertEqual(
            set(body(response)), {"page_id", "duplicate", "pages_submitted", "finished"}
        )
        self.assertTrue(body(response)["duplicate"])
        self.assertTrue(body(response)["finished"])
        self.assertEqual(body(response)["pages_submitted"], 1)
        self.assertNotIn("quality", response["body"])
        self.assertNotIn("recent_misses", response["body"])

    def test_changed_duplicate_submission_is_409(self):
        self.service.submit.side_effect = DuplicateSubmissionError(
            "duplicate submission has different content"
        )
        response = route(
            "POST",
            "/api/pages/page-1/submit",
            {"ratings": []},
            "sam15_pilot=participant-secret",
            self.service,
        )
        self.assert_json_response(response, 409)
        self.assertEqual(body(response), {"error": "Duplicate submission has different content"})

    def test_unavailable_page_is_409(self):
        self.service.submit.side_effect = PageUnavailableError("page is unavailable")
        response = route(
            "POST",
            "/api/pages/page-1/submit",
            {"ratings": []},
            "sam15_pilot=participant-secret",
            self.service,
        )
        self.assert_json_response(response, 409)
        self.assertEqual(body(response), {"error": "Page is not available"})

    def test_missing_page_is_404(self):
        self.service.submit.side_effect = NotFoundError("missing page")
        response = route(
            "POST",
            "/api/pages/page-1/submit",
            {"ratings": []},
            "sam15_pilot=participant-secret",
            self.service,
        )
        self.assert_json_response(response, 404)

    def test_unexpected_builtin_errors_are_sanitized_500(self):
        errors = (
            ValueError("ambiguous token hash across campaigns"),
            KeyError("participant-secret"),
            TimeoutError("participant-secret"),
        )
        for error in errors:
            with self.subTest(error=type(error).__name__):
                self.service.submit.side_effect = error
                with self.assertLogs("sam_terminal.handler", level="ERROR") as captured:
                    response = route(
                        "POST",
                        "/api/pages/page-1/submit",
                        {"ratings": []},
                        "sam15_pilot=participant-secret",
                        self.service,
                    )
                self.assert_json_response(response, 500)
                self.assertEqual(body(response), {"error": "Internal server error"})
                self.assertNotIn("ambiguous", response["body"])
                self.assertNotIn("participant-secret", response["body"])
                self.assertNotIn("participant-secret", "\n".join(captured.output))

    def test_unexpected_errors_are_sanitized_in_body_and_logs(self):
        self.service.submit.side_effect = RuntimeError(
            "failed for participant-secret at grpcs://private-endpoint"
        )
        with self.assertLogs("sam_terminal.handler", level="ERROR") as captured:
            response = route(
                "POST",
                "/api/pages/page-1/submit",
                {"ratings": []},
                "sam15_pilot=participant-secret",
                self.service,
            )
        self.assert_json_response(response, 500)
        self.assertEqual(body(response), {"error": "Internal server error"})
        self.assertNotIn("Traceback", response["body"])
        self.assertNotIn("participant-secret", response["body"])
        self.assertNotIn("participant-secret", "\n".join(captured.output))
        self.assertNotIn("private-endpoint", "\n".join(captured.output))

    def test_unknown_route_is_a_json_404(self):
        response = route("GET", "/api/unknown", {}, None, self.service)
        self.assert_json_response(response, 404)
        self.assertEqual(body(response), {"error": "Not found"})


class HandlerTests(unittest.TestCase):
    def setUp(self):
        patcher = patch.dict(os.environ, {"SAM15_CAMPAIGN": "pilot"})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.service = Mock()
        self.service.health.return_value = {"status": "ok"}
        self.service.create_session.return_value = ("secret", make_session())
        self.old_service = handler_module._service
        handler_module._service = self.service
        self.addCleanup(self._restore_service)

    def _restore_service(self):
        handler_module._service = self.old_service

    def test_malformed_json_is_400_without_stack_trace(self):
        response = handler(
            {"httpMethod": "POST", "path": "/api/session", "headers": {}, "body": "{"},
            None,
        )
        self.assertEqual(response["statusCode"], 400)
        self.assertEqual(body(response), {"error": "Malformed JSON body"})
        self.assertNotIn("Traceback", response["body"])

    def test_gateway_template_path_submit_uses_path_params(self):
        self.service.submit.return_value = make_result()
        response = handler(
            {
                "httpMethod": "POST",
                "path": "/api/pages/{page_id}/submit",
                "pathParams": {"page_id": "page-1"},
                "headers": {"cookie": "sam15_pilot=participant-secret"},
                "body": json.dumps({"ratings": []}),
                "isBase64Encoded": False,
            },
            None,
        )
        self.assertEqual(response["statusCode"], 200)
        self.assertEqual(self.service.submit.call_args[0][2], "page-1")

    def test_base64_json_body_and_cookie_header_are_decoded(self):
        payload = base64.b64encode(
            json.dumps({"campaign": "pilot", "consent": True}).encode()
        ).decode()
        response = handler(
            {
                "httpMethod": "POST",
                "url": "https://example.invalid/api/session",
                "headers": {"cookie": "sam15_main=unrelated"},
                "body": payload,
                "isBase64Encoded": True,
            },
            None,
        )
        self.assertEqual(response["statusCode"], 201)
        self.assertEqual(
            response["headers"]["Set-Cookie"], session_cookie(Campaign.PILOT, "secret")
        )

    def test_query_parameters_reach_get_session(self):
        self.service.session_state.return_value = make_session()
        response = handler(
            {
                "httpMethod": "GET",
                "path": "/api/session",
                "queryStringParameters": {"campaign": "pilot"},
                "headers": {"Cookie": "sam15_pilot=participant-secret"},
            },
            None,
        )
        self.assertEqual(response["statusCode"], 200)
        self.service.session_state.assert_called_once_with(Campaign.PILOT, "participant-secret")

    def test_repository_is_constructed_lazily_and_reused(self):
        handler_module._service = None
        repository = Mock()
        constructed = Mock()
        constructed.health.return_value = {"status": "ok"}
        metadata = Mock()
        with (
            patch.object(
                handler_module.ydb.iam, "MetadataUrlCredentials", return_value=metadata
            ) as credentials_type,
            patch.object(handler_module.YdbRepository, "from_env", return_value=repository) as from_env,
            patch.object(handler_module, "TerminalService", return_value=constructed) as service_type,
        ):
            first = handler({"httpMethod": "GET", "path": "/api/health"}, None)
            second = handler({"httpMethod": "GET", "path": "/api/health"}, None)
        self.assertEqual(first["statusCode"], 200)
        self.assertEqual(second["statusCode"], 200)
        credentials_type.assert_called_once_with()
        from_env.assert_called_once_with(credentials=metadata)
        service_type.assert_called_once_with(repository)
        self.assertNotIn("SAM15_YDB", first["body"])

    def test_malformed_json_does_not_construct_repository(self):
        handler_module._service = None
        with patch.object(handler_module.YdbRepository, "from_env") as from_env:
            response = handler(
                {"httpMethod": "POST", "path": "/api/session", "body": "not-json"}, None
            )
        self.assertEqual(response["statusCode"], 400)
        from_env.assert_not_called()


class YdbRepositoryFromEnvTests(unittest.TestCase):
    def test_explicit_metadata_credentials_reach_driver(self):
        metadata = Mock()
        environment = {
            "SAM15_YDB_ENDPOINT": "grpcs://test-endpoint",
            "SAM15_YDB_DATABASE": "/test-database",
        }
        with (
            patch.dict(os.environ, environment),
            patch("sam_terminal.ydb_repository.ydb.Driver") as driver_type,
            patch("sam_terminal.ydb_repository.ydb.SessionPool") as pool_type,
        ):
            driver = driver_type.return_value
            repository = YdbRepository.from_env(credentials=metadata)
        driver_type.assert_called_once_with(
            endpoint="grpcs://test-endpoint",
            database="/test-database",
            credentials=metadata,
        )
        driver.wait.assert_called_once_with(fail_fast=True)
        pool_type.assert_called_once_with(driver)
        self.assertIs(repository.driver, driver)

    def test_omitted_credentials_preserve_local_credential_chain(self):
        environment = {
            "SAM15_YDB_ENDPOINT": "grpcs://test-endpoint",
            "SAM15_YDB_DATABASE": "/test-database",
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch("sam_terminal.ydb_repository.ydb.Driver") as driver_type,
            patch("sam_terminal.ydb_repository.ydb.SessionPool"),
        ):
            YdbRepository.from_env()
        driver_type.assert_called_once_with(
            endpoint="grpcs://test-endpoint", database="/test-database"
        )

    def test_iam_token_env_var_builds_access_token_credentials(self):
        environment = {
            "SAM15_YDB_ENDPOINT": "grpcs://test-endpoint",
            "SAM15_YDB_DATABASE": "/test-database",
            "SAM15_YDB_IAM_TOKEN": "t1.test-token",
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch("sam_terminal.ydb_repository.ydb.Driver") as driver_type,
            patch("sam_terminal.ydb_repository.ydb.SessionPool"),
            patch(
                "sam_terminal.ydb_repository.ydb.credentials.AccessTokenCredentials"
            ) as credentials_type,
        ):
            YdbRepository.from_env()
        credentials_type.assert_called_once_with("t1.test-token")
        driver_type.assert_called_once_with(
            endpoint="grpcs://test-endpoint",
            database="/test-database",
            credentials=credentials_type.return_value,
        )

    def test_explicit_credentials_win_over_iam_token_env_var(self):
        metadata = Mock()
        environment = {
            "SAM15_YDB_ENDPOINT": "grpcs://test-endpoint",
            "SAM15_YDB_DATABASE": "/test-database",
            "SAM15_YDB_IAM_TOKEN": "t1.test-token",
        }
        with (
            patch.dict(os.environ, environment, clear=True),
            patch("sam_terminal.ydb_repository.ydb.Driver") as driver_type,
            patch("sam_terminal.ydb_repository.ydb.SessionPool"),
            patch(
                "sam_terminal.ydb_repository.ydb.credentials.AccessTokenCredentials"
            ) as credentials_type,
        ):
            YdbRepository.from_env(credentials=metadata)
        credentials_type.assert_not_called()
        driver_type.assert_called_once_with(
            endpoint="grpcs://test-endpoint",
            database="/test-database",
            credentials=metadata,
        )


class TimestampConversionTests(unittest.TestCase):
    def test_int_microseconds_become_utc_datetime(self):
        from sam_terminal.ydb_repository import _utc

        value = _utc(1795677695805107)
        self.assertEqual(value, datetime(2026, 11, 26, 7, 21, 35, 805107, tzinfo=timezone.utc))

    def test_naive_datetime_is_treated_as_utc(self):
        from sam_terminal.ydb_repository import _utc

        self.assertEqual(
            _utc(datetime(2026, 11, 26, 13, 21, 35)),
            datetime(2026, 11, 26, 13, 21, 35, tzinfo=timezone.utc),
        )

    def test_none_and_aware_datetime_pass_through(self):
        from sam_terminal.ydb_repository import _utc

        self.assertIsNone(_utc(None))
        aware = datetime(2026, 11, 26, 13, 21, 35, tzinfo=timezone.utc)
        self.assertEqual(_utc(aware), aware)


class TerminalServiceTests(unittest.TestCase):
    def setUp(self):
        self.repository = Mock()
        self.clock = Mock(return_value=NOW)
        self.service = TerminalService(self.repository, self.clock)

    def test_create_session_requires_consent(self):
        with self.assertRaisesRegex(ValueError, "consent is required"):
            self.service.create_session(Campaign.PILOT, False)
        self.repository.create_session.assert_not_called()

    def test_create_session_persists_only_token_hash(self):
        session = make_session()
        self.repository.get_session.return_value = session
        with patch("sam_terminal.service.new_token", return_value="raw-secret"):
            token, result = self.service.create_session(Campaign.PILOT, True)
        self.assertEqual(token, "raw-secret")
        self.assertIs(result, session)
        expected_hash = token_hash("raw-secret")
        self.repository.create_session.assert_called_once_with(Campaign.PILOT, expected_hash, NOW)
        self.repository.get_session.assert_called_once_with(Campaign.PILOT, expected_hash)
        self.assertNotEqual(expected_hash, "raw-secret")

    def test_session_state_is_campaign_scoped(self):
        self.service.session_state(Campaign.PILOT, "raw-secret")
        self.repository.get_session.assert_called_once_with(Campaign.PILOT, token_hash("raw-secret"))

    def test_next_page_checks_campaign_and_sets_24_hour_expiry(self):
        page = make_page()
        self.repository.issue_page.return_value = page
        result = self.service.next_page(Campaign.PILOT, "raw-secret")
        self.assertIs(result, page)
        expected_hash = token_hash("raw-secret")
        self.repository.get_session.assert_called_once_with(Campaign.PILOT, expected_hash)
        self.repository.issue_page.assert_called_once_with(
            expected_hash, NOW, NOW + timedelta(hours=24)
        )

    def test_submit_maps_json_ratings_and_checks_campaign(self):
        result = make_result()
        self.repository.submit_page.return_value = result
        ratings = [
            {"text_id": f"story-{index}", "p": 1, "a": 5, "d": 9} for index in range(5)
        ]
        actual = self.service.submit(Campaign.PILOT, "raw-secret", "page-1", ratings)
        self.assertIs(actual, result)
        expected_hash = token_hash("raw-secret")
        self.repository.get_session.assert_called_once_with(Campaign.PILOT, expected_hash)
        self.repository.submit_page.assert_called_once_with(
            expected_hash,
            "page-1",
            [RatingInput(f"story-{index}", 1, 5, 9) for index in range(5)],
            NOW,
        )

    def test_invalid_rating_structure_is_rejected_before_storage(self):
        invalid = (
            None,
            {},
            [{"text_id": "story-1", "p": 1, "a": 5}],
            [{"text_id": "story-1", "p": "1", "a": 5, "d": 9}],
        )
        for ratings in invalid:
            with self.subTest(ratings=ratings):
                with self.assertRaises(ValidationError):
                    self.service.submit(Campaign.PILOT, "raw-secret", "page-1", ratings)
        self.repository.submit_page.assert_not_called()

    def test_health_executes_select_one(self):
        session = MagicMock()
        transaction = session.transaction.return_value.__enter__.return_value

        def run(callback):
            return callback(session)

        self.repository.pool.retry_operation_sync.side_effect = run
        self.assertEqual(self.service.health(), {"status": "ok"})
        transaction.execute.assert_called_once_with("SELECT 1", commit_tx=True)


if __name__ == "__main__":
    unittest.main()
