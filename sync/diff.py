from __future__ import annotations

from typing import Any, Literal

from sync.logger import get_logger
from sync.models import DiffAction, DnsRecordDiff, ProxyHostDiff, Service
from sync.npm import MANAGED_MARKER

log = get_logger("diff")


def _host_domain(host: dict[str, Any]) -> str:
    """Extract the primary domain name from an NPM proxy host record."""
    names: list[str] = host.get("domain_names", [])
    return names[0] if names else ""


def _host_scheme(host: dict[str, Any]) -> Literal["http", "https"]:
    return "https" if host.get("forward_scheme") == "https" else "http"


def _is_managed(host: dict[str, Any]) -> bool:
    return MANAGED_MARKER in (host.get("advanced_config") or "")


def _certificate_id(host: dict[str, Any]) -> int:
    cert = host.get("certificate_id")
    return cert if isinstance(cert, int) else 0


def _ssl_drift(host: dict[str, Any]) -> list[str]:
    """Return the SSL settings of a host that differ from what prox-sync sets with SSL on.

    Mixed HTTP/2 settings across hosts sharing one (wildcard) certificate make
    browsers reuse a connection for another hostname, which nginx answers with
    421 Misdirected Request. So every managed host must have the same settings.
    """
    fields = ("http2_support", "ssl_forced", "hsts_enabled")
    drift = [field for field in fields if not host.get(field)]
    if _certificate_id(host) == 0:
        drift.append("certificate_id")
    return drift


def compute_npm_diff(
    desired: list[Service],
    actual_hosts: list[dict[str, Any]],
    *,
    ssl: bool = False,
) -> list[ProxyHostDiff]:
    """Compare desired services against existing NPM proxy hosts.

    With ``ssl`` set, managed hosts whose SSL settings (HTTP/2, forced SSL,
    HSTS, certificate) differ from the defaults are updated as well.

    Returns a list of create / update / delete actions.
    """
    desired_by_hostname = {svc.hostname: svc for svc in desired}

    managed_by_hostname: dict[str, dict[str, Any]] = {}
    for host in actual_hosts:
        if _is_managed(host):
            managed_by_hostname[_host_domain(host)] = host

    actions: list[ProxyHostDiff] = []

    for hostname, svc in desired_by_hostname.items():
        existing = managed_by_hostname.pop(hostname, None)
        if existing is None:
            scheme = svc.scheme or "http"
            actions.append(
                ProxyHostDiff(
                    action=DiffAction.CREATE,
                    hostname=hostname,
                    forward_host=svc.container_ip,
                    forward_port=svc.port,
                    forward_scheme=scheme,
                )
            )
            log.info(
                "Plan CREATE proxy host %s → %s://%s:%d",
                hostname,
                scheme,
                svc.container_ip,
                svc.port,
            )
        else:
            host_id = int(existing["id"])
            current_scheme = _host_scheme(existing)
            # Unknown probe result keeps the current scheme instead of flipping it
            scheme = svc.scheme or current_scheme
            ip_changed = existing.get("forward_host") != svc.container_ip
            port_changed = existing.get("forward_port") != svc.port
            scheme_changed = scheme != current_scheme
            ssl_drift = _ssl_drift(existing) if ssl else []
            if ip_changed or port_changed or scheme_changed or ssl_drift:
                actions.append(
                    ProxyHostDiff(
                        action=DiffAction.UPDATE,
                        hostname=hostname,
                        forward_host=svc.container_ip,
                        forward_port=svc.port,
                        forward_scheme=scheme,
                        npm_host_id=host_id,
                        existing_certificate_id=_certificate_id(existing),
                    )
                )
                log.info(
                    "Plan UPDATE proxy host %d (%s) → %s://%s:%d%s",
                    host_id,
                    hostname,
                    scheme,
                    svc.container_ip,
                    svc.port,
                    f" (SSL drift: {', '.join(ssl_drift)})" if ssl_drift else "",
                )

    for hostname, host in managed_by_hostname.items():
        host_id = int(host["id"])
        actions.append(
            ProxyHostDiff(
                action=DiffAction.DELETE,
                hostname=hostname,
                npm_host_id=host_id,
            )
        )
        log.info("Plan DELETE proxy host %d (%s)", host_id, hostname)

    return actions


def compute_dns_creates(
    desired: list[Service],
    actual_records: list[tuple[str, str]],
    npm_ip: str,
    domain: str,
) -> list[DnsRecordDiff]:
    """Plan DNS record creates for desired services that are missing in Pi-hole."""
    desired_domains = {svc.hostname for svc in desired}
    existing_matching = {
        d for d, ip in actual_records if d.endswith(f".{domain}") and ip == npm_ip
    }

    actions: list[DnsRecordDiff] = []
    for d in desired_domains - existing_matching:
        actions.append(DnsRecordDiff(action=DiffAction.CREATE, domain=d, ip=npm_ip))
        log.info("Plan CREATE DNS record %s → %s", d, npm_ip)
    return actions


def compute_dns_deletes(
    deleted_npm_hostnames: set[str],
    actual_records: list[tuple[str, str]],
) -> list[DnsRecordDiff]:
    """Plan DNS deletes only for hostnames removed from NPM in this sync run."""
    records_by_domain = dict(actual_records)
    actions: list[DnsRecordDiff] = []

    for hostname in sorted(deleted_npm_hostnames):
        ip = records_by_domain.get(hostname)
        if ip is None:
            continue
        actions.append(DnsRecordDiff(action=DiffAction.DELETE, domain=hostname, ip=ip))
        log.info("Plan DELETE DNS record %s → %s", hostname, ip)

    return actions
