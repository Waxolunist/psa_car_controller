"""A refresh token PSA rejects (invalid_grant) needs a new login, not a refresh on every call.

Before, the expired access token stayed set, so every API call went to PSA, got a 401,
tried to refresh, failed again and answered 502 or, once the refresh was rate limited,
500 with a traceback, every two minutes until someone noticed.
"""
import socket
import threading
import time
import unittest
from http import HTTPStatus
from unittest.mock import MagicMock, patch

from oauth2_client.credentials_manager import OAuthError, ServiceInformation
from requests import RequestException

from psa_car_controller.common.utils import AuthenticationRequiredException, RateLimitException, rate_limit
from psa_car_controller.psa.connected_car_api.rest import ApiException
from psa_car_controller.psa.oauth import (OpenIdCredentialManager, Oauth2PSACCApiConfig, OauthAPIClient,
                                          REJECTED_GRANT_RETRY_DELAY)
from psa_car_controller.psacc.application.psa_client import PSAClient


def invalid_grant():
    return OAuthError(HTTPStatus.BAD_REQUEST, "invalid_grant", "grant is invalid")


def get_manager() -> OpenIdCredentialManager:
    manager = OpenIdCredentialManager(ServiceInformation("https://idp.invalid/authorize",
                                                         "https://idp.invalid/token",
                                                         "client-id", "client-secret", ["openid"]))
    manager._access_token = "expired-access-token"
    return manager


def refresh(manager: OpenIdCredentialManager) -> bool:
    # bypass the rate limit: it is shared by every manager of the test run
    return OpenIdCredentialManager.refresh_token_now.__wrapped__(manager)


def reject(manager: OpenIdCredentialManager, seconds_ago: float = 0):
    manager.grant_rejected_at = time.monotonic() - seconds_ago


def get_client(manager: OpenIdCredentialManager) -> PSAClient:
    client = PSAClient.__new__(PSAClient)  # bypass __init__, it does I/O
    client.manager = manager
    client.api_config = Oauth2PSACCApiConfig()
    return client


class TestRejectedGrant(unittest.TestCase):

    def test_a_rejected_refresh_token_needs_a_login(self):
        manager = get_manager()
        with patch.object(manager, "_refresh_token", side_effect=invalid_grant()):
            self.assertFalse(refresh(manager))
        self.assertTrue(manager.needs_login)

    def test_an_unreachable_server_does_not_need_a_login(self):
        manager = get_manager()
        with patch.object(manager, "_refresh_token", side_effect=RequestException("down")), \
                patch("psa_car_controller.psa.oauth.time.sleep"):
            self.assertFalse(refresh(manager))
        self.assertFalse(manager.needs_login)

    def test_new_tokens_clear_it(self):
        manager = get_manager()
        reject(manager)
        manager._process_token_response({"access_token": "new", "refresh_token": "new"}, False)
        self.assertFalse(manager.needs_login)

    def test_retried_only_after_the_delay(self):
        manager = get_manager()
        self.assertFalse(manager.rejected_grant_retry_due())
        reject(manager)
        self.assertFalse(manager.rejected_grant_retry_due())
        reject(manager, REJECTED_GRANT_RETRY_DELAY + 1)
        self.assertTrue(manager.rejected_grant_retry_due())


