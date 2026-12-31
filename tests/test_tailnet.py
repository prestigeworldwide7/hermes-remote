import unittest
import lifecycle

class PrivateRoute(unittest.TestCase):
    def test_private_only(self):
        host = 'mac.example.ts.net:8443'
        route = {'TCP': {'8443': {'HTTPS': True}}, 'Web': {host: {'Handlers': {'/': {'Proxy': 'http://127.0.0.1:8799'}}}}}
        config = {'Foreground': {'id': route}}
        self.assertTrue(lifecycle.private_route(config, host, 8799))
        self.assertFalse(lifecycle.private_route(config, host, 9120))
        self.assertFalse(lifecycle.private_route(config, 'other.example.ts.net:8443', 8799))
        self.assertFalse(lifecycle.private_route(route, host, 8799))
        config['AllowFunnel'] = {host: True}
        self.assertFalse(lifecycle.private_route(config, host, 8799))
    def test_tailnet_lockout_ignores_injected_cloudflare_header(self):
        from server import Handler
        h = object.__new__(Handler)
        from types import SimpleNamespace
        h.server = SimpleNamespace(server_port=8799)
        h.client_address = ('127.0.0.1', 1)
        h.headers = {'Host': 'mac.example.ts.net:8443', 'Tailscale-User-Login': 'test',
                     'X-Forwarded-For': '100.64.0.9', 'CF-Connecting-IP': 'fake',
                     'X-Forwarded-Proto': 'https'}
        self.assertEqual(h._lockout_key(), 'ip:100.64.0.9')
        self.assertTrue(h._is_tls())
        h.headers['X-Forwarded-Proto'] = 'http'
        self.assertFalse(h._is_tls())
