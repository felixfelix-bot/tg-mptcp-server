#!/usr/bin/env python3
"""tollgate_provider — advisory provider agent for the MPTCP bonding server.

The bonding data plane is `ss-server --mptcp` plus the `tgmeter` table. This
agent is the *provider/control-plane* role, deliberately separate from the
static server:

  * registers a `bonding` service and its direct endpoint with the TollGate
    ingress control plane;
  * heartbeats that endpoint;
  * reads the local per-client meter counters and reports usage against a
    configured lease map;
  * advertises Cashu as a payment method (settlement stays in the control
    plane; this host holds no wallet);
  * runs in **advisory** mode by default. Advisory mode registers, heartbeats
    and journals the usage it *would* report, but posts no meters and bills
    nothing. Billing is gated on the E2-R two-uplink bench being green.

The agent is fail-open on control-plane errors: a provider must keep carrying
traffic while the control plane is down. It logs and retries.

Usage:
    tollgate_provider.py --register
    tollgate_provider.py --once
    tollgate_provider.py --daemon --interval 30
    tollgate_provider.py --status
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

LOG = logging.getLogger("tollgate-provider")

DEFAULT_STATE_DIR = Path("/var/lib/tg-meter")
ADVISORY_LOG = "provider-advisory.jsonl"
POSTED_STATE = "provider-posted.json"
PROVIDER_SERVICE_TYPE = "bonding"


class ProviderError(RuntimeError):
    pass


@dataclass
class ProviderConfig:
    url: str
    provider_id: str
    provider_name: str
    service_id: str
    public_ip: str
    port: int
    endpoint_id: str
    endpoint_path: str = "direct"
    interval: int = 30
    advisory: bool = True
    state_dir: Path = DEFAULT_STATE_DIR
    clients: list[str] = field(default_factory=list)
    lease_map: dict[str, str] = field(default_factory=dict)
    aggregate_direction: str = "egress"
    api_token: str = ""
    jurisdiction: str = ""
    cashu_mint: str = ""
    timeout: float = 10.0

    @classmethod
    def from_env(cls) -> "ProviderConfig":
        def env(name: str, default: str = "") -> str:
            return os.environ.get(name, default)

        provider_id = env("TG_PROVIDER_ID") or socket.gethostname()
        service_id = env("TG_SERVICE_ID") or f"bonding-{provider_id}"
        clients = [c.strip() for c in env("TG_PROVIDER_CLIENTS").split(",") if c.strip()]
        lease_map_path = env("TG_LEASE_MAP")
        lease_map: dict[str, str] = {}
        if lease_map_path:
            data = json.loads(Path(lease_map_path).read_text())
            if not isinstance(data, dict):
                raise ProviderError("TG_LEASE_MAP must be a JSON object mapping client -> lease_id")
            lease_map = {str(k): str(v) for k, v in data.items()}
            for client in lease_map:
                if client not in clients:
                    clients.append(client)
        single_lease = env("TG_LEASE_ID")
        if single_lease:
            if not clients:
                raise ProviderError("TG_LEASE_ID needs TG_PROVIDER_CLIENTS (client addresses)")
            lease_map = {client: single_lease for client in clients}

        advisory = env("TG_ADVISORY", "true").lower() not in ("0", "false", "no")
        return cls(
            url=env("TG_PROVIDER_URL").rstrip("/"),
            provider_id=provider_id,
            provider_name=env("TG_PROVIDER_NAME", "MPTCP bonding server"),
            service_id=service_id,
            public_ip=env("TG_SERVICE_PUBLIC_IP"),
            port=int(env("TG_SERVICE_PORT", "65101")),
            endpoint_id=env("TG_ENDPOINT_ID", f"{service_id}-direct"),
            endpoint_path=env("TG_ENDPOINT_PATH", "direct"),
            interval=int(env("TG_PROVIDER_INTERVAL", "30")),
            advisory=advisory,
            state_dir=Path(env("TG_METER_STATE_DIR", str(DEFAULT_STATE_DIR))),
            clients=clients,
            lease_map=lease_map,
            aggregate_direction=env("TG_AGGREGATE_DIRECTION", "egress"),
            api_token=env("TG_PROVIDER_API_TOKEN"),
            jurisdiction=env("TG_PROVIDER_JURISDICTION"),
            cashu_mint=env("TG_CASHU_MINT"),
            timeout=float(env("TG_PROVIDER_TIMEOUT", "10")),
        )

    def validate(self, *, network: bool = True) -> None:
        if network and not self.url:
            raise ProviderError("TG_PROVIDER_URL is required")
        if network and not self.url.startswith(("http://", "https://")):
            raise ProviderError(f"TG_PROVIDER_URL must be http(s): {self.url!r}")
        if not self.provider_id:
            raise ProviderError("TG_PROVIDER_ID must not be empty")
        if not self.service_id:
            raise ProviderError("TG_SERVICE_ID must not be empty")
        if not self.public_ip:
            raise ProviderError("TG_SERVICE_PUBLIC_IP is required")
        if not 1 <= self.port <= 65535:
            raise ProviderError(f"TG_SERVICE_PORT out of range: {self.port}")
        if self.interval < 5:
            raise ProviderError(f"TG_PROVIDER_INTERVAL below the 5s floor: {self.interval}")
        if self.aggregate_direction not in ("ingress", "egress"):
            raise ProviderError("TG_AGGREGATE_DIRECTION must be ingress or egress")
        for client, lease_id in self.lease_map.items():
            if not client or not lease_id:
                raise ProviderError("lease map entries must be non-empty")


class HttpTransport:
    """Minimal JSON transport; no third-party dependency."""

    def __init__(self, config: ProviderConfig) -> None:
        self.config = config

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
        data = None
        headers = {"Accept": "application/json"}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        if self.config.api_token:
            headers["Authorization"] = f"Bearer {self.config.api_token}"
        req = urllib.request.Request(
            self.config.url + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=self.config.timeout) as resp:
                raw = resp.read().decode() or "null"
                return resp.status, json.loads(raw)
        except urllib.error.HTTPError as exc:
            raw = exc.read().decode() or "null"
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                payload = {"detail": raw[:500]}
            return exc.code, payload


@dataclass
class Leg:
    client: str
    lease_id: str
    direction: str
    bytes: int
    packets: int = 0


class ProviderAgent:
    def __init__(
        self,
        config: ProviderConfig,
        transport: HttpTransport | None = None,
        meter_module: Any | None = None,
    ) -> None:
        self.config = config
        self.transport = transport or HttpTransport(config)
        self.meter = meter_module
        self._posted = self._load_posted()

    # --- durable delta state ---
    def _posted_path(self) -> Path:
        return self.config.state_dir / POSTED_STATE

    def _load_posted(self) -> dict[str, dict[str, int]]:
        p = self._posted_path()
        if not p.exists():
            return {}
        try:
            data = json.loads(p.read_text())
        except json.JSONDecodeError as exc:
            raise ProviderError(
                f"{p} is corrupt; refusing to reset usage to zero"
            ) from exc
        return {
            str(client): {str(d): int(v) for d, v in dirs.items()}
            for client, dirs in data.items()
        }

    def _save_posted(self) -> None:
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        p = self._posted_path()
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._posted, indent=2, sort_keys=True))
        tmp.replace(p)

    # --- control plane ---
    def _call(self, method: str, path: str, body: dict[str, Any] | None = None) -> Any:
        status, payload = self.transport.request(method, path, body)
        if status in (200, 201):
            return payload
        if status == 409:
            LOG.info("%s %s: already present", method, path)
            return payload
        raise ProviderError(f"{method} {path} -> {status}: {payload}")

    def register(self) -> dict[str, Any]:
        self.config.validate()
        result: dict[str, Any] = {}
        result["provider"] = self._call("POST", "/v1/providers", {
            "id": self.config.provider_id,
            "name": self.config.provider_name,
            "jurisdiction": self.config.jurisdiction,
            "payment_methods": ["cashu"],
            "reputation": 0.0,
        })
        result["service"] = self._call("POST", "/v1/services", {
            "id": self.config.service_id,
            "provider_id": self.config.provider_id,
            "type": PROVIDER_SERVICE_TYPE,
            "protocol": "tcp",
            "public_ip": self.config.public_ip,
            "port_start": self.config.port,
            "port_end": self.config.port,
            "target": "ss-server --mptcp",
            "dns_name": "",
            "tls_mode": "none",
        })
        result["endpoint"] = self._call("POST", "/v1/endpoints", {
            "id": self.config.endpoint_id,
            "service_id": self.config.service_id,
            "public_ip": self.config.public_ip,
            "path": self.config.endpoint_path,
            "health": "up",
            "priority": 100,
        })
        return result

    def heartbeat(self) -> Any:
        return self._call(
            "POST", f"/v1/endpoints/{self.config.endpoint_id}/health", {"health": "up"}
        )

    # --- meter reads ---
    def legs(self) -> list[Leg]:
        if self.meter is None or not self.config.clients:
            return []
        try:
            doc = self.meter.read_table()
        except Exception as exc:  # noqa: BLE001 - a meter read must never kill the agent
            LOG.warning("meter read failed: %s", exc)
            return []
        counters: dict[str, dict[str, int]] = {}
        for entry in doc.get("nftables", []):
            ctr = entry.get("counter")
            if isinstance(ctr, dict) and "name" in ctr:
                counters[str(ctr["name"])] = {
                    "bytes": int(ctr.get("bytes", 0)),
                    "packets": int(ctr.get("packets", 0)),
                }

        out: list[Leg] = []
        for client in self.config.clients:
            lease_id = self.config.lease_map.get(client)
            if not lease_id:
                continue
            safe = client.replace(".", "_").replace(":", "_").replace("/", "_")
            up = counters.get(f"c_u_{safe}")
            down = counters.get(f"c_d_{safe}")
            if up is not None or down is not None:
                if up:
                    out.append(Leg(client, lease_id, "ingress", up["bytes"], up["packets"]))
                if down:
                    out.append(Leg(client, lease_id, "egress", down["bytes"], down["packets"]))
            else:
                agg = counters.get(f"c_{safe}")
                if agg:
                    out.append(Leg(
                        client, lease_id, self.config.aggregate_direction,
                        agg["bytes"], agg["packets"],
                    ))
        return out

    def report(self) -> list[dict[str, Any]]:
        """Post (or journal, in advisory mode) the delta since the last report."""
        results: list[dict[str, Any]] = []
        for leg in self.legs():
            key = f"{leg.client}:{leg.direction}"
            prior = self._posted.get(key, {}).get("bytes")
            if prior is None:
                # First observation establishes the baseline; it does not bill history.
                self._posted[key] = {"bytes": leg.bytes}
                results.append({"leg": key, "delta": 0, "reason": "baseline"})
                continue
            if leg.bytes < prior:
                LOG.warning("counter regression for %s (%s -> %s); re-baselining",
                            key, prior, leg.bytes)
                self._posted[key] = {"bytes": leg.bytes}
                results.append({"leg": key, "delta": 0, "reason": "regression"})
                continue
            delta = leg.bytes - prior
            if delta <= 0:
                continue
            record = {
                "client": leg.client,
                "lease_id": leg.lease_id,
                "direction": leg.direction,
                "bytes": delta,
                "packets": leg.packets,
            }
            if self.config.advisory:
                self._journal_advisory(record)
                results.append({**record, "advisory": True})
            else:
                self._call("POST", "/v1/meters", {
                    "lease_id": leg.lease_id,
                    "direction": leg.direction,
                    "bytes": delta,
                    "connections": 0,
                })
                results.append({**record, "posted": True})
            self._posted[key] = {"bytes": leg.bytes}
        self._save_posted()
        return results

    def _journal_advisory(self, record: dict[str, Any]) -> None:
        self.config.state_dir.mkdir(parents=True, exist_ok=True)
        path = self.config.state_dir / ADVISORY_LOG
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": time.time(), "event": "would_report", **record},
                                sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    # --- loops ---
    def run_once(self) -> dict[str, Any]:
        out: dict[str, Any] = {"advisory": self.config.advisory}
        try:
            out["heartbeat"] = self.heartbeat()
        except Exception as exc:  # noqa: BLE001 - fail open
            out["heartbeat_error"] = str(exc)
            LOG.warning("heartbeat failed: %s", exc)
        try:
            out["usage"] = self.report()
        except Exception as exc:  # noqa: BLE001 - fail open
            out["usage_error"] = str(exc)
            LOG.warning("usage report failed: %s", exc)
        return out


def _load_meter_module() -> Any | None:
    try:
        import tg_meter  # type: ignore

        return tg_meter
    except Exception as exc:  # noqa: BLE001
        LOG.warning("tg_meter unavailable; no usage will be read: %s", exc)
        return None


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ap = argparse.ArgumentParser(description="TollGate bonding provider agent (advisory by default)")
    ap.add_argument("--register", action="store_true", help="register provider/service/endpoint and exit")
    ap.add_argument("--once", action="store_true", help="heartbeat + report once and exit")
    ap.add_argument("--daemon", action="store_true", help="register once, then loop")
    ap.add_argument("--status", action="store_true", help="print config and last posted state")
    ap.add_argument("--interval", type=int, default=None)
    a = ap.parse_args(argv)

    try:
        config = ProviderConfig.from_env()
        if a.interval is not None:
            config.interval = a.interval
        config.validate(network=not a.status)
    except (ProviderError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
        return 2

    if a.status:
        print(json.dumps({
            "ok": True,
            "url": config.url,
            "provider_id": config.provider_id,
            "service_id": config.service_id,
            "endpoint_id": config.endpoint_id,
            "public_ip": config.public_ip,
            "port": config.port,
            "advisory": config.advisory,
            "clients": config.clients,
            "lease_map": config.lease_map,
            "posted": ProviderAgent(config)._load_posted(),
        }, indent=2, sort_keys=True))
        return 0

    agent = ProviderAgent(config, meter_module=_load_meter_module())

    if a.register:
        print(json.dumps(agent.register(), indent=2, sort_keys=True))
        return 0

    if a.once:
        print(json.dumps(agent.run_once(), indent=2, sort_keys=True))
        return 0

    if a.daemon:
        try:
            agent.register()
        except Exception as exc:  # noqa: BLE001
            LOG.warning("registration failed (will keep serving): %s", exc)
        while True:
            print(json.dumps(agent.run_once(), sort_keys=True), flush=True)
            time.sleep(config.interval)

    ap.print_help()
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
