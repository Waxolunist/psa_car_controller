import unittest

from urllib3 import HTTPResponse

from psa_car_controller.psa.connected_car_api.rest import ApiException, RESTResponse


def response(status=200):
    return HTTPResponse(body=b"{}", headers={"Content-Disposition": "attachment"}, status=status, reason="OK")


class TestRestHeaders(unittest.TestCase):
    def test_rest_response_reads_headers(self):
        resp = RESTResponse(response())
        self.assertEqual(resp.getheader("Content-Disposition"), "attachment")
        self.assertEqual(resp.getheader("Missing", "default"), "default")
        self.assertEqual(resp.getheaders()["Content-Disposition"], "attachment")

    def test_api_exception_takes_headers_of_a_raw_response(self):
        error = ApiException(http_resp=response(status=500))
        self.assertEqual(error.headers["Content-Disposition"], "attachment")

    def test_api_exception_takes_headers_of_a_rest_response(self):
        error = ApiException(http_resp=RESTResponse(response(status=500)))
        self.assertEqual(error.headers["Content-Disposition"], "attachment")
