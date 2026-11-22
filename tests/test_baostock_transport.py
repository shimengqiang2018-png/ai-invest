import unittest
from unittest.mock import Mock, patch

from tools.baostock_transport import BoundedSocket


class BoundedSocketTests(unittest.TestCase):
    def test_eof_raises_instead_of_busy_looping(self):
        sock = Mock()
        sock.recv.return_value = b""
        bounded = BoundedSocket(sock, clock=lambda: 0)
        with self.assertRaises(ConnectionError):
            bounded.recv(8192)
        sock.recv.assert_called_once()

    def test_total_deadline_does_not_reset_when_partial_data_arrives(self):
        sock = Mock()
        sock.recv.return_value = b"partial"
        clock = Mock(side_effect=[0, 2, 46])
        bounded = BoundedSocket(sock, seconds=45, clock=clock)
        self.assertEqual(bounded.recv(8192), b"partial")
        with self.assertRaises(TimeoutError):
            bounded.recv(8192)
        sock.recv.assert_called_once()

    def test_send_uses_sendall_and_starts_new_deadline(self):
        sock = Mock()
        clock = Mock(side_effect=[0, 10])
        bounded = BoundedSocket(sock, seconds=45, clock=clock)
        self.assertEqual(bounded.send(b"query"), 5)
        self.assertEqual(bounded.deadline, 55)
        sock.sendall.assert_called_once_with(b"query")

    def test_resource_guard_stops_request_before_network_write(self):
        sock = Mock()
        guard = Mock(side_effect=SystemExit("disk reserve"))
        bounded = BoundedSocket(sock, before_send=guard)
        with self.assertRaises(SystemExit):
            bounded.send(b"query")
        sock.sendall.assert_not_called()


class EntrypointTests(unittest.TestCase):
    def test_transport_invokes_package_main_without_a_duplicate_main_module(self):
        from tools import baostock_transport as transport
        with patch.object(transport, 'install'), patch('tools.ashare_history.main', return_value=4) as run, \
                patch('sys.argv', ['transport', '--root', '/tmp', 'status']):
            with self.assertRaises(SystemExit) as result:
                transport.main()
            self.assertEqual(result.exception.code, 4)
            run.assert_called_once_with()