class TestApiWithRejectedGrant(unittest.TestCase):

    def test_api_is_refused_without_calling_psa(self):
        manager = get_manager()
        reject(manager)
        client = get_client(manager)
        with patch.object(manager, "refresh_token_now") as refresh_token_now:
            with self.assertRaises(AuthenticationRequiredException):
                client.api()
        refresh_token_now.assert_not_called()
        self.assertFalse(client.is_authenticated())

    def test_api_works_again_when_the_retry_succeeds(self):
        manager = get_manager()
        reject(manager, REJECTED_GRANT_RETRY_DELAY + 1)
        client = get_client(manager)

        def accepted():
            manager.grant_rejected_at = None
            return True

        with patch.object(manager, "refresh_token_now", side_effect=accepted) as refresh_token_now:
            client.api()
        refresh_token_now.assert_called_once()
        self.assertTrue(client.is_authenticated())

    def test_api_is_refused_when_the_retry_is_rejected_again(self):
        manager = get_manager()
        reject(manager, REJECTED_GRANT_RETRY_DELAY + 1)
        client = get_client(manager)
        with patch.object(manager, "_refresh_token", side_effect=invalid_grant()), \
                patch.object(manager, "refresh_token_now", side_effect=lambda: refresh(manager)):
            with self.assertRaises(AuthenticationRequiredException):
                client.api()
        self.assertFalse(manager.rejected_grant_retry_due())

    def test_a_rate_limited_retry_is_not_an_error(self):
        manager = get_manager()
        reject(manager, REJECTED_GRANT_RETRY_DELAY + 1)
        client = get_client(manager)
        with patch.object(manager, "refresh_token_now", side_effect=RateLimitException("refresh_token_now")):
            with self.assertRaises(AuthenticationRequiredException):
                client.api()

    def test_vehicle_info_needs_a_login_after_the_refresh_is_rejected(self):
        manager = get_manager()
        client = get_client(manager)
        client.api_config.set_refresh_callback(lambda: refresh(manager))
        client.vehicles_list = MagicMock()
        unauthorized = ApiException(status=401, reason="Unauthorized")
        with patch.object(manager, "_refresh_token", side_effect=invalid_grant()), \
                patch.object(OauthAPIClient, "_ApiClient__call_api", side_effect=unauthorized) as call_api:
            with self.assertRaises(AuthenticationRequiredException):
                client.get_vehicle_info("VIN")
        # one call with the expired token, none after the refresh was rejected
        self.assertEqual(1, call_api.call_count)


class TestRateLimitedRefresh(unittest.TestCase):

    def test_the_caller_gets_the_401(self):
        config = Oauth2PSACCApiConfig()
        config.set_refresh_callback(MagicMock(side_effect=RateLimitException("refresh_token_now")))
        unauthorized = ApiException(status=401, reason="Unauthorized")
        with patch.object(OauthAPIClient, "_ApiClient__call_api", side_effect=unauthorized):
            with self.assertRaises(ApiException):
                OauthAPIClient(config).call_api("/user", "GET")


class TestUnauthorizedApi(unittest.TestCase):

    def call(self, client, **call_api):
        with patch.object(OauthAPIClient, "_ApiClient__call_api", **call_api):
            return OauthAPIClient(client.api_config).call_api("/user", "GET")

    def get_client_without_refresh(self):
        client = get_client(get_manager())
        client.api_config.set_refresh_callback(MagicMock(side_effect=RateLimitException("refresh_token_now")))
        return client

    def test_a_401_without_refresh_makes_the_api_unusable_but_not_refused(self):
        client = self.get_client_without_refresh()
        with self.assertRaises(ApiException):
            self.call(client, side_effect=ApiException(status=401, reason="Unauthorized"))
        self.assertFalse(client.is_api_usable())
        self.assertTrue(client.is_authenticated())

    def test_the_next_answer_makes_it_usable_again(self):
        client = self.get_client_without_refresh()
        client.api_config.unauthorized = True
        self.call(client, return_value="answer")
        self.assertTrue(client.is_api_usable())

    def test_a_server_error_keeps_it_usable(self):
        client = self.get_client_without_refresh()
        with self.assertRaises(ApiException):
            self.call(client, side_effect=ApiException(status=500, reason="Internal Server Error"))
        self.assertTrue(client.is_api_usable())


class TestStalledTokenServer(unittest.TestCase):

    def test_a_refresh_gives_up(self):
        with socket.create_server(("127.0.0.1", 0)) as server:
            manager = get_manager()
            manager.refresh_token = "refresh-token"
            manager.service_information.token_service = f"http://127.0.0.1:{server.getsockname()[1]}/token"
            with patch("psa_car_controller.psa.oauth.TIMEOUT_IN_S", 0.1), \
                    patch("psa_car_controller.psa.oauth.time.sleep"):
                worker = threading.Thread(target=refresh, args=(manager,), daemon=True)
                worker.start()
                worker.join(5)
                self.assertFalse(worker.is_alive())
        self.assertIsInstance(manager.last_refresh_error, RequestException)
        self.assertFalse(manager.needs_login)


class TestRateLimit(unittest.TestCase):

    def test_a_call_that_never_returns_gives_its_slot_back(self):
        blocked = threading.Event()
        self.addCleanup(blocked.set)

        @rate_limit(1, 0.2)
        def call(wait):
            if wait:
                blocked.wait()
            return True

        threading.Thread(target=call, args=(True,), daemon=True).start()
        time.sleep(0.05)
        with self.assertRaises(RateLimitException):
            call(False)
        time.sleep(0.4)
        self.assertTrue(call(False))


if __name__ == '__main__':
    unittest.main()
