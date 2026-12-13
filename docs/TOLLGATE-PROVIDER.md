# TollGate provider agent (billing-ready)

`roles/tollgate_provider` adds the **provider/control-plane role** to this
bonding server. It is intentionally separate from the data plane:

- `ss-server --mptcp` and the `tgmeter` table keep carrying traffic if the
  agent is stopped or the control plane is unreachable;
- the agent never rewrites the static server, never flushes nftables, and holds
  no wallet or Cashu token.

Status: **billing-ready default, disabled by default.** The E2-R
two-independent-uplink bench passed on 2026-12-13, so `tollgate_provider_advisory`
is now `false` by default. The role is still inert until
`tollgate_provider_enabled: true` and a live `tollgate_provider_url`. Set
`tollgate_provider_advisory: true` for a journal-only dry run.

## What it does

1. Registers the box with the TollGate ingress control plane:
   - `POST /v1/providers` with `payment_methods: ["cashu"]`;
   - `POST /v1/services` with `type: bonding`, the public IP and the
     Shadowsocks port;
   - `POST /v1/endpoints` for the direct path.
2. Heartbeats `POST /v1/endpoints/{endpoint_id}/health` every interval.
3. Reads the local `tgmeter` counters for each configured client and maps the
   client to a lease via `tollgate_provider_lease_map`.
4. Advisory mode (`tollgate_provider_advisory: true`) appends the delta it
   *would* post to `/var/lib/tg-meter/provider-advisory.jsonl` and posts
   nothing; use it for a dry run.
5. Billing mode (`false`, the default) posts `POST /v1/meters` with the delta
   only. The first observation is a baseline, a counter regression re-baselines
   without billing, and the last posted counter is persisted in
   `provider-posted.json`.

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
tollgate_provider_advisory: false         # true = journal-only dry run
tollgate_provider_lease_map:
  "198.51.100.7": "lease-abcd1234"
```

The role renders `/etc/tollgate/provider.env` (mode 0600) and a systemd unit
`tollgate-provider.service`. `--register` is idempotent: a 409 from an existing
provider/service/endpoint is accepted.

## Safety

- Disabled by default (`tollgate_provider_enabled: false`).
- Billing-ready by default (`tollgate_provider_advisory: false`); set `true`
  for a journal-only dry run.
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

## E2-R gate (passed 2026-12-13)

Two genuinely independent uplinks on x280:

- Wi-Fi `192.168.2.12`, public egress `80.187.120.102` (OOB router, direct);
- USB LTE `192.168.1.250`, public egress `9.246.43.229` (cellular);
- OMR server `167.235.218.44:65101`, `ss-server --mptcp`.

Observed:

```text
ip mptcp monitor:
  CREATED         saddr4=192.168.2.12  daddr4=167.235.218.44
  SF_ESTABLISHED  locid=3 saddr4=192.168.1.250 daddr4=167.235.218.44 ifindex=882
ss -Mti: tcp-ulp-mptcp on both sockets
OMR server ss -tn: peers 80.187.120.102 and 9.246.43.229
50 MB download: HTTP 200, 8.25 MB/s
```

Cleanup: client stopped, both temporary endpoints removed, limits restored to
8/8, the LTE source route removed, and the two temporary ACL entries removed
from the OMR server.

Billing is therefore enabled by default in policy. It still requires
`tollgate_provider_enabled: true` and a live control-plane URL.
