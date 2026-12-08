"""Unit tests for the advisory bonding provider agent.

Run with:  python3 -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "library"))

import tollgate_provider as tp  # noqa: E402


class FakeTransport:
    def __init__(self, status: int = 201) -> None:
        self.status = status
        self.calls: list[tuple[str, str, dict | None]] = []

    def request(self, method, path, body=None):
        self.calls.append((method, path, body))
        return self.status, {"ok": True}


class FakeMeter:
    def __init__(self, counters: dict[str, tuple[int, int]]) -> None:
        self.counters = counters

    def read_table(self):
        return {
            "nftables": [
                {"counter": {"name": name, "bytes": b, "packets": p}}
                for name, (b, p) in self.counters.items()
            ]
        }


def make_config(tmp: str, **overrides) -> tp.ProviderConfig:
    base = dict(
        url="https://ingress.example",
        provider_id="vps-test",
        provider_name="Test bonding",
        service_id="bonding-vps-test",
        public_ip="203.0.113.9",
        port=65101,
        endpoint_id="bonding-vps-test-direct",
        interval=30,
        advisory=True,
        state_dir=Path(tmp),
        clients=["203.0.113.7"],
        lease_map={"203.0.113.7": "lease-abc"},
    )
    base.update(overrides)
    return tp.ProviderConfig(**base)


class TestRegistration(unittest.TestCase):
    def test_registers_provider_service_and_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeTransport()
            agent = tp.ProviderAgent(make_config(tmp), transport=transport)
            agent.register()
            paths = [(m, p) for m, p, _ in transport.calls]
            self.assertEqual(paths, [
                ("POST", "/v1/providers"),
                ("POST", "/v1/services"),
                ("POST", "/v1/endpoints"),
            ])
            provider = transport.calls[0][2]
            self.assertEqual(provider["id"], "vps-test")
            self.assertIn("cashu", provider["payment_methods"])
            service = transport.calls[1][2]
            self.assertEqual(service["type"], "bonding")
            self.assertEqual(service["port_start"], 65101)
            endpoint = transport.calls[2][2]
            self.assertEqual(endpoint["service_id"], "bonding-vps-test")
            self.assertEqual(endpoint["health"], "up")

    def test_registration_tolerates_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            agent = tp.ProviderAgent(make_config(tmp), transport=FakeTransport(status=409))
            agent.register()  # does not raise

    def test_config_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(tp.ProviderError):
                make_config(tmp, url="").validate()
            with self.assertRaises(tp.ProviderError):
                make_config(tmp, port=0).validate()
            with self.assertRaises(tp.ProviderError):
                make_config(tmp, aggregate_direction="sideways").validate()
            with self.assertRaises(tp.ProviderError):
                make_config(tmp, interval=1).validate()


class TestMetering(unittest.TestCase):
    def test_directional_counters_split_legs(self):
        with tempfile.TemporaryDirectory() as tmp:
            meter = FakeMeter({
                "c_u_203_0_113_7": (100, 2),
                "c_d_203_0_113_7": (900, 9),
            })
            agent = tp.ProviderAgent(make_config(tmp), FakeTransport(), meter)
            directions = sorted(leg.direction for leg in agent.legs())
            self.assertEqual(directions, ["egress", "ingress"])

    def test_aggregate_counter_falls_back_to_one_leg(self):
        with tempfile.TemporaryDirectory() as tmp:
            meter = FakeMeter({"c_203_0_113_7": (500, 5)})
            agent = tp.ProviderAgent(
                make_config(tmp, aggregate_direction="egress"), FakeTransport(), meter
            )
            legs = agent.legs()
            self.assertEqual(len(legs), 1)
            self.assertEqual(legs[0].direction, "egress")
            self.assertEqual(legs[0].bytes, 500)

    def test_advisory_journals_instead_of_posting(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeTransport()
            meter = FakeMeter({"c_u_203_0_113_7": (100, 1)})
            agent = tp.ProviderAgent(make_config(tmp), transport, meter)
            baseline = agent.report()
            self.assertEqual(baseline[0]["reason"], "baseline")
            self.assertFalse((Path(tmp) / tp.ADVISORY_LOG).exists())
            meter.counters["c_u_203_0_113_7"] = (400, 4)
            result = agent.report()
            self.assertTrue(result and result[0]["advisory"] is True)
            self.assertFalse(any(p == "/v1/meters" for _, p, _ in transport.calls))
            journal = Path(tmp) / tp.ADVISORY_LOG
            records = [json.loads(line) for line in journal.read_text().splitlines()]
            self.assertEqual(records[-1]["bytes"], 300)
            self.assertEqual(records[-1]["lease_id"], "lease-abc")

    def test_non_advisory_posts_only_the_delta(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeTransport()
            meter = FakeMeter({"c_u_203_0_113_7": (100, 1)})
            agent = tp.ProviderAgent(
                make_config(tmp, advisory=False), transport, meter
            )
            agent.report()  # baseline, no post
            meter.counters["c_u_203_0_113_7"] = (350, 3)
            result = agent.report()
            self.assertEqual(result[0]["posted"], True)
            meter_calls = [c for c in transport.calls if c[1] == "/v1/meters"]
            self.assertEqual(len(meter_calls), 1)
            self.assertEqual(meter_calls[0][2]["bytes"], 250)
            self.assertEqual(meter_calls[0][2]["direction"], "ingress")

            # No new bytes: no second post.
            agent.report()
            self.assertEqual(
                len([c for c in transport.calls if c[1] == "/v1/meters"]), 1
            )

    def test_counter_regression_rebaselines_without_billing(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = FakeTransport()
            meter = FakeMeter({"c_u_203_0_113_7": (900, 9)})
            agent = tp.ProviderAgent(
                make_config(tmp, advisory=False), transport, meter
            )
            agent.report()
            meter.counters["c_u_203_0_113_7"] = (10, 1)
            result = agent.report()
            self.assertEqual(result[0]["reason"], "regression")
            self.assertFalse(any(p == "/v1/meters" for _, p, _ in transport.calls))

    def test_unknown_client_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            meter = FakeMeter({"c_198_51_100_1": (100, 1)})
            agent = tp.ProviderAgent(
                make_config(tmp, clients=["203.0.113.7"]), FakeTransport(), meter
            )
            self.assertEqual(agent.legs(), [])


if __name__ == "__main__":
    unittest.main()
