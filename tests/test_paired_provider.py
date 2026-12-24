"""Offline controls. Never inherit a provider credential or default transport."""
import unittest
from unittest.mock import patch

from paired_provider.authorization import candidate
from paired_provider.provider import production, mock_client


class Boundary(unittest.TestCase):
    def test_unsigned(self):
        with patch('socket.socket.connect', side_effect=AssertionError), self.assertRaises(ValueError):
            production(dict(candidate(), authorization=True))

    def test_missing_transport(self):
        with patch('socket.socket.connect', side_effect=AssertionError), self.assertRaises(ValueError):
            with mock_client(None):
                self.fail()

    def test_scope(self):
        p = candidate()
        self.assertFalse(p['authorization'])
        self.assertEqual(len(p['jobs']), 12)
        self.assertEqual(p['budget']['requests'], 60)
        self.assertNotEqual(p['plan_hash'], candidate('formal')['plan_hash'])
