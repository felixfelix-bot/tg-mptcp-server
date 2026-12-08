# TollGate provider agent (advisory)

`roles/tollgate_provider` adds the **provider/control-plane role** to this
bonding server. It is intentionally separate from the data plane:

- `ss-server --mptcp` and the `tgmeter` table keep carrying traffic if the
  agent is stopped or the control plane is unreachable;
- the agent never rewrites the static server, never flushes nftables, and holds
  no wallet or Cashu token.

Status: **advisory only, disabled by default.** Registration, heartbeat and a
local "would report" journal are enabled; meter POSTs that would bill are gated
on the E2-R two-uplink bench being green.

## What it does

1. Registers the box with the TollGate ingress control plane:
   - `POST /v1/providers` with `payment_methods: ["cashu"]`;
   - `POST /v1/services` with `type: bonding`, the public IP and the
     Shadowsocks port;
   - `POST /v1/endpoints` for the direct path.
2. Heartbeats `POST /v1/endpoints/{endpoint_id}/health` every interval.
3. Reads the local `tgmeter` counters for each configured client and maps the
   client to a lease via `tollgate_provider_lease_map`.
4. Advisory mode (`tollgate_provider_advisory: true`, the default) appends the
   delta it *would* post to
   `/var/lib/tg-meter/provider-advisory.jsonl` and posts nothing.
5. Billing mode (`false`) posts `POST /v1/meters` with the delta only. The first
   observation is a baseline, a counter regression re-baselines without billing,
   and the last posted counter is persisted in `provider-posted.json`.

## Counter shape

The meter role has two shapes:

- **Directional** (`c_u_<client>`, `c_d_<client>`): the agent reports both
  `ingress` and `egress` legs.
- **Aggregate** (`c_<client>`): the agent reports one leg in
  `tollgate_provider_aggregate_direction` (default `egress`), because an
  aggregate counter cannot be split without double counting.

Per-client counters must be provisioned by the meter role (WP4). With the WP1
shape only (`meter_client_objects: []`) there are no counters to read, so the
agent registers and heartbeats but reports nothing.

## Configuration

```yaml
tollgate_provider_enabled: true
tollgate_provider_url: "https://ingress.example"
tollgate_provider_public_ip: "203.0.113.9"
tollgate_provider_advisory: true          # keep true until E2-R is green
tollgate_provider_lease_map:
  "198.51.100.7": "lease-abcd1234"
```

The role renders `/etc/tollgate/provider.env` (mode 0600) and a systemd unit
`tollgate-provider.service`. `--register` is idempotent: a 409 from an existing
provider/service/endpoint is accepted.

## Safety

- Disabled by default (`tollgate_provider_enabled: false`).
- Advisory by default; no billing until explicitly turned off.
- Fail-open: a control-plane or meter error is logged and retried; it never
  stops `ss-server` or changes firewall state.
- No tokens, wallets or credentials are read by this role. `cashu` is advertised
  as a payment method; settlement stays in the control plane.

## Verification

Unit tests (stdlib only):

```sh
python3 -m unittest discover -s tests -v
# 9 tests: registration/409, directional + aggregate legs, advisory journal,
# delta-only billing, regression re-baseline, config validation
```

End-to-end against a real local control-plane API and a fake `nft` counter:

```text
register -> provider/service/endpoint 201
baseline 100 bytes -> 4196 bytes
POST /v1/meters -> ingress 4096
advisory 8196 -> 12292 -> journal 4096, meters unchanged at 4096
provider-integration-ok
```

## E2-R gate

Billing stays off until the two-uplink bench is green. The bench host was
unreachable/asleep during this change, so the gate is still open. When it
passes, set `tollgate_provider_advisory: false` and deploy with a live
`tollgate_provider_url`.
