from django.test import RequestFactory, SimpleTestCase, override_settings

from api.throttling import AnonRateThrottle
from rbx.utils import get_client_ip_address


class ClientAddressTests(SimpleTestCase):
    def request(self, forwarded=None):
        headers = {"HTTP_X_FORWARDED_FOR": forwarded} if forwarded else {}
        return RequestFactory().get("/", REMOTE_ADDR="10.0.0.1", **headers)

    def assert_address(self, forwarded, expected):
        request = self.request(forwarded)
        self.assertEqual(get_client_ip_address(request), expected)
        self.assertEqual(AnonRateThrottle().get_ident(request), expected)

    def test_the_ingress_names_the_client(self):
        self.assert_address("203.0.113.7", "203.0.113.7")
        for sent in ("1.1.1.1", "2.2.2.2, 3.3.3.3"):
            self.assert_address(f"{sent}, 203.0.113.7", "203.0.113.7")

    def test_without_the_header_the_peer_is_the_client(self):
        self.assert_address(None, "10.0.0.1")
