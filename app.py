import json
import os
import re
import signal
import subprocess
import threading
import time
import uuid
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib import error as urllib_error
from urllib import request as urllib_request
from urllib.parse import quote, unquote, urlsplit

HOST = '0.0.0.0'
PORT = 9002
DATA_DIR = Path(os.environ.get('TOPOLOGY_DATA_DIR', '/app/data'))
TOPOLOGIES_DIR = DATA_DIR / 'topologies'
# Topologies committed to this repo, seeded into the data volume on
# startup so teammates get them from the branch (absent-only; never
# overwrites a volume copy).
BUNDLED_TOPOLOGIES_DIR = Path(__file__).resolve().parent / 'topologies'
BASE_IMAGE = 'scl-plugin-network-topology-ubuntu:0.1'
LLM_URL = os.environ.get('DASHBOARD_LLM_URL', 'http://dashboard/api/llm/chat')
SERVER = None
JOBS = {}
JOBS_LOCK = threading.Lock()

HOST_TYPES = {
    'web-server': {
        'label': 'Web server',
        'ports': ['80/tcp'],
        'description': 'HTTP service with seeded web content.',
    },
    'db': {
        'label': 'Database',
        'ports': ['5432/tcp', '3306/tcp'],
        'description': 'Database-like host with SQLite seed data and DB service hints.',
    },
    'file-server': {
        'label': 'File server',
        'ports': ['8080/tcp'],
        'description': 'HTTP file share seeded with documents.',
    },
    'domain-admin': {
        'label': 'Domain admin',
        'ports': ['22/tcp'],
        'description': 'Privileged workstation identity for AD-style exercises.',
    },
    'normal-user': {
        'label': 'Normal user',
        'ports': ['22/tcp'],
        'description': 'Standard workstation user with low privileges.',
    },
    'jump-box': {
        'label': 'Jump box',
        'ports': ['22/tcp'],
        'description': 'Pivot host intended to bridge access paths.',
    },
    'log-server': {
        'label': 'Log server',
        'ports': ['514/tcp'],
        'description': 'Host prepared with log files for investigation.',
    },
    'static-attacker': {
        'label': 'Static attacker',
        'ports': [],
        'description': 'Very basic Ubuntu attacker running nmap -sS -A brute-force every 5 min.',
    },
}

# Generic (plain base-image) role types — still driven by `type` + host_script.
GENERIC_ROLES = {'web-server', 'db', 'file-server', 'domain-admin', 'normal-user', 'jump-box', 'log-server'}

SLIPS_RUNTIME_IMAGE = 'federation_network-slips:latest'
SERVICE_RUNTIME_IMAGE = 'federation_network-service:latest'
STATIC_ATTACKER_IMAGE = 'federation_network-attacker:latest'


def host_image(host_type):
    return BASE_IMAGE


def node_image(profile):
    """Compose a node's image from its settings — no fused per-role type."""
    profile = profile or {}
    if profile.get('role') == 'attacker':
        return STATIC_ATTACKER_IMAGE
    if profile.get('slips_variant', 'none') != 'none':
        return SLIPS_RUNTIME_IMAGE
    if profile.get('services'):
        return SERVICE_RUNTIME_IMAGE
    return BASE_IMAGE


def node_entrypoint(profile):
    profile = profile or {}
    if profile.get('role') == 'attacker':
        return '/usr/local/bin/static-attacker-entrypoint.sh'
    if profile.get('slips_variant', 'none') != 'none':
        return '/usr/local/bin/slips-entrypoint.sh'
    if profile.get('services'):
        return '/usr/local/bin/service-entrypoint.sh'
    return None


def is_managed_node(profile):
    """A node is 'managed' (profile-composed) if it is a sensor, a static
    attacker, or hosts services."""
    profile = profile or {}
    return (profile.get('role') == 'attacker' or
            profile.get('slips_variant', 'none') != 'none' or
            bool(profile.get('services')))


# Default SSH credentials mirror the original federation runner (README /
# image Dockerfiles): SLIPS peers use admin/G9!..., service hosts use admin/admin.
def default_credentials(profile):
    profile = profile or {}
    if profile.get('slips_variant', 'none') != 'none':
        return 'admin', 'G9!tR4#vX7@cM2$kP8n'
    if profile.get('services'):
        return 'admin', 'admin'
    return 'admin', 'admin'


def expand_repeats(hosts):
    """Expand a host list, cloning each `repeats`-times with unique id/name.

    The plugin replicates internally: a single authored node with repeats=N
    becomes N nodes (N-1, N-2, ...) with fresh ids/names, so IPs/peers are
    allocated independently and reproducibly.
    """
    expanded = []
    for host in hosts or []:
        times = int(host.get('repeats') or 1)
        for index in range(1, times + 1):
            clone = dict(host)
            if index > 1:
                base = host.get('name') or host.get('id') or 'host'
                clone['name'] = f'{base}-{index}'
                clone['id'] = f'{host.get("id", base)}-{index}'
                clone['profile'] = dict(host.get('profile') or {})
                clone['profile']['attacker_pivot'] = False
                clone['repeats'] = 1
            expanded.append(clone)
    return expanded


# Profile registries. Adding a new slips variant / service / connection type
# is a single entry here — no core logic changes required.
SLIPS_PROFILES = {
    'none': {'label': 'None', 'resources': {}, 'modules': []},
    'weak': {
        'label': 'Weak',
        'resources': {'cpus': 4, 'mem': '4g'},  # equal for every variant: variants differ by detectors only
        'modules': ['connected_flows', 'timeline'],
    },
    'middle': {
        'label': 'Middle',
        'resources': {'cpus': 4, 'mem': '4g'},  # equal for every variant: variants differ by detectors only
        'modules': ['connected_flows', 'timeline', 'ml_online'],
    },
    'strong': {
        'label': 'Strong',
        'resources': {'cpus': 4, 'mem': '4g'},  # equal for every variant: variants differ by detectors only
        'modules': ['connected_flows', 'timeline', 'ml_online', 'brute_force'],
    },
}

# Service registry (built-ins; the mounted build source's services.json is
# merged over these at startup). Services are freely combinable on a node and
# never bundled: snmp serves only SNMP; a webpage on :8000 is always the
# explicit `web` tick box (or run_web on a slips sensor).
SERVICES = {
    'ftp': {
        'label': 'FTP server',
        'entrypoint': 'ftp-entrypoint.sh',
        'ports': ['21/tcp'],
        'target_role': 'ftp',
    },
    'snmp': {
        'label': 'SNMP',
        'entrypoint': 'snmp-entrypoint.sh',
        'ports': ['161/udp'],
        'target_role': 'snmp',
    },
    'web': {
        'label': 'Web server',
        'entrypoint': 'web-entrypoint.sh',
        'ports': ['8000/tcp'],
        'target_role': 'web',
    },
    'apache': {
        # The slips-image webpage (apache on :8000, /var/www/slips_site).
        # Meaningful on sensor hosts (node_config maps it to RUN_WEB=1);
        # on a plain service host it is translated to the 'web' service,
        # which serves the same consolidated frontpage from /www.
        'label': 'Apache webpage',
        'entrypoint': 'slips-run-web',
        'ports': ['8000/tcp'],
        'target_role': 'web',
    },
    'sqlite': {
        'label': 'SQLite DB',
        'entrypoint': 'service-entrypoint.sh',
        'ports': ['8010/tcp'],
        'target_role': 'sqlite',
    },
}

# Connection registry is loaded from connections.json (next to app.py) so new
# external/internal connection types can be added without touching code.
# Commands use absolute /scripts/ paths: the images bake the scripts there and
# cron's default PATH does not include /scripts.
DEFAULT_CONNECTION_TYPES = {
    'wikipedia': {
        'label': 'Wikipedia (external)',
        'scope': 'external',
        'interval': '*/5 * * * *',
        'command': '/scripts/internet-traffic.sh wikipedia',
    },
    'google': {
        'label': 'Google (external)',
        'scope': 'external',
        'interval': '*/7 * * * *',
        'command': '/scripts/internet-traffic.sh google',
    },
    'reddit': {
        'label': 'Reddit, 30s reload (external)',
        'scope': 'external',
        'interval': '*/5 * * * *',
        'command': '/scripts/internet-traffic.sh reddit',
    },
    'images': {
        'label': 'Images (external)',
        'scope': 'external',
        'interval': '*/7 * * * *',
        'command': '/scripts/internet-traffic.sh images',
    },
    'github': {
        'label': 'GitHub (external)',
        'scope': 'external',
        'interval': '*/6 * * * *',
        'command': '/scripts/internet-traffic.sh github',
    },
    'news': {
        'label': 'BBC News (external)',
        'scope': 'external',
        'interval': '*/4 * * * *',
        'command': '/scripts/internet-traffic.sh news',
    },
    'ftp_check': {
        'label': 'FTP check (internal)',
        'scope': 'internal',
        'interval': '* * * * *',
        'command': '/scripts/check-ftp.sh {target}',
        'target_role': 'ftp',
    },
    'web_internal': {
        'label': 'Internal web (internal)',
        'scope': 'internal',
        'interval': '*/2 * * * *',
        'command': '/scripts/curl-website.sh http://{target}:8000',
        'target_role': 'web',
    },
    'sqlite_check': {
        'label': 'SQLite query (internal)',
        'scope': 'internal',
        'interval': '*/2 * * * *',
        'command': '/scripts/check-sqlite.sh {target}',
        'target_role': 'sqlite',
    },
}

CONNECTIONS_FILE = Path(__file__).resolve().parent / 'connections.json'


def _load_connection_types():
    types = dict(DEFAULT_CONNECTION_TYPES)
    try:
        if CONNECTIONS_FILE.exists():
            loaded = json.loads(CONNECTIONS_FILE.read_text(encoding='utf8'))
            if isinstance(loaded, dict):
                for cid, spec in loaded.items():
                    if isinstance(spec, dict):
                        types[cid] = spec
    except Exception:
        pass
    return types


CONNECTION_TYPES = _load_connection_types()

# Extra connection types that hit a specific device rather than a role. The
# plugin resolves {target} by hostname (stable across IP changes); a Role target
# is only a fallback for a connection whose target device was never chosen.
def _normalize_profile(profile):
    """Coerce a host profile to a known shape; drop unknown/nonexistent ids.

    connections is a unified list of connection instances:
        [{"id": "ftp_check", "target": "ftp-1", "interval": "* * * * *"}]
    Legacy forms (list of plain ids) and the old separate `internal` field are
    folded into this single list.
    """
    if not isinstance(profile, dict):
        profile = {}
    slips_variant = profile.get('slips_variant', 'none')
    if slips_variant not in SLIPS_PROFILES:
        slips_variant = 'none'
    services = [s for s in (profile.get('services') or []) if s in SERVICES]
    connections = _normalize_connections(profile.get('connections'), profile.get('internal'))
    return {
        'role': profile.get('role') if profile.get('role') == 'attacker' else None,
        'slips_variant': slips_variant,
        'attacker_pivot': bool(profile.get('attacker_pivot')),
        'services': services,
        'connections': connections,
    }


def _normalize_connections(connections, internal=None):
    """Unify profile connections (external + internal) into list of instances.

    Each instance: {"id", "target", "interval"}. `target` is the specific
    device hostname for internal connections ('' = fall back to role);
    `interval` overrides the type default ('' = use the type default).
    Accepts legacy list-of-ids and the old internal list-of-{id,target}.
    """
    result = []

    def push(connection_id, target='', interval=''):
        if connection_id not in CONNECTION_TYPES:
            return
        result.append({'id': connection_id, 'target': str(target or ''), 'interval': str(interval or '')})

    for entry in connections or []:
        if isinstance(entry, dict):
            push(entry.get('id'), entry.get('target'), entry.get('interval'))
        elif isinstance(entry, str):
            push(entry)

    for entry in internal or []:
        if isinstance(entry, dict):
            push(entry.get('id'), entry.get('target'), entry.get('interval'))
        elif isinstance(entry, str):
            push(entry)

    # keep only internal-scoped entries normalised already; dedupe exact (id,target)
    seen = set()
    deduped = []
    for conn in result:
        key = (conn['id'], conn['target'], conn['interval'])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(conn)
    return deduped


def _connection_cron_lines(topology, profile):
    """Expand a host's connection instances into concrete crontab lines.

    External connections have fixed commands. Internal connections resolve
    {target} to the device (hostname) chosen for that connection; if no
    device was chosen, fall back to any host that provides the required
    service role. A target that names an authored host with repeats>1 fans
    out to every expanded instance of that group (one cron line per
    instance), so pointing at a duplicated host means "the whole group" and
    every clone of the source keeps an identical crontab.
    Each instance may carry its own interval override.
    """
    lines = []
    role_to_host = {}
    targets = set()
    repeat_groups = {}
    for net in topology.get('networks', []):
        for host in net.get('hosts', []):
            times = int(host.get('repeats') or 1)
            if times > 1:
                base = host.get('name') or host.get('id')
                if base:
                    repeat_groups[base] = [base] + [f'{base}-{i}' for i in range(2, times + 1)]
        for host in expand_repeats(net.get('hosts', [])):
            targets.add(host['name'])
            hprofile = host.get('profile') or {}
            for svc in hprofile.get('services', []):
                role_to_host.setdefault(svc, host['name'])
                role = (SERVICES.get(svc) or {}).get('target_role')
                if role:
                    # e.g. 'apache' also counts as a 'web' provider, so
                    # web_internal's fallback finds slips-served webpages.
                    role_to_host.setdefault(role, host['name'])
    for entry in profile.get('connections', []):
        ct = CONNECTION_TYPES.get(entry.get('id'))
        if not ct:
            continue
        command = ct['command']
        interval = entry.get('interval') or ct.get('interval') or '* * * * *'
        # Never emit a malformed crontab line: cron schedule fields must be
        # exactly 5 tokens, otherwise `crontab -` rejects the whole file and
        # the node's entrypoint dies (silently losing the host).
        if len(interval.split()) != 5:
            interval = ct.get('interval') or '* * * * *'
            if len(interval.split()) != 5:
                interval = '* * * * *'
        target_role = ct.get('target_role')
        if target_role:
            target = entry.get('target') or ''
            names = repeat_groups.get(target)
            if not names:
                if target not in targets:
                    target = role_to_host.get(target_role, 'localhost')
                names = [target]
            for name in names:
                lines.append(f"{interval} {command.replace('{target}', name)}")
            continue
        lines.append(f"{interval} {command}")
    return lines


# Config is the single source of truth for a node. The plugin bakes a
# bash-sourcable file (node.conf) into the container at boot (via its
# entrypoint) — no per-node environment variables, no host bind-mounts.
NODE_CONFIG_PATH = '/opt/network-setup/node.conf'
# Resolvers for hosts on internet-enabled networks. The sim networks are
# docker-internal, where docker's embedded DNS answers container names but
# never forwards outside names; with explicit `dns:` it forwards them to
# these servers (reached through the topology router's NAT) while container
# names keep resolving. Public resolvers on purpose: the pivot firewall
# blocks the local campus range.
SIM_DNS = [x.strip() for x in os.environ.get('SIM_DNS', '8.8.8.8,1.1.1.1').split(',') if x.strip()]


def keepalive_targets(topology):
    """URLs every slips sensor curls every 30s (Zeek keepalive loop).

    Mirrors the original fixed experiment's loop (FTP host on :21, web
    hosts on :8000) but resolved from the live topology: hosts providing
    the ftp service, hosts serving HTTP on 8000 (the explicit `web`
    service, or a sensor with run_web). snmp serves only SNMP — web is
    never bundled into another service.
    """
    targets = []
    for net in topology.get('networks', []):
        for host in expand_repeats(net.get('hosts', [])):
            hprofile = host.get('profile') or {}
            services = hprofile.get('services') or []
            if 'ftp' in services:
                targets.append(f'http://{host["name"]}:21')
            serves_web = ('web' in services or 'apache' in services or
                          (hprofile.get('slips_variant', 'none') != 'none' and host.get('run_web')))
            if serves_web:
                targets.append(f'http://{host["name"]}:8000')
    return targets


def node_config(topology, host, profile, peer_names, gateway_ip=''):
    """Return the node.conf content (bash-sourcable) encoding a node's setup."""
    profile = profile or {}
    out = []
    is_sensor = profile.get('slips_variant', 'none') != 'none'
    services = list(profile.get('services') or [])
    if is_sensor:
        sv = profile['slips_variant']
        if sv in SLIPS_PROFILES:
            out.append(f'SLIPS_PROFILE={sv}')
        if peer_names:
            out.append(f"SLIPS_PEERS='{','.join(peer_names)}'")
        if 'apache' in services or host.get('run_web'):
            # the slips image starts apache on :8000 when RUN_WEB=1
            out.append('RUN_WEB=1')
        targets = keepalive_targets(topology)
        if targets:
            out.append(f"KEEPALIVE_TARGETS='{' '.join(targets)}'")
        # 'apache' is realized via RUN_WEB, not the image-less service list.
        services = [s for s in services if s != 'apache']
    elif services:
        # 'apache' only exists on the slips image; on a plain service host
        # the same consolidated frontpage is served by the 'web' service.
        services = list(dict.fromkeys('web' if s == 'apache' else s for s in services))
    if services:
        out.append(f"SERVICES='{','.join(services)}'")
    if gateway_ip:
        # every managed node routes via the topology router (its entrypoint
        # sets the default route; the sim networks are docker-internal)
        out.append(f'GATEWAY_IP={gateway_ip}')
    cron = [line for line in _connection_cron_lines(topology, profile) if line.strip()]
    if cron:
        out.append(f"EXTRA_CRON='{chr(10).join(cron)}'")
    return '\n'.join(out) + ('\n' if out else '')


def peer_names_of(topology):
    """Hostnames of all sensor peers (used to populate SLIPS_PEERS)."""
    return [
        h['name']
        for net in topology.get('networks', [])
        for h in expand_repeats(net.get('hosts', []))
        if (h.get('profile') or {}).get('slips_variant', 'none') != 'none'
    ]


INDEX_HTML = r"""<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Network Topology Builder</title>
    <style>
      :root {
        color-scheme: light;
        --bg: #f4f6f8;
        --panel: #ffffff;
        --line: #cfd8e3;
        --ink: #17202a;
        --muted: #5d6978;
        --accent: #1167b1;
        --danger: #a93226;
        --ok: #18794e;
        --fed: #e07b1f;
        --fed-strong: #c96a10;
        --fed-bg: #fdf1e3;
      }
      * { box-sizing: border-box; }
      html, body {
        height: 100%;
      }
      body {
        margin: 0;
        background: var(--bg);
        color: var(--ink);
        font-family: system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
        height: 100vh;
        overflow: hidden;
      }
      main {
        width: 100%;
        max-width: none;
        margin: 0 auto;
        padding: 18px 20px 22px;
        height: 100vh;
        display: flex;
        flex-direction: column;
        min-height: 0;
      }
      header {
        display: flex;
        align-items: flex-start;
        justify-content: space-between;
        gap: 18px;
        margin-bottom: 18px;
      }
      h1, h2, h3 { margin: 0; }
      h1 { font-size: 28px; }
      h2 { font-size: 18px; margin-bottom: 12px; }
      h3 { font-size: 15px; margin-bottom: 10px; }
      p { color: var(--muted); line-height: 1.45; }
      button, input, select, textarea {
        font: inherit;
      }
      button {
        border: 1px solid var(--accent);
        background: var(--accent);
        color: white;
        border-radius: 6px;
        padding: 8px 12px;
        cursor: pointer;
      }
      button.secondary {
        background: white;
        color: var(--accent);
      }
      button.danger {
        border-color: var(--danger);
        background: var(--danger);
      }
      /* Federation-branch additions are tinted orange to separate them from
         the original plugin's blue/white chrome. */
      button.fed {
        border: 1px solid var(--fed-strong);
        background: var(--fed);
        color: white;
      }
      button.fed.secondary {
        background: var(--fed-bg);
        color: var(--fed-strong);
        border-color: var(--fed);
      }
      .fed-field input, .fed-field select, .fed-field textarea {
        border-color: var(--fed);
        background: var(--fed-bg);
      }
      .fed-field label {
        color: #9a4f0a;
      }
      .fed-box {
        border: 1px solid var(--fed);
        background: var(--fed-bg);
        border-radius: 8px;
        padding: 10px;
      }
      .fed-box h5 {
        color: var(--fed-strong);
        margin: 0 0 8px;
      }
      .combo-row {
        display: flex;
        gap: 6px;
        align-items: center;
        margin-bottom: 6px;
      }
      .combo-row select, .combo-row input { flex: 1 1 0; }
      .combo-row button { white-space: nowrap; }
      .conn-editor { margin-top: 2px; }
      button:disabled {
        opacity: .55;
        cursor: not-allowed;
      }
      input, select, textarea {
        width: 100%;
        border: 1px solid var(--line);
        border-radius: 6px;
        padding: 8px;
        background: white;
        color: var(--ink);
      }
      textarea {
        min-height: 90px;
        resize: vertical;
      }
      label {
        display: block;
        color: #344054;
        font-size: 13px;
        font-weight: 600;
        margin-bottom: 5px;
      }
      .grid {
        display: grid;
        grid-template-columns: minmax(0, 1fr) minmax(420px, 0.78fr);
        gap: 18px;
        align-items: stretch;
        flex: 1 1 auto;
        min-height: 0;
      }
      .panel {
        background: var(--panel);
        border: 1px solid var(--line);
        border-radius: 8px;
        padding: 16px;
        min-width: 0;
        min-height: 0;
        overflow: auto;
      }
      .row {
        display: grid;
        grid-template-columns: repeat(12, minmax(0, 1fr));
        gap: 10px;
        align-items: end;
      }
      .span-2 { grid-column: span 2; }
      .span-3 { grid-column: span 3; }
      .span-4 { grid-column: span 4; }
      .span-5 { grid-column: span 5; }
      .span-6 { grid-column: span 6; }
      .span-8 { grid-column: span 8; }
      .span-12 { grid-column: span 12; }
      .network, .host, .saved-item {
        border: 1px solid var(--line);
        border-radius: 8px;
        padding: 12px;
        margin-bottom: 12px;
        background: #fbfcfe;
      }
      .host {
        background: white;
      }
      .host-head {
        display: flex;
        justify-content: space-between;
        align-items: baseline;
        gap: 10px;
        margin-bottom: 10px;
      }
      .host-head h4 {
        margin: 0;
        font-size: 15px;
      }
      .inline-ip {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        color: #475569;
        font-size: 12px;
        font-weight: 700;
        white-space: nowrap;
      }
      .inline-ip code {
        font: inherit;
        background: #eef2ff;
        color: #1d4ed8;
        border-radius: 999px;
        padding: 1px 7px;
      }
      .network {
        background: #f8fbff;
        position: relative;
        box-shadow: inset 4px 0 0 #2563eb;
      }
      .network-banner {
        display: flex;
        justify-content: space-between;
        align-items: center;
        gap: 12px;
        margin: -12px -12px 12px;
        padding: 10px 12px;
        background: linear-gradient(90deg, #dbeafe, #eff6ff);
        border-bottom: 1px solid #cfe0fb;
        border-radius: 8px 8px 0 0;
        color: #1e40af;
      }
      .network-banner .label {
        font-size: 11px;
        font-weight: 800;
        letter-spacing: 0;
        text-transform: uppercase;
      }
      .network-banner .meta {
        font-size: 12px;
        font-weight: 600;
        color: #334155;
      }
      .network-banner .meta strong {
        color: #0f172a;
      }
      .network-head {
        display: flex;
        justify-content: space-between;
        align-items: center;
        gap: 12px;
        margin-bottom: 10px;
        padding-top: 2px;
      }
      .network-head h3 {
        margin: 0;
      }
      .network-body {
        border-top: 1px dashed #cfdced;
        margin-top: 14px;
        padding-top: 14px;
      }
      .host-list {
        display: grid;
        gap: 12px;
      }
      .toolbar {
        display: flex;
        gap: 8px;
        flex-wrap: wrap;
        align-items: center;
      }
      .muted { color: var(--muted); }
      .status {
        min-height: 22px;
        color: var(--muted);
        margin-top: 10px;
        position: sticky;
        bottom: 8px;
        z-index: 2;
        border: 1px solid var(--line);
        border-radius: 6px;
        padding: 8px 10px;
        background: white;
      }
      .pill {
        display: inline-flex;
        align-items: center;
        border: 1px solid var(--line);
        border-radius: 999px;
        padding: 2px 8px;
        font-size: 12px;
        background: white;
        color: var(--muted);
      }
      .pill.ok { color: var(--ok); border-color: #9bd3b5; }
      .pill.bad { color: var(--danger); border-color: #e5aaa3; }
      .pill.busy { color: #a05c00; border-color: #f1cc8e; }
      .checkbox-line {
        display: flex;
        align-items: center;
        gap: 8px;
        font-weight: 500;
        color: #344054;
      }
      .checkbox-line input {
        width: auto;
      }
      .interface-list {
        display: flex;
        flex-wrap: wrap;
        gap: 8px;
      }
      .interface-pill {
        display: inline-flex;
        align-items: center;
        gap: 8px;
        padding: 5px 10px;
        border-radius: 999px;
        background: #f8fafc;
        border: 1px solid #d6dee8;
        color: #334155;
        font-size: 12px;
        font-weight: 600;
      }
      .interface-pill strong {
        color: #0f172a;
      }
      .firewall-graph {
        border: 1px solid var(--line);
        border-radius: 8px;
        background: #f8fbff;
        padding: 10px;
        overflow: auto;
      }
      .graph-canvas {
        width: 100%;
        height: auto;
        min-height: 420px;
        min-width: 900px;
        display: block;
      }
      .graph-edge {
        fill: none;
        stroke-width: 2;
        cursor: pointer;
        pointer-events: stroke;
      }
      .graph-edge.allowed {
        stroke: #18794e;
      }
      .graph-edge.blocked {
        stroke: #9aa7b8;
        stroke-dasharray: 7 6;
      }
      .graph-edge-label {
        font-size: 11px;
        font-weight: 700;
        text-anchor: middle;
        paint-order: stroke;
        stroke: rgba(248, 251, 255, 0.95);
        stroke-width: 4px;
        pointer-events: none;
      }
      .graph-edge-label.allowed {
        fill: #18794e;
      }
      .graph-edge-label.blocked {
        fill: #7b8794;
      }
      .router-link {
        stroke: #94a3b8;
        stroke-width: 2;
        fill: none;
      }
      .network-link {
        stroke-width: 2.5;
        fill: none;
        opacity: 0.95;
      }
      .network-link.default {
        stroke: #2563eb;
      }
      .network-link.attached {
        stroke: #cbd5e1;
        stroke-dasharray: 6 5;
      }
      .graph-legend {
        display: flex;
        flex-wrap: wrap;
        gap: 10px;
        align-items: center;
      }
      .legend-item {
        display: inline-flex;
        align-items: center;
        gap: 8px;
        border: 1px solid var(--line);
        border-radius: 999px;
        background: white;
        color: var(--muted);
        padding: 4px 12px;
        font-size: 13px;
        white-space: nowrap;
      }
      .legend-line {
        width: 28px;
        height: 0;
        border-top: 3px solid currentColor;
        display: inline-block;
      }
      .legend-line.dashed {
        border-top-style: dashed;
      }
      .legend-line.router {
        color: #94a3b8;
      }
      .legend-line.network {
        color: #2563eb;
      }
      .legend-line.allowed {
        color: #18794e;
      }
      .legend-line.blocked {
        color: #9aa7b8;
      }
      .graph-node circle {
        stroke: var(--accent);
        stroke-width: 2;
        fill: white;
      }
      .graph-node {
        cursor: grab;
      }
      .graph-node:active {
        cursor: grabbing;
      }
      .graph-node.router-node rect {
        stroke: #475569;
        stroke-width: 2;
        fill: #f8fafc;
      }
      .graph-node.network-node circle {
        fill: #ffffff;
      }
      .graph-node text {
        font-size: 13px;
        font-weight: 700;
        fill: #17202a;
        text-anchor: middle;
        pointer-events: none;
      }
      .graph-node .subtext {
        font-size: 11px;
        font-weight: 500;
        fill: #5d6978;
      }
      .graph-legend {
        display: flex;
        gap: 10px;
        flex-wrap: wrap;
        margin-bottom: 10px;
      }
      .graph-legend .pill {
        background: white;
      }
      .saved-item h3 {
        display: flex;
        justify-content: space-between;
        gap: 8px;
      }
      pre {
        overflow: auto;
        min-height: 360px;
        max-height: 760px;
        background: #111827;
        color: #e5e7eb;
        padding: 12px;
        border-radius: 8px;
        font-size: 12px;
      }
      textarea.json {
        min-height: 120px;
        max-height: 300px;
        resize: vertical;
        font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;
        white-space: pre;
      }
      .router-box {
        border: 1px solid var(--line);
        border-radius: 8px;
        background: #f8fbff;
        padding: 12px;
        margin-bottom: 12px;
      }
      .router-list {
        display: grid;
        gap: 12px;
        min-height: 100%;
      }
      .router-card {
        border: 1px solid var(--line);
        border-radius: 8px;
        padding: 12px;
        background: #f7fbff;
        min-height: 100%;
      }
      .router-card.root {
        background: #eef6ff;
      }
      @media (max-width: 920px) {
        body {
          overflow: auto;
        }
        main {
          height: auto;
          min-height: 100vh;
        }
        .grid {
          grid-template-columns: 1fr;
          flex: 0 0 auto;
          min-height: auto;
        }
        .panel {
          overflow: visible;
        }
        .span-2, .span-3, .span-4, .span-5, .span-6, .span-8 { grid-column: span 12; }
      }
    </style>
  </head>
  <body>
    <main>
      <header>
        <div>
          <h1>Network Topology Builder</h1>
          <p>Create routed Ubuntu-based SCL labs with segmented networks, host roles, firewall rules, users, and generated data.</p>
        </div>
        <div class="toolbar">
          <button id="saveTopology">Save topology</button>
          <button class="secondary" id="newTopology">New</button>
          <button class="fed secondary" id="buildImages" title="Build the federation_network-* runtime images">Build images</button>
        </div>
      </header>
      <div class="grid">
        <section class="panel">
          <h2>Topology</h2>
          <div class="row">
            <div class="span-5">
              <label for="topologyName">Name</label>
              <input id="topologyName" value="Corporate training lab">
            </div>
            <div class="span-3">
              <label for="networkCount">Networks</label>
              <input id="networkCount" type="number" min="0" max="8" value="3">
            </div>
            <div class="span-4">
              <div class="muted" style="padding-top: 28px">Choose how many networks here; set hosts per network on each network card.</div>
            </div>
          </div>
          <p class="muted">Create routed Ubuntu-based SCL labs with segmented networks, multiple routers per network, firewall rules, users, and generated data.</p>
          <div class="router-box">
            <h3>Router</h3>
            <div class="row">
              <div class="span-3">
                <label class="checkbox-line" style="margin: 0">
                  <input id="routerSshEnabled" type="checkbox">
                  <span>Enable SSH on router</span>
                </label>
              </div>
              <div class="span-3">
                <label for="routerUsername">SSH user</label>
                <input id="routerUsername" value="admin">
              </div>
              <div class="span-3">
                <label for="routerPassword">SSH password</label>
                <input id="routerPassword" value="strato">
              </div>
              <div class="span-3">
                <label>&nbsp;</label>
                <div class="muted">Use these credentials to reach the router from `playground-net`.</div>
              </div>
            </div>
          </div>
          <div class="row" style="margin-bottom: 10px">
            <div class="span-6">
              <label for="hackerlabNetwork">Hackerlab network</label>
              <select id="hackerlabNetwork"></select>
            </div>
            <div class="span-6">
              <div class="muted" style="padding-top: 28px">
                The `scl-hackerlab` container is attached here so you can start from that network and reach its hosts.
              </div>
            </div>
          </div>
          <div class="router-box">
            <div class="toolbar" style="justify-content: space-between; margin-bottom: 10px">
              <h3>Routers</h3>
              <button class="secondary" id="addRouter">Add router</button>
            </div>
            <p class="muted" style="margin: 0 0 10px">Attach any network to one or more routers. The selected default gateway router is the one hosts use as their primary path.</p>
            <div id="routers" class="router-list"></div>
          </div>
          <div class="toolbar">
            <button class="fed" id="rebuildNetworks" title="Add or remove networks to match the Networks field (hosts stay per network)">Apply network count</button>
            <button class="secondary" id="balancedPreset">Balanced preset</button>
            <button class="secondary" id="enterprisePreset">Enterprise preset</button>
          </div>
          <div id="networks"></div>
          <h2>Firewall</h2>
          <p class="muted">Allowed paths are directional. Return traffic for established connections is automatically allowed.</p>
          <div class="graph-legend">
            <span class="legend-item"><span class="legend-line router"></span>Router link</span>
            <span class="legend-item"><span class="legend-line network"></span>Network attachment</span>
            <span class="legend-item"><span class="legend-line allowed"></span>Firewall A → B allowed</span>
            <span class="legend-item"><span class="legend-line blocked dashed"></span>Firewall A → B blocked</span>
          </div>
          <div id="firewallGraph" class="firewall-graph"></div>
          <div class="status" id="status"></div>
        </section>
        <aside class="panel">
          <h2>Saved Topologies</h2>
          <div id="savedTopologies"></div>
          <h2>Selected Topology JSON</h2>
          <textarea id="selectedJson" class="json" readonly>{}</textarea>
        </aside>
      </div>
    </main>
    <script>
      function fitHostIframe() {
        try {
          const frame = window.frameElement;
          if (!frame || !window.parent) return;
          const rect = frame.getBoundingClientRect();
          const parentHeight = window.parent.innerHeight || document.documentElement.clientHeight;
          const height = Math.max(560, Math.floor(parentHeight - rect.top - 6));
          const heightPx = `${height}px`;
          frame.style.setProperty('height', heightPx, 'important');
          frame.style.setProperty('min-height', heightPx, 'important');
          frame.style.setProperty('width', '100%', 'important');

          const cardBody = frame.closest('.card-body');
          const card = frame.closest('.card');
          if (cardBody) {
            cardBody.style.setProperty('height', heightPx, 'important');
            cardBody.style.setProperty('min-height', heightPx, 'important');
            cardBody.style.setProperty('overflow', 'hidden', 'important');
          }
          if (card) {
            const cardRect = card.getBoundingClientRect();
            const cardHeight = Math.max(620, Math.floor(parentHeight - cardRect.top - 6));
            card.style.setProperty('height', `${cardHeight}px`, 'important');
            card.style.setProperty('min-height', `${cardHeight}px`, 'important');
            card.style.setProperty('display', 'flex', 'important');
            card.style.setProperty('flex-direction', 'column', 'important');
          }
        } catch (error) {
          // Cross-origin hosts cannot be resized from inside the iframe.
        }
      }
      fitHostIframe();
      window.addEventListener('resize', fitHostIframe);
      window.addEventListener('load', fitHostIframe);
      setTimeout(fitHostIframe, 100);
      setTimeout(fitHostIframe, 500);
      setTimeout(fitHostIframe, 1200);

      const HOST_TYPES = __HOST_TYPES__;
      const SLIPS_PROFILES = __SLIPS_PROFILES__;
      const SERVICES = __SERVICES__;
      const CONNECTION_TYPES = __CONNECTION_TYPES__;
      const networksEl = document.getElementById('networks');
      const firewallGraphEl = document.getElementById('firewallGraph');
      const statusEl = document.getElementById('status');
      const savedEl = document.getElementById('savedTopologies');
      const selectedJsonEl = document.getElementById('selectedJson');
      const topologyName = document.getElementById('topologyName');
      const networkCount = document.getElementById('networkCount');
      const routerSshEnabled = document.getElementById('routerSshEnabled');
      const routerUsername = document.getElementById('routerUsername');
      const routerPassword = document.getElementById('routerPassword');
      const hackerlabNetwork = document.getElementById('hackerlabNetwork');
      const routersEl = document.getElementById('routers');

      let model = null;
      let saved = [];
      let selectedId = null;
      let busyTopologyId = '';
      let busyTopologyAction = '';
      let dragState = null;

      function roleOptions(selected) {
        return Object.entries(HOST_TYPES).map(([value, info]) => {
          return `<option value="${value}" ${value === selected ? 'selected' : ''}>${info.label}</option>`;
        }).join('');
      }

      function defaultNetworks() {
        // A single federation network: 3 SLIPS peers (weak/middle/strong) plus
        // the service devices. No separate victim/target network. SSH creds
        // mirror the original runner (admin admin / slips admin G9!...).
        const slipsUser = 'admin', slipsPass = 'G9!tR4#vX7@cM2$kP8n';
        const svcUser = 'admin', svcPass = 'admin';
        const net = {
          id: 'network1',
          name: 'Federation',
          cidr: '10.77.1.0/24',
          internet: true,
          hosts: [
            { id: 'slips-weak', name: 'slips-weak', type: 'normal-user', image: 'ubuntu:24.04',
              ssh_enabled: true, username: slipsUser, password: slipsPass, generate_data: false,
              data_prompt: '', data_content: '', repeats: 1,
              profile: { slips_variant: 'weak', attacker_pivot: false, services: [], connections: [] } },
            { id: 'slips-middle', name: 'slips-middle', type: 'normal-user', image: 'ubuntu:24.04',
              ssh_enabled: true, username: slipsUser, password: slipsPass, generate_data: false,
              data_prompt: '', data_content: '', repeats: 1,
              profile: { slips_variant: 'middle', attacker_pivot: false, services: [], connections: [] } },
            { id: 'slips-strong', name: 'slips-strong', type: 'normal-user', image: 'ubuntu:24.04',
              ssh_enabled: true, username: slipsUser, password: slipsPass, generate_data: false,
              data_prompt: '', data_content: '', repeats: 1,
              profile: { slips_variant: 'strong', attacker_pivot: false, services: [], connections: [] } },
            { id: 'ftp-1', name: 'ftp-1', type: 'normal-user', image: 'ubuntu:24.04',
              ssh_enabled: true, username: svcUser, password: svcPass, generate_data: false,
              data_prompt: '', data_content: '', repeats: 1,
              profile: { slips_variant: 'none', attacker_pivot: false, services: ['ftp'], connections: [] } },
            { id: 'web-1', name: 'web-1', type: 'normal-user', image: 'ubuntu:24.04',
              ssh_enabled: true, username: svcUser, password: svcPass, generate_data: false,
              data_prompt: '', data_content: '', repeats: 1,
              profile: { slips_variant: 'none', attacker_pivot: false, services: ['web'], connections: [] } },
            { id: 'snmp-1', name: 'snmp-1', type: 'normal-user', image: 'ubuntu:24.04',
              ssh_enabled: true, username: svcUser, password: svcPass, generate_data: false,
              data_prompt: '', data_content: '', repeats: 1,
              profile: { slips_variant: 'none', attacker_pivot: false, services: ['snmp'], connections: [] } },
            { id: 'attacker-1', name: 'attacker-1', type: 'static-attacker', image: 'ubuntu:24.04',
              ssh_enabled: false, username: 'admin', password: 'strato', generate_data: false,
              data_prompt: '', data_content: '', repeats: 1,
              profile: { role: 'attacker' } },
          ],
        };
        return [net];
      }

      function defaultRouters() {
        return [{
          id: 'router1',
          name: 'core',
          parent_router_id: '',
          ssh_enabled: false,
          username: 'admin',
          password: 'strato'
        }];
      }

      function defaultFirewall(networks) {
        const allowed = [];
        for (let i = 0; i < networks.length; i++) {
          for (let j = 0; j < networks.length; j++) {
            if (i !== j && (i === 2 || j === 0)) {
              allowed.push(`${networks[i].id}->${networks[j].id}`);
            }
          }
        }
        return allowed;
      }

      function resetModel() {
        const nets = defaultNetworks();
        const routers = defaultRouters();
        nets.forEach((network) => {
          network.router_ids = [routers[0].id];
          network.default_router_id = routers[0].id;
        });
        model = {
          id: selectedId,
          name: topologyName.value || 'Corporate training lab',
          created_at: null,
          updated_at: null,
          routers,
          router: {
            ssh_enabled: false,
            username: 'admin',
            password: 'strato',
            firewall: { allowed: defaultFirewall(nets) }
          },
          infrastructure: { hackerlab_network_id: nets[0]?.id || '' },
          networks: nets,
          visual: { routers: {}, networks: {} }
        };
        render();
      }

      function render() {
        if (!model) resetModel();
        model.routers = normalizeRouters(model.routers || defaultRouters());
        model.visual = normalizeVisual(model.visual);
        model.router = model.router || {};
        model.router.ssh_enabled = Boolean(model.router.ssh_enabled);
        model.router.username = model.router.username || 'admin';
        model.router.password = model.router.password || 'strato';
        model.router.firewall = model.router.firewall || {};
        model.router.firewall.allowed = model.router.firewall.allowed || [];
        model.infrastructure = model.infrastructure || {};
        if (!model.infrastructure.hackerlab_network_id || !model.networks.find((network) => network.id === model.infrastructure.hackerlab_network_id)) {
          model.infrastructure.hackerlab_network_id = model.networks[0]?.id || '';
        }
        model.networks.forEach((network) => {
          normalizeNetworkRouters(network);
          if (!network.router_ids.includes(network.default_router_id)) {
            network.default_router_id = network.router_ids[0] || model.routers[0]?.id || '';
          }
        });
        topologyName.value = model.name || '';
        networkCount.value = model.networks.length;
        routerSshEnabled.checked = model.router.ssh_enabled;
        routerUsername.value = model.router.username;
        routerPassword.value = model.router.password;
        hackerlabNetwork.innerHTML = model.networks.map((network) => `<option value="${escapeHtml(network.id)}" ${network.id === model.infrastructure.hackerlab_network_id ? 'selected' : ''}>${escapeHtml(network.name)}</option>`).join('');
        hackerlabNetwork.value = model.infrastructure.hackerlab_network_id || '';
        routersEl.innerHTML = model.routers.map((router, index) => routerTemplate(router, index)).join('');
        networksEl.innerHTML = model.networks.map((network, index) => networkTemplate(network, index)).join('');
        firewallGraphEl.innerHTML = firewallGraphTemplate();
        selectedJsonEl.value = JSON.stringify(collect(), null, 2);
      }

      function normalizeVisual(visual) {
        const safe = visual && typeof visual === 'object' ? visual : {};
        const routers = safe.routers && typeof safe.routers === 'object' ? safe.routers : {};
        const networks = safe.networks && typeof safe.networks === 'object' ? safe.networks : {};
        return { routers, networks };
      }

      function normalizeNetworkRouters(network) {
        const validRouterIds = new Set((model.routers || []).map((router) => router.id));
        const legacyRouterId = network.router_id || '';
        const routerIds = Array.isArray(network.router_ids) ? network.router_ids.slice() : [];
        if (legacyRouterId && !routerIds.includes(legacyRouterId)) {
          routerIds.unshift(legacyRouterId);
        }
        if (!routerIds.length) {
          routerIds.push(model.routers[0]?.id || '');
        }
        const unique = Array.from(new Set(routerIds.filter((routerId) => validRouterIds.has(routerId))));
        const defaultId = network.default_router_id && validRouterIds.has(network.default_router_id) ? network.default_router_id : unique[0];
        network.router_ids = [defaultId, ...unique.filter((routerId) => routerId !== defaultId)];
        if (!network.router_ids.length) {
          network.router_ids = [model.routers[0]?.id || ''];
        }
        network.default_router_id = network.router_ids[0];
      }

      function normalizeRouters(routers) {
        const items = (routers || []).map((router, index) => ({
          id: router.id || `router${index + 1}`,
          name: router.name || (index === 0 ? 'core' : `router-${index + 1}`),
          parent_router_id: router.parent_router_id || '',
          ssh_enabled: Boolean(router.ssh_enabled),
          username: router.username || 'admin',
          password: router.password || 'strato'
        }));
        if (!items.length) {
          return defaultRouters();
        }
        const validIds = new Set(items.map((router) => router.id));
        const seen = new Set();
        items.forEach((router, index) => {
          if (seen.has(router.id)) {
            router.id = `router${index + 1}_${Math.random().toString(16).slice(2, 6)}`;
          }
          seen.add(router.id);
        });
        items.forEach((router, index) => {
          if (index === 0) {
            router.parent_router_id = '';
            return;
          }
          if (!router.parent_router_id || router.parent_router_id === router.id || !validIds.has(router.parent_router_id)) {
            router.parent_router_id = items[0].id;
          }
        });
        return items;
      }

      function routerTemplate(router, index) {
        const isRoot = index === 0;
        const children = model.routers.filter((item) => item.parent_router_id === router.id).length;
        const attachedNetworks = model.networks.filter((network) => (network.router_ids || []).includes(router.id)).length;
        const interfaceEntries = routerInterfaceEntries(router, model.routers, model.networks);
        return `
          <div class="router-card ${isRoot ? 'root' : ''}" data-router="${index}">
            <div class="network-head">
              <h3>${escapeHtml(router.name || router.id)}</h3>
              <div class="toolbar">
                <button class="secondary" data-action="add-child-router" data-router-index="${index}">Add child router</button>
                <button class="danger" data-action="delete-router" data-router-index="${index}" ${isRoot ? 'disabled' : ''}>Delete router</button>
              </div>
            </div>
            <div class="row">
              <div class="span-3">
                <label>Name</label>
                <input data-field="router.name" value="${escapeHtml(router.name)}">
              </div>
              <div class="span-3">
                <label>Parent router</label>
                <select data-field="router.parent_router_id">${routerParentOptions(router.parent_router_id, router.id)}</select>
              </div>
              <div class="span-2">
                <label>SSH user</label>
                <input data-field="router.username" value="${escapeHtml(router.username || 'admin')}">
              </div>
              <div class="span-2">
                <label>SSH password</label>
                <input data-field="router.password" value="${escapeHtml(router.password || 'strato')}">
              </div>
              <div class="span-2">
                <label>SSH</label>
                <label class="checkbox-line" style="margin: 8px 0 0">
                  <input data-field="router.ssh_enabled" type="checkbox" ${router.ssh_enabled ? 'checked' : ''}>
                  <span>Enable</span>
                </label>
              </div>
              <div class="span-12">
                <div class="toolbar">
                  <span class="pill">${attachedNetworks} attached</span>
                  <span class="pill">${children} child router${children === 1 ? '' : 's'}</span>
                </div>
              </div>
              <div class="span-12">
                <label>Interfaces</label>
                <div class="interface-list">
                  ${interfaceEntries.length ? interfaceEntries.map((item) => `
                    <span class="interface-pill">
                      <strong>${escapeHtml(item.label)}</strong>
                      <code>${escapeHtml(item.ip)}</code>
                    </span>
                  `).join('') : '<span class="muted">No interfaces assigned yet.</span>'}
                </div>
              </div>
            </div>
          </div>
        `;
      }

      function routerParentOptions(selected, currentId) {
        const options = [`<option value="">Root router</option>`];
        for (const router of model.routers) {
          if (router.id === currentId) continue;
          options.push(`<option value="${escapeHtml(router.id)}" ${router.id === selected ? 'selected' : ''}>${escapeHtml(router.name || router.id)}</option>`);
        }
        return options.join('');
      }

      function routerSelectOptions(selected, allowedIds = null) {
        return model.routers
          .filter((router) => !allowedIds || allowedIds.includes(router.id))
          .map((router) => {
            const network = model.networks.find((item) => (item.router_ids || []).includes(router.id));
            const ip = network ? networkRouterIps(network, network.router_ids || [router.id])[router.id] : '';
            const label = `${router.name || router.id}${ip ? ` — ${ip}` : ''}`;
            return `<option value="${escapeHtml(router.id)}" ${router.id === selected ? 'selected' : ''}>${escapeHtml(label)}</option>`;
          })
          .join('');
      }

      function routerAttachmentOptions(network) {
        const ipMap = networkRouterIps(network, network.router_ids || [network.default_router_id || model.routers[0]?.id || '']);
        return model.routers.map((router) => {
          const checked = (network.router_ids || []).includes(router.id) ? 'checked' : '';
          const ip = ipMap[router.id] ? ` <span class="inline-ip">IP <code>${escapeHtml(ipMap[router.id])}</code></span>` : '';
          return `
            <label class="checkbox-line">
              <input type="checkbox" data-network-router="${escapeHtml(router.id)}" ${checked}>
              <span>${escapeHtml(router.name || router.id)}${ip}</span>
            </label>
          `;
        }).join('');
      }

      function networkTemplate(network, index) {
        const ipMap = networkRouterIps(network, network.router_ids || [network.default_router_id || model.routers[0]?.id || '']);
        const gatewayIp = ipMap[network.default_router_id || network.router_ids?.[0] || ''] || '';
        return `
          <div class="network" data-network="${index}">
            <div class="network-banner">
              <span class="label">Network ${index + 1}</span>
              <span class="meta"><strong>${escapeHtml(network.name || `Network ${index + 1}`)}</strong> ${escapeHtml(network.cidr)}${gatewayIp ? ` · GW ${escapeHtml(gatewayIp)}` : ''}</span>
            </div>
            <div class="network-head">
              <h3>${escapeHtml(network.name || `Network ${index + 1}`)}</h3>
              <div class="toolbar">
                <button class="secondary" data-action="duplicate-network" data-network-index="${index}">Copy</button>
                <button class="secondary" data-action="delete-network" data-network-index="${index}">Delete network</button>
              </div>
            </div>
            <div class="row">
              <div class="span-3">
                <label>Name</label>
                <input data-field="network.name" value="${escapeHtml(network.name)}">
              </div>
              <div class="span-3">
                <label>CIDR</label>
                <input data-field="network.cidr" value="${escapeHtml(network.cidr)}">
              </div>
              <div class="span-3">
                <label>Hosts</label>
                <input data-field="network.hostCount" type="number" min="1" max="48" value="${network.hosts.length}">
              </div>
              <div class="span-3">
                <label>Internet</label>
                <div class="checkbox-line">
                  <input data-field="network.internet" type="checkbox" ${network.internet ? 'checked' : ''}>
                  <span>Allow egress</span>
                </div>
              </div>
              <div class="span-12">
                <label>Attached routers</label>
                <div class="toolbar">
                  ${routerAttachmentOptions(network)}
                </div>
                <p class="muted" style="margin: 6px 0 0">Attach one or more routers. The default gateway router is the one hosts use for outbound traffic.</p>
              </div>
              <div class="span-6">
                <label>Default gateway router</label>
                <select data-field="network.default_router_id">${routerSelectOptions(network.default_router_id || network.router_ids?.[0], network.router_ids || [])}</select>
              </div>
            </div>
            <div class="toolbar" style="margin: 10px 0">
              <button class="fed" data-action="apply-host-count" data-network-index="${index}" title="Resize this network to the host count above">Apply hosts</button>
              <button class="secondary" data-action="add-host" data-network-index="${index}">Add host</button>
            </div>
            <div class="network-body">
              <div class="host-list">
                ${network.hosts.map((host, hostIndex) => hostTemplate(host, index, hostIndex)).join('')}
              </div>
            </div>
          </div>
        `;
      }

      function profChecks(registry, field, selected, scope) {
        const sel = new Set(selected || []);
        return Object.entries(registry)
          .filter(([, info]) => !scope || info.scope === scope)
          .map(([id, info]) =>
            `<label class="checkbox-line"><input data-field="${field}" type="checkbox" value="${id}" ${sel.has(id) ? 'checked' : ''}> ${escapeHtml(info.label)}</label>`
          ).join('');
      }

      function checkedValues(root, field) {
        return Array.from(root.querySelectorAll(`[data-field="${field}"]:checked`)).map((el) => el.value);
      }

      function collectConnections(root) {
        // Read the connection editor rows into unified [{id,target,interval}] list.
        const results = [];
        root.querySelectorAll('[data-connection-row]').forEach((row) => {
          const raw = valueOf(row, 'profile.connection_type');
          if (!raw) return;
          const { id, target } = parseConnOption(raw);
          results.push({
            id,
            target,
            interval: valueOf(row, 'profile.connection_interval'),
          });
        });
        return results;
      }

      function allHostNames() {
        const names = [];
        (model?.networks || []).forEach((net) => (net.hosts || []).forEach((host) => names.push(host.name)));
        return names;
      }

      // Encode a connection option as "type" (external) or "type|target" (internal).
      function connOption(id, target) {
        return target ? `${id}|${target}` : id;
      }

      function parseConnOption(raw) {
        const [id, target = ''] = String(raw || '').split('|');
        return { id, target };
      }

      function serviceRoleHosts() {
        // role -> [hostname...] for every device currently running that service,
        // so the connection dropdown only offers reachable service targets.
        const map = {};
        (model?.networks || []).forEach((net) => (net.hosts || []).forEach((host) => {
          (host.profile?.services || []).forEach((svc) => {
            (map[svc] = map[svc] || []).push(host.name);
          });
        }));
        return map;
      }

      function connOptionList() {
        // A single combined dropdown list: every external connection loaded from
        // connections.json, plus one entry per internal connection for each
        // currently-running target service device.
        const hosts = allHostNames();
        const byRole = serviceRoleHosts();
        const opts = [];
        Object.entries(CONNECTION_TYPES).forEach(([id, info]) => {
          if (info.scope === 'external') {
            opts.push({ value: connOption(id, ''), label: info.label, id, target: '' });
          } else {
            const targets = byRole[info.target_role]?.length ? byRole[info.target_role] : hosts;
            const base = (info.label || id).replace(/\s*\(internal\)\s*$/, '');
            (targets.length ? targets : [hosts[0] || '']).forEach((t) => {
              opts.push({ value: connOption(id, t), label: `${base} → ${t}`, id, target: t });
            });
          }
        });
        return opts;
      }

      function connOptionHtml(selectedRaw) {
        const selected = connOptionList().find((o) => o.value === selectedRaw);
        const withSelection = selected ? [selected] : [];
        const list = connOptionList();
        const opts = list.map((o) => {
          const isSel = o.value === selectedRaw || (!selected && !selectedRaw && false);
          return `<option value="${escapeHtml(o.value)}" ${(selected && selected.value === o.value) || (!selectedRaw && o.value === '') ? 'selected' : ''}>${escapeHtml(o.label)}</option>`;
        }).join('');
        return `${selectedRaw ? '' : ''}${opts}`;
      }

      function connectionEditor(profile, networkIndex, hostIndex) {
        const conns = profile.connections || [];
        const rows = conns.map((c, i) => {
          const info = CONNECTION_TYPES[c.id] || { label: c.id, interval: '*' };
          const isInternal = info.scope === 'internal';
          const selectedRaw = connOption(c.id, isInternal ? (c.target || '') : '');
          return `<div class="combo-row" data-connection-row="${i}">
              <select data-field="profile.connection_type" data-conn-index="${i}">${connOptionHtml(selectedRaw)}</select>
              <input data-field="profile.connection_interval" data-conn-index="${i}" placeholder="${escapeHtml(info.interval || '* * * * *')}" value="${escapeHtml(c.interval || '')}">
              <button class="danger" data-action="remove-connection" data-network-index="${networkIndex}" data-host-index="${hostIndex}" data-conn-index="${i}">Remove</button>
            </div>`;
        }).join('');
        return `
          <div class="conn-editor fed-field">
            <div class="combo-row" style="justify-content:space-between;margin-bottom:4px">
              <label style="margin:0">Connections</label>
              <button class="fed secondary" data-action="refresh-connections" data-network-index="${networkIndex}" data-host-index="${hostIndex}" title="Rebuild connection targets from the current service devices">Refresh</button>
            </div>
            ${rows || '<p class="muted" style="margin:2px 0 8px">No connections.</p>'}
            <div class="combo-row">
              <select data-field="profile.addconn_type">${connOptionHtml('')}</select>
              <input data-field="profile.addconn_interval" placeholder="*/5 * * * *">
              <button class="fed" data-action="add-connection" data-network-index="${networkIndex}" data-host-index="${hostIndex}">Add</button>
            </div>
            <p class="muted" style="font-size:12px">Pick a running service or external connection, set how often (cron), then Add.</p>
          </div>`;
      }

      function hostTemplate(host, networkIndex, hostIndex) {
        const network = model.networks[networkIndex];
        const hostIp = network ? networkHostIp(network.cidr, hostIndex + 1) : '';
        const profile = Object.assign({ slips_variant: 'none', attacker_pivot: false, services: [], connections: [] }, host.profile || {});
        return `
          <div class="host" data-host="${hostIndex}">
            <div class="host-head">
              <h4>${escapeHtml(host.name || `host-${hostIndex + 1}`)}</h4>
              <span class="inline-ip">IP <code>${escapeHtml(hostIp)}</code></span>
            </div>
            <div class="row">
              <div class="span-3">
                <label>Host name</label>
                <input data-field="host.name" value="${escapeHtml(host.name)}">
              </div>
              <div class="span-3">
                <label>Type</label>
                <select data-field="host.type">${roleOptions(host.type)}</select>
              </div>
              <div class="span-2">
                <label>SSH user</label>
                <input data-field="host.username" value="${escapeHtml(host.username || (profile.slips_variant !== 'none' ? 'admin' : 'admin'))}">
              </div>
              <div class="span-2">
                <label>SSH password</label>
                <input data-field="host.password" value="${escapeHtml(host.password || (profile.slips_variant !== 'none' ? 'G9!tR4#vX7@cM2$kP8n' : 'admin'))}">
                <button class="fed secondary" style="width:100%;margin-top:4px" data-action="randomize-password" data-network-index="${networkIndex}" data-host-index="${hostIndex}" title="Generate a strong random password">Random</button>
              </div>
              <div class="span-2 fed-field">
                <label>Repeats</label>
                <input data-field="host.repeats" type="number" min="1" max="50" value="${host.repeats || 1}">
              </div>
              <div class="span-12">
                <label class="checkbox-line" style="margin: 0">
                  <input data-field="host.ssh_enabled" type="checkbox" ${host.ssh_enabled ? 'checked' : ''}>
                  <span>Enable SSH on this host</span>
                </label>
              </div>
              <div class="span-12 profile-box fed-box">
                <h5>Machine profile (federation)</h5>
                <div class="row">
                  <div class="span-4 fed-field">
                    <label>SLIPS variant</label>
                    <select data-field="profile.slips_variant">${Object.keys(SLIPS_PROFILES).map((v) => `<option value="${v}" ${v === profile.slips_variant ? 'selected' : ''}>${SLIPS_PROFILES[v].label}</option>`).join('')}</select>
                  </div>
                  <div class="span-4 fed-field">
                    <label class="checkbox-line" style="margin:0"><input data-field="profile.attacker_pivot" type="checkbox" ${profile.attacker_pivot ? 'checked' : ''}> Attacker pivot (max 1)</label>
                  </div>
                </div>
                <div class="row">
                  <div class="span-6 fed-field"><label>Services</label>${profChecks(SERVICES, 'profile.services', profile.services)}</div>
                  <div class="span-6 fed-field">${connectionEditor(profile, networkIndex, hostIndex)}</div>
                </div>
              </div>
              <div class="span-12 toolbar">
                <button class="danger" data-action="remove-host" data-network-index="${networkIndex}" data-host-index="${hostIndex}">Remove</button>
                <span class="muted">${escapeHtml(host.data_prompt || '')}</span>
              </div>
            </div>
          </div>
        `;
      }

      function buildRouterDepthMap(routers) {
        const byId = new Map(routers.map((router) => [router.id, router]));
        const depthMap = new Map();
        const visiting = new Set();
        function depth(routerId) {
          if (depthMap.has(routerId)) return depthMap.get(routerId);
          if (visiting.has(routerId)) return 0;
          visiting.add(routerId);
          const router = byId.get(routerId);
          let value = 0;
          if (router && router.parent_router_id && router.parent_router_id !== router.id && byId.has(router.parent_router_id)) {
            value = depth(router.parent_router_id) + 1;
          }
          visiting.delete(routerId);
          depthMap.set(routerId, value);
          return value;
        }
        routers.forEach((router) => depth(router.id));
        return depthMap;
      }

      function subnetPrefix(cidr) {
        return String(cidr || '').split('/')[0].replace(/\.\d+$/, '');
      }

      function networkHostIp(cidr, hostIndex) {
        return `${subnetPrefix(cidr)}.${10 + hostIndex}`;
      }

      function networkRouterIps(network, routerIds) {
        const assigned = Array.from(new Set(routerIds || []));
        const ipMap = {};
        assigned.forEach((routerId, offset) => {
          const hostOctet = offset === 0 ? 254 : Math.max(240, 254 - offset);
          ipMap[routerId] = `${subnetPrefix(network.cidr)}.${hostOctet}`;
        });
        return ipMap;
      }

      function buildRouterMaps(routers, networks) {
        const byId = new Map(routers.map((router) => [router.id, router]));
        const children = new Map(routers.map((router) => [router.id, []]));
        routers.forEach((router) => {
          if (router.parent_router_id && children.has(router.parent_router_id)) {
            children.get(router.parent_router_id).push(router.id);
          }
        });
        return { byId, children };
      }

      function buildTransitLinks(routers, childrenMap) {
        const links = [];
        const root = routers[0]?.id || '';
        let transitIndex = 1;
        function walk(parentId) {
          const children = childrenMap.get(parentId) || [];
          children.forEach((childId) => {
            const parentIp = `10.250.${transitIndex}.2`;
            const childIp = `10.250.${transitIndex}.3`;
            links.push({ parentId, childId, parentIp, childIp });
            transitIndex += 1;
            walk(childId);
          });
        }
        if (root) walk(root);
        return links;
      }

      function routerInterfaceEntries(router, routers, networks) {
        const { byId, children } = buildRouterMaps(routers, networks);
        const entries = [];
        networks.forEach((network) => {
          if (!(network.router_ids || []).includes(router.id)) return;
          const ip = networkRouterIps(network, network.router_ids || [network.default_router_id || router.id])[router.id];
          if (ip) {
            entries.push({
              kind: 'network',
              label: `${network.name}${network.default_router_id === router.id ? ' (gw)' : ''}`,
              ip
            });
          }
        });
        const transitLinks = buildTransitLinks(routers, children).filter((link) => link.parentId === router.id || link.childId === router.id);
        transitLinks.forEach((link) => {
          const otherId = link.parentId === router.id ? link.childId : link.parentId;
          const otherName = byId.get(otherId)?.name || otherId;
          entries.push({
            kind: 'transit',
            label: `transit ${link.parentId === router.id ? 'to' : 'from'} ${otherName}`,
            ip: link.parentId === router.id ? link.parentIp : link.childIp
          });
        });
        return entries;
      }

      function topologyGraphLayout(routers, networks, visual = null, width = 900, height = 560) {
        const routerPositions = {};
        const networkPositions = {};
        const routerY = 115;
        const networkY = 385;
        const routerSpan = width - 120;
        const networkSpan = width - 120;
        const orderedRouters = routers.slice();
        orderedRouters.forEach((router, index) => {
          const saved = visual?.routers?.[router.id];
          const x = clamp(saved?.x ?? (orderedRouters.length === 1 ? width / 2 : 60 + (routerSpan * index / (orderedRouters.length - 1))), 60, width - 60);
          const y = clamp(saved?.y ?? routerY, 70, 220);
          routerPositions[router.id] = { ...router, x, y, order: index };
        });

        networks.forEach((network, index) => {
          const saved = visual?.networks?.[network.id];
          const x = clamp(saved?.x ?? (networks.length === 1 ? width / 2 : 60 + (networkSpan * index / (networks.length - 1))), 60, width - 60);
          const y = clamp(saved?.y ?? networkY, 300, height - 60);
          networkPositions[network.id] = { ...network, x, y };
        });

        const maxY = Math.max(
          ...Object.values(routerPositions).map((item) => item.y || 0),
          ...Object.values(networkPositions).map((item) => item.y || 0),
          height
        );
        const canvasHeight = Math.max(height, maxY + 110);
        return { routerPositions, networkPositions, canvasHeight };
      }

      function firewallGraphTemplate() {
        const routers = model.routers || [];
        const networks = model.networks || [];
        const allowed = new Set(model.router.firewall.allowed || []);
        const { routerPositions, networkPositions, canvasHeight } = topologyGraphLayout(routers, networks, model.visual);
        const parts = [];

        for (const router of routers) {
          const pos = routerPositions[router.id];
          if (!pos) continue;
          const parent = router.parent_router_id ? routerPositions[router.parent_router_id] : null;
          if (parent) {
            parts.push(`
              <line
                class="router-link"
                x1="${parent.x.toFixed(1)}"
                y1="${(parent.y + 24).toFixed(1)}"
                x2="${pos.x.toFixed(1)}"
                y2="${(pos.y - 24).toFixed(1)}"
              ></line>
            `);
          }
        }

        for (const network of networks) {
          const networkPos = networkPositions[network.id];
          if (!networkPos) continue;
          const attached = Array.from(new Set(network.router_ids || [network.default_router_id || ''])).filter(Boolean);
          attached.forEach((routerId) => {
            const routerPos = routerPositions[routerId];
            if (!routerPos) return;
            const isDefault = routerId === network.default_router_id;
            parts.push(`
              <line
                class="network-link ${isDefault ? 'default' : 'attached'}"
                x1="${routerPos.x.toFixed(1)}"
                y1="${(routerPos.y + 24).toFixed(1)}"
                x2="${networkPos.x.toFixed(1)}"
                y2="${(networkPos.y - 28).toFixed(1)}"
              ></line>
            `);
          });
        }

        for (const [sourceIndex, source] of networks.entries()) {
          for (const [targetIndex, target] of networks.entries()) {
            if (source.id === target.id) continue;
            const sourcePos = networkPositions[source.id];
            const targetPos = networkPositions[target.id];
            if (!sourcePos || !targetPos) continue;
            const key = `${source.id}->${target.id}`;
            const dx = targetPos.x - sourcePos.x;
            const dy = targetPos.y - sourcePos.y;
            const midX = (sourcePos.x + targetPos.x) / 2;
            const midY = (sourcePos.y + targetPos.y) / 2;
            const length = Math.max(Math.hypot(dx, dy), 1);
            const pairGap = 34 + (Math.abs(sourceIndex - targetIndex) * 10);
            const offset = Math.min(140, pairGap + (length * 0.12));
            const perpX = (-dy / length) * offset;
            const perpY = (dx / length) * offset;
            const cx = midX + perpX;
            const cy = midY + perpY;
            const isAllowed = allowed.has(key);
            parts.push(`
              <g>
                <path
                  class="graph-edge ${isAllowed ? 'allowed' : 'blocked'}"
                  data-action="toggle-firewall"
                  data-firewall="${key}"
                  d="M ${sourcePos.x.toFixed(1)} ${sourcePos.y.toFixed(1)} Q ${cx.toFixed(1)} ${cy.toFixed(1)} ${targetPos.x.toFixed(1)} ${targetPos.y.toFixed(1)}"
                  marker-end="url(#fwArrow)"
                  aria-label="${escapeHtml(source.name)} to ${escapeHtml(target.name)}"
                >
                  <title>${escapeHtml(source.name)} -> ${escapeHtml(target.name)}${isAllowed ? ' allowed' : ' blocked'}</title>
                </path>
                <text
                  class="graph-edge-label ${isAllowed ? 'allowed' : 'blocked'}"
                  x="${cx.toFixed(1)}"
                  y="${(cy - 8).toFixed(1)}"
                >${escapeHtml(`${source.name} → ${target.name}`)}</text>
              </g>
            `);
          }
        }

        const routerParts = routers.map((router) => {
          const pos = routerPositions[router.id];
          if (!pos) return '';
          const children = routers.filter((item) => item.parent_router_id === router.id).length;
          const attachedNetworks = networks.filter((network) => (network.router_ids || []).includes(router.id)).length;
          const interfaceEntries = routerInterfaceEntries(router, routers, networks);
          const networkInterfaces = interfaceEntries.filter((item) => item.kind === 'network');
          const transitInterfaces = interfaceEntries.filter((item) => item.kind === 'transit');
          const networkText = networkInterfaces.length ? networkInterfaces.map((item) => `${item.label}: ${item.ip}`).join(' · ') : 'No network interfaces';
          const transitText = transitInterfaces.length ? transitInterfaces.map((item) => `${item.label}: ${item.ip}`).join(' · ') : '';
          return `
            <g class="graph-node router-node" data-drag-kind="router" data-node-id="${escapeHtml(router.id)}" transform="translate(${pos.x.toFixed(1)} ${pos.y.toFixed(1)})">
              <rect x="-62" y="-36" width="124" height="82" rx="10"></rect>
              <text y="-13">${escapeHtml(router.name || router.id)}</text>
              <text class="subtext" y="5">${escapeHtml(networkText)}</text>
              ${transitText ? `<text class="subtext" y="21">${escapeHtml(transitText)}</text>` : ''}
            </g>
          `;
        }).join('');

        const networkParts = networks.map((network) => {
          const pos = networkPositions[network.id];
          if (!pos) return '';
          const attached = Array.from(new Set(network.router_ids || [network.default_router_id || ''])).filter(Boolean);
          const routersText = attached.map((routerId) => (routerPositions[routerId]?.name || routerId)).join(' · ');
          const labels = `${network.hosts.length} host${network.hosts.length === 1 ? '' : 's'}`;
          return `
            <g class="graph-node network-node" data-drag-kind="network" data-node-id="${escapeHtml(network.id)}" transform="translate(${pos.x.toFixed(1)} ${pos.y.toFixed(1)})">
              <circle r="28"></circle>
              <text y="-2">${escapeHtml(network.name)}</text>
              <text class="subtext" y="14">${escapeHtml(labels)}</text>
              <title>${escapeHtml(network.name)}${routersText ? ` via ${routersText}` : ''}</title>
            </g>
          `;
        }).join('');

        const statusText = `${routers.length} router${routers.length === 1 ? '' : 's'}, ${networks.length} network${networks.length === 1 ? '' : 's'}`;
        return `
          <svg class="graph-canvas" viewBox="0 0 900 ${canvasHeight}" preserveAspectRatio="xMidYMid meet" role="img" aria-label="Network and router topology graph">
            <defs>
              <marker id="fwArrow" markerWidth="8" markerHeight="8" refX="7" refY="4" orient="auto" markerUnits="strokeWidth">
                <path d="M0,0 L8,4 L0,8 z" fill="#1167b1"></path>
              </marker>
            </defs>
            <text x="20" y="28" fill="#5d6978" font-size="13">${escapeHtml(statusText)}</text>
            <text x="20" y="48" fill="#5d6978" font-size="12">Blue lines connect routers and networks. Click network-to-network links to edit firewall rules.</text>
            ${parts.join('')}
            ${routerParts}
            ${networkParts}
          </svg>
        `;
      }

      function collect() {
        if (!model) resetModel();
        model.name = topologyName.value.trim() || 'Untitled topology';
        model.router = model.router || {};
        model.router.ssh_enabled = Boolean(routerSshEnabled.checked);
        model.router.username = routerUsername.value.trim() || 'admin';
        model.router.password = routerPassword.value || 'strato';
        model.infrastructure = model.infrastructure || {};
        model.infrastructure.hackerlab_network_id = hackerlabNetwork.value || model.networks[0]?.id || '';
        model.routers = model.routers || defaultRouters();
        document.querySelectorAll('[data-router]').forEach((routerEl) => {
          const router = model.routers[Number(routerEl.dataset.router)];
          if (!router) return;
          router.name = valueOf(routerEl, 'router.name') || router.name;
          router.parent_router_id = valueOf(routerEl, 'router.parent_router_id');
          router.username = valueOf(routerEl, 'router.username') || 'admin';
          router.password = valueOf(routerEl, 'router.password') || 'strato';
          router.ssh_enabled = checkedOf(routerEl, 'router.ssh_enabled');
        });
        document.querySelectorAll('[data-network]').forEach((networkEl) => {
          const network = model.networks[Number(networkEl.dataset.network)];
          network.name = valueOf(networkEl, 'network.name') || network.name;
          network.cidr = valueOf(networkEl, 'network.cidr') || network.cidr;
          network.internet = checkedOf(networkEl, 'network.internet');
          network.default_router_id = valueOf(networkEl, 'network.default_router_id') || model.routers[0]?.id || '';
          const attached = Array.from(networkEl.querySelectorAll('[data-network-router]:checked')).map((el) => el.dataset.networkRouter);
          if (!attached.includes(network.default_router_id)) {
            attached.unshift(network.default_router_id);
          }
          network.router_ids = Array.from(new Set(attached.length ? attached : [network.default_router_id]));
          network.router_id = network.default_router_id;
          network.hosts = network.hosts.map((host, hostIndex) => {
            const hostEl = networkEl.querySelector(`[data-host="${hostIndex}"]`);
            if (!hostEl) return host;
              return {
                ...host,
                name: valueOf(hostEl, 'host.name') || host.name,
                type: valueOf(hostEl, 'host.type') || host.type,
                username: valueOf(hostEl, 'host.username') || 'admin',
                password: valueOf(hostEl, 'host.password') || 'admin',
                ssh_enabled: checkedOf(hostEl, 'host.ssh_enabled'),
                generate_data: checkedOf(hostEl, 'host.generate_data'),
                data_prompt: valueOf(hostEl, 'host.data_prompt'),
                data_content: valueOf(hostEl, 'host.data_content'),
                run_web: checkedOf(hostEl, 'host.run_web'),
                repeats: Math.max(1, Number(valueOf(hostEl, 'host.repeats')) || 1),
                profile: {
                  slips_variant: valueOf(hostEl, 'profile.slips_variant') || 'none',
                  attacker_pivot: checkedOf(hostEl, 'profile.attacker_pivot'),
                  services: checkedValues(hostEl, 'profile.services'),
                  connections: collectConnections(hostEl),
                },
              };
            });
        });
        model.router.firewall = model.router.firewall || {};
        model.router.firewall.allowed = model.router.firewall.allowed || [];
        selectedJsonEl.value = JSON.stringify(model, null, 2);
        return model;
      }

      function valueOf(root, name) {
        const el = root.querySelector(`[data-field="${name}"]`);
        return el ? el.value.trim() : '';
      }

      function checkedOf(root, name) {
        const el = root.querySelector(`[data-field="${name}"]`);
        return Boolean(el && el.checked);
      }

      function escapeHtml(value) {
        return String(value || '').replace(/[&<>"']/g, (ch) => ({
          '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#039;'
        })[ch]);
      }

      function randomPassword(length = 20) {
        // Strong, copy-safe SSH password. Ambiguous glyphs (I/l/1/O/0) and shell/
        // cron/compose-hostile characters ($ ` " ' # ! : \ space &) are excluded so
        // the value survives chpasswd, crontab lines, and compose parsing unchanged.
        const alphabet = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnpqrstuvwxyz23456789@_-.%';
        const bytes = new Uint32Array(length);
        if (window.crypto && window.crypto.getRandomValues) {
          window.crypto.getRandomValues(bytes);
        } else {
          for (let i = 0; i < length; i++) bytes[i] = Math.floor(Math.random() * 0xffffffff);
        }
        let out = '';
        for (let i = 0; i < length; i++) out += alphabet[bytes[i] % alphabet.length];
        return out;
      }

      function genericHost(name, networkIndex, seq) {
        // Plain normal-user device used when resizing host lists / applying the
        // Networks x Default-hosts preset. Carries an empty federation profile so
        // the node renders as a plain base image until the user composes it.
        return {
          id: `h${(networkIndex ?? 0) + 1}_${seq}_${Math.random().toString(36).slice(2, 6)}`,
          name, type: 'normal-user', image: 'ubuntu:24.04',
          ssh_enabled: false, username: 'student', password: 'strato',
          generate_data: false, data_prompt: '', data_content: '', repeats: 1,
          profile: { slips_variant: 'none', attacker_pivot: false, services: [], connections: [] }
        };
      }

      function clamp(value, min, max) {
        return Math.min(max, Math.max(min, value));
      }

      function svgPointFromEvent(svg, event) {
        const point = svg.createSVGPoint();
        point.x = event.clientX;
        point.y = event.clientY;
        return point.matrixTransform(svg.getScreenCTM().inverse());
      }

      function saveGraphPosition(kind, id, x, y) {
        model.visual = normalizeVisual(model.visual);
        const bucket = kind === 'router' ? model.visual.routers : model.visual.networks;
        bucket[id] = { x, y };
      }

      function setStatus(message) {
        statusEl.textContent = message || '';
      }

      async function api(path, options = {}) {
        const res = await fetch(path, {
          ...options,
          headers: { 'Content-Type': 'application/json', ...(options.headers || {}) }
        });
        const text = await res.text();
        let data = {};
        try { data = text ? JSON.parse(text) : {}; } catch { data = { error: text }; }
        if (!res.ok) throw new Error(data.error || text || `Request failed with ${res.status}`);
        return data;
      }

      async function waitForJob(jobId, progressMessage) {
        while (true) {
          const job = (await api(`api/jobs/${encodeURIComponent(jobId)}`)).job;
          if (job.status === 'completed') return job.result || {};
          if (job.status === 'failed') throw new Error(job.error || 'Background job failed');
          setStatus(progressMessage);
          await new Promise((resolve) => setTimeout(resolve, 1000));
        }
      }

      async function refreshSaved() {
        saved = (await api('api/topologies')).topologies || [];
        savedEl.innerHTML = saved.length ? saved.map((item) => `
          <div class="saved-item">
            <h3>
              <span>${escapeHtml(item.name)}</span>
              <span class="pill ${busyTopologyId === item.id ? 'busy' : (item.running ? 'ok' : '')}">${busyTopologyId === item.id ? `${busyTopologyAction}...` : (item.running ? 'running' : 'stopped')}</span>
            </h3>
            <p>${item.networks} network(s), ${item.hosts} host(s)</p>
            <div class="toolbar">
              <button class="secondary" data-action="load-topology" data-id="${item.id}" ${busyTopologyId ? 'disabled' : ''}>Open</button>
              <button data-action="start-topology" data-id="${item.id}" ${busyTopologyId ? 'disabled' : ''}>${busyTopologyId === item.id && busyTopologyAction === 'Starting topology' ? 'Starting...' : 'Start'}</button>
              <button class="secondary" data-action="stop-topology" data-id="${item.id}" ${busyTopologyId ? 'disabled' : ''}>${busyTopologyId === item.id && busyTopologyAction === 'Stopping topology' ? 'Stopping...' : 'Stop'}</button>
              <button class="danger" data-action="delete-topology" data-id="${item.id}">Delete</button>
            </div>
          </div>
        `).join('') : '<p class="muted">No saved topologies yet.</p>';
      }

      async function saveTopology() {
        setStatus('Saving topology...');
        const payload = collect();
        const result = await api('api/topologies', { method: 'POST', body: JSON.stringify(payload) });
        selectedId = result.topology.id;
        model = result.topology;
        setStatus('Topology saved.');
        render();
        await refreshSaved();
      }

      async function loadTopology(id) {
        const result = await api(`api/topologies/${encodeURIComponent(id)}`);
        selectedId = result.topology.id;
        model = result.topology;
        // Legacy migration: the sensor webpage used to be the host-level
        // run_web flag; it now lives in the services tickbox ('apache').
        (model.networks || []).forEach((net) => (net.hosts || []).forEach((host) => {
          host.profile = host.profile || {};
          host.profile.services = host.profile.services || [];
          if (host.run_web && !host.profile.services.includes('apache'))
            host.profile.services.push('apache');
        }));
        setStatus(`Loaded ${model.name}.`);
        render();
      }

      async function deleteTopology(id) {
        const item = saved.find((s) => s.id === id);
        if (!window.confirm(`Delete topology "${item ? item.name : id}"? This removes the saved topology (and stops it if running).`)) return;
        setStatus(`Deleting ${item ? item.name : id}...`);
        try {
          await api(`api/topologies/${encodeURIComponent(id)}`, { method: 'DELETE' });
          setStatus('Topology deleted.');
        } finally {
          if (selectedId === id) {
            selectedId = null;
            resetModel();
          }
          await refreshSaved();
        }
      }

      async function startTopology(id) {
        if (busyTopologyId) return;
        busyTopologyId = id;
        busyTopologyAction = 'Starting topology';
        setStatus('Starting topology. The first run may build the Ubuntu base image.');
        await refreshSaved();
        try {
          const job = await api(`api/topologies/${encodeURIComponent(id)}/start`, { method: 'POST', body: '{}' });
          await waitForJob(job.job_id, 'Starting topology. The first run may build the Ubuntu base image.');
          setStatus('Topology started. It is now running.');
        } finally {
          busyTopologyId = '';
          busyTopologyAction = '';
          await refreshSaved();
        }
      }

      async function buildImages() {
        const btn = document.getElementById('buildImages');
        if (!btn) return;
        btn.disabled = true;
        setStatus('Building federation_network-* images (this can take a while)...');
        try {
          const job = await api('api/images/build', { method: 'POST', body: '{}' });
          await waitForJob(job.job_id, 'Building federation_network-* images...');
          setStatus('Images built. Check the API /api/images for status.');
        } catch (error) {
          setStatus(`Build images error: ${error.message}`);
        } finally {
          btn.disabled = false;
        }
      }

      async function stopTopology(id) {
        if (busyTopologyId) return;
        busyTopologyId = id;
        busyTopologyAction = 'Stopping topology';
        setStatus('Stopping topology...');
        await refreshSaved();
        try {
          const job = await api(`api/topologies/${encodeURIComponent(id)}/stop`, { method: 'POST', body: '{}' });
          await waitForJob(job.job_id, 'Stopping topology...');
          setStatus('Topology stopped. It is no longer running.');
        } finally {
          busyTopologyId = '';
          busyTopologyAction = '';
          await refreshSaved();
        }
      }

      firewallGraphEl.addEventListener('pointerdown', (event) => {
        const node = event.target.closest?.('[data-drag-kind][data-node-id]');
        if (!node || !model) return;
        const svg = firewallGraphEl.querySelector('svg');
        if (!svg) return;
        event.preventDefault();
        const kind = node.dataset.dragKind;
        const id = node.dataset.nodeId;
        const pos = svgPointFromEvent(svg, event);
        const current = kind === 'router' ? model.visual?.routers?.[id] : model.visual?.networks?.[id];
        dragState = {
          kind,
          id,
          offsetX: pos.x - (current?.x ?? pos.x),
          offsetY: pos.y - (current?.y ?? pos.y)
        };
        svg.setPointerCapture?.(event.pointerId);
      });

      document.addEventListener('pointermove', (event) => {
        if (!dragState || !model) return;
        const svg = firewallGraphEl.querySelector('svg');
        if (!svg) return;
        const pos = svgPointFromEvent(svg, event);
        const width = 900;
        const height = Number(svg.viewBox?.baseVal?.height) || 560;
        const x = clamp(pos.x - dragState.offsetX, 60, width - 60);
        const yMin = dragState.kind === 'router' ? 70 : 300;
        const yMax = dragState.kind === 'router' ? 220 : height - 60;
        const y = clamp(pos.y - dragState.offsetY, yMin, yMax);
        saveGraphPosition(dragState.kind, dragState.id, x, y);
        render();
      });

      document.addEventListener('pointerup', () => {
        dragState = null;
      });

      document.addEventListener('input', (event) => {
        if (!event.target.matches('input, select, textarea')) return;
        const field = event.target.dataset.field || '';
        // The connection "add" row holds a *prospective* connection that isn't in
        // the model until "Add" is clicked; re-rendering would wipe its selection.
        if (/^profile\.addconn_/.test(field)) { collect(); return; }
        // Free-text / number / textarea edits must NOT re-render: render() rebuilds
        // the whole card, dropping focus + caret mid-typing and resetting the field
        // from the model — which is why names, CIDR and the host-count box felt
        // impossible to edit. Structural controls (select / checkbox) still re-render.
        const inputType = (event.target.type || '').toLowerCase();
        const isFreeText = event.target.tagName === 'TEXTAREA' ||
          (event.target.tagName === 'INPUT' && ['text', 'number', 'url', 'email', 'password', 'search', 'tel'].includes(inputType));
        collect();
        if (isFreeText) return;
        if (
          event.target.closest('[data-network]') ||
          event.target.closest('[data-router]') ||
          event.target.matches('[data-network-router]') ||
          event.target.matches('[data-field="network.default_router_id"]') ||
          event.target.matches('[data-field="router.parent_router_id"]')
        ) {
          render();
        }
      });

      document.addEventListener('click', async (event) => {
        const action = event.target.dataset.action;
        try {
          const firewallEl = event.target.closest?.('[data-firewall]');
          if (event.target.id === 'saveTopology') return saveTopology();
          if (event.target.id === 'buildImages') return buildImages();
          if (event.target.id === 'newTopology') {
            selectedId = null;
            resetModel();
            return;
          }
          if (event.target.id === 'rebuildNetworks') {
            collect();
            if (!model.routers || !model.routers.length) model.routers = defaultRouters();
            const rootId = model.routers[0].id;
            const nNets = Math.max(0, Math.min(8, Number(networkCount.value) || 0));
            const nets = model.networks.slice(0, nNets);
            while (nets.length < nNets) {
              const n = nets.length;
              nets.push({ id: `network${n + 1}`, name: `Network ${n + 1}`, cidr: `10.77.${n + 1}.0/24`, internet: true, router_ids: [rootId], default_router_id: rootId, router_id: rootId, hosts: [genericHost(`Network ${n + 1}-1`, n, 1)] });
            }
            model.networks = nets;
            model.router = model.router || {};
            model.router.firewall = model.router.firewall || { allowed: [] };
            const validPairs = new Set(model.networks.flatMap((f) => model.networks.filter((t) => t.id !== f.id).map((t) => `${f.id}->${t.id}`)));
            model.router.firewall.allowed = (model.router.firewall.allowed || []).filter((p) => validPairs.has(p));
            model.infrastructure = model.infrastructure || {};
            model.infrastructure.hackerlab_network_id = model.networks.find((x) => x.id === model.infrastructure.hackerlab_network_id)?.id || model.networks[0]?.id || '';
            selectedId = null;
            render();
            return setStatus(`Applied: ${model.networks.length} network${model.networks.length === 1 ? '' : 's'} (set hosts per network on each card).`);
          }
          if (event.target.id === 'balancedPreset') {
            topologyName.value = 'Balanced three-zone lab';
            selectedId = null;
            resetModel();
            return;
          }
          if (event.target.id === 'enterprisePreset') {
            topologyName.value = 'Enterprise segmented lab';
            selectedId = null;
            resetModel();
            return;
          }
          if (event.target.id === 'hackerlabNetwork') {
            collect();
            return;
          }
          if (event.target.id === 'addRouter') {
            collect();
            const nextIndex = model.routers.length + 1;
            const parentId = model.routers[0]?.id || '';
            model.routers.push({
              id: `router${nextIndex}`,
              name: `router-${nextIndex}`,
              parent_router_id: parentId,
              ssh_enabled: false,
              username: 'admin',
              password: 'strato'
            });
            render();
            return;
          }
          if (action === 'apply-host-count') {
            collect();
            const i = Number(event.target.dataset.networkIndex);
            const networkEl = document.querySelector(`[data-network="${i}"]`);
            const count = Math.max(1, Math.min(48, Number(valueOf(networkEl, 'network.hostCount')) || 1));
            const current = model.networks[i].hosts;
            while (current.length < count) current.push(genericHost(`${model.networks[i].name}-${current.length + 1}`, i, current.length + 1));
            current.length = count;
            render();
            setStatus(`Applied ${count} host${count === 1 ? '' : 's'} to ${model.networks[i].name}.`);
          }
          if (action === 'add-host') {
            collect();
            const i = Number(event.target.dataset.networkIndex);
            const current = model.networks[i].hosts;
            current.push(genericHost(`${model.networks[i].name}-${current.length + 1}`, i, current.length + 1));
            render();
          }
          if (action === 'randomize-password') {
            collect();
            const i = Number(event.target.dataset.networkIndex);
            const host = model.networks[i]?.hosts[Number(event.target.dataset.hostIndex)];
            if (!host) return;
            host.password = randomPassword();
            render();
            return setStatus('Generated a new random SSH password.');
          }
          if (action === 'refresh-connections') {
            collect();
            const names = new Set(allHostNames());
            const byRole = serviceRoleHosts();
            let removed = 0;
            model.networks.forEach((net) => (net.hosts || []).forEach((h) => {
              const conns = h.profile?.connections;
              if (!conns) return;
              const kept = conns.filter((c) => {
                const info = CONNECTION_TYPES[c.id];
                if (info && info.scope === 'internal') {
                  if (c.target) return names.has(c.target);
                  return (byRole[info.target_role] || []).length > 0;
                }
                return true;
              });
              removed += conns.length - kept.length;
              h.profile.connections = kept;
            }));
            render();
            return setStatus(removed
              ? `Refreshed connections: removed ${removed} stale connection${removed === 1 ? '' : 's'} (target device no longer present).`
              : 'Connections refreshed: every target still exists.');
          }
          if (action === 'add-connection') {
            collect();
            const i = Number(event.target.dataset.networkIndex);
            const hostEl = event.target.closest('[data-host]');
            const hostIdx = Number(event.target.dataset.hostIndex);
            const host = model.networks[i].hosts[hostIdx];
            const id = valueOf(hostEl, 'profile.addconn_type');
            if (!id) return setStatus('Pick a connection type first.');
            host.profile = host.profile || {};
            host.profile.connections = host.profile.connections || [];
            host.profile.connections.push({
              id,
              target: valueOf(hostEl, 'profile.addconn_target'),
              interval: valueOf(hostEl, 'profile.addconn_interval'),
            });
            render();
          }
          if (action === 'remove-connection') {
            collect();
            const i = Number(event.target.dataset.networkIndex);
            const hostIdx = Number(event.target.dataset.hostIndex);
            const idx = Number(event.target.dataset.connIndex);
            const host = model.networks[i].hosts[hostIdx];
            (host.profile?.connections || []).splice(idx, 1);
            render();
          }
          if (action === 'delete-network') {
            collect();
            model.visual = normalizeVisual(model.visual);
            delete model.visual.networks[model.networks[Number(event.target.dataset.networkIndex)].id];
            model.networks.splice(Number(event.target.dataset.networkIndex), 1);
            if (model.infrastructure?.hackerlab_network_id && !model.networks.find((network) => network.id === model.infrastructure.hackerlab_network_id)) {
              model.infrastructure.hackerlab_network_id = model.networks[0]?.id || '';
            }
            const validPairs = new Set(model.networks.flatMap((from) => model.networks.filter((to) => to.id !== from.id).map((to) => `${from.id}->${to.id}`)));
            model.router.firewall.allowed = (model.router.firewall.allowed || []).filter((pair) => validPairs.has(pair));
            render();
          }
          if (action === 'duplicate-network') {
            collect();
            const src = model.networks[Number(event.target.dataset.networkIndex)];
            const copyId = src.id + '-copy';
            const copy = JSON.parse(JSON.stringify(src));
            copy.id = copyId;
            copy.name = (copy.name || src.id) + ' copy';
            copy.hosts = copy.hosts.map((h, i) => ({ ...h, id: `${copyId}-${i + 1}`, name: `${copy.name}-${i + 1}` }));
            model.networks.splice(Number(event.target.dataset.networkIndex) + 1, 0, copy);
            const validPairs = new Set(model.networks.flatMap((from) => model.networks.filter((to) => to.id !== from.id).map((to) => `${from.id}->${to.id}`)));
            model.router.firewall.allowed = (model.router.firewall.allowed || []).concat(
              model.networks.filter((n) => n.id !== copyId).map((n) => `${copyId}->${n.id}`)
            ).filter((pair) => validPairs.has(pair));
            render();
          }
          if (action === 'delete-router') {
            collect();
            const index = Number(event.target.dataset.routerIndex);
            if (index === 0) {
              setStatus('The root router cannot be removed.');
              return;
            }
            const router = model.routers[index];
            model.visual = normalizeVisual(model.visual);
            delete model.visual.routers[router.id];
            const replacement = router.parent_router_id || model.routers[0]?.id || '';
            model.routers = model.routers.filter((item) => item.id !== router.id);
            model.routers.forEach((item) => {
              if (item.parent_router_id === router.id) item.parent_router_id = replacement;
            });
            model.networks.forEach((network) => {
              if ((network.router_ids || []).includes(router.id)) {
                network.router_ids = network.router_ids.filter((routerId) => routerId !== router.id);
                if (!network.router_ids.length) {
                  network.router_ids = [replacement];
                }
              }
              if (network.default_router_id === router.id) {
                network.default_router_id = network.router_ids[0] || replacement;
              }
              network.router_id = network.default_router_id;
            });
            render();
          }
          if (action === 'add-child-router') {
            collect();
            const index = Number(event.target.dataset.routerIndex);
            const parent = model.routers[index];
            const nextIndex = model.routers.length + 1;
            model.routers.push({
              id: `router${nextIndex}`,
              name: `router-${nextIndex}`,
              parent_router_id: parent.id,
              ssh_enabled: false,
              username: 'admin',
              password: 'strato'
            });
            render();
          }
          if (action === 'remove-host') {
            collect();
            model.networks[Number(event.target.dataset.networkIndex)].hosts.splice(Number(event.target.dataset.hostIndex), 1);
            render();
          }
          if (action === 'load-topology') return loadTopology(event.target.dataset.id);
          if (action === 'delete-topology') return deleteTopology(event.target.dataset.id);
          if (action === 'start-topology') return startTopology(event.target.dataset.id);
          if (action === 'stop-topology') return stopTopology(event.target.dataset.id);
          if (action === 'toggle-firewall' || firewallEl) {
            const target = firewallEl || event.target;
            collect();
            const key = target.dataset.firewall;
            const allowed = new Set(model.router.firewall.allowed || []);
            if (allowed.has(key)) {
              allowed.delete(key);
            } else {
              allowed.add(key);
            }
            model.router.firewall.allowed = Array.from(allowed);
            render();
          }
        } catch (error) {
          setStatus(`Error: ${error.message}`);
        }
      });

      resetModel();
      refreshSaved().catch((error) => setStatus(`Error: ${error.message}`));
    </script>
  </body>
</html>
"""


def now_ts():
    return time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())


def start_job(task):
    job_id = uuid.uuid4().hex
    with JOBS_LOCK:
        JOBS[job_id] = {'id': job_id, 'status': 'running', 'result': None, 'error': ''}

    def worker():
        try:
            result = task()
        except Exception as exc:  # pragma: no cover - depends on Docker and Ollama runtime
            with JOBS_LOCK:
                JOBS[job_id]['status'] = 'failed'
                JOBS[job_id]['error'] = str(exc)
        else:
            with JOBS_LOCK:
                JOBS[job_id]['status'] = 'completed'
                JOBS[job_id]['result'] = result or {}

    threading.Thread(target=worker, daemon=True).start()
    return job_id


def get_job(job_id):
    with JOBS_LOCK:
        return dict(JOBS.get(job_id) or {})


def slugify(value):
    slug = re.sub(r'[^a-z0-9]+', '-', value.lower()).strip('-')
    return slug or f'topology-{uuid.uuid4().hex[:8]}'


def topology_dir(topology_id):
    return TOPOLOGIES_DIR / topology_id


def topology_path(topology_id):
    return topology_dir(topology_id) / 'topology.json'


def compose_path(topology_id):
    return topology_dir(topology_id) / 'docker-compose.yml'


def read_json(path):
    with open(path, 'r', encoding='utf8') as file:
        return json.load(file)


def write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, 'w', encoding='utf8') as file:
        json.dump(payload, file, indent=2, sort_keys=True)
        file.write('\n')


def normalize_identifier(value, fallback):
    normalized = re.sub(r'[^a-zA-Z0-9_-]+', '-', str(value or '')).strip('-').lower()
    return normalized or fallback


def validate_topology(topology):
    if not isinstance(topology, dict):
        raise ValueError('Topology must be a JSON object.')
    name = str(topology.get('name') or '').strip()
    if not name:
        raise ValueError('Topology name is required.')
    networks = topology.get('networks')
    if not isinstance(networks, list) or not networks:
        raise ValueError('At least one network is required.')
    if len(networks) > 16:
        raise ValueError('At most 8 networks are supported in this first version.')

    seen_networks = set()
    for index, network in enumerate(networks, start=1):
        network['id'] = normalize_identifier(network.get('id'), f'net{index}')
        network['name'] = str(network.get('name') or network['id']).strip()
        network['cidr'] = str(network.get('cidr') or f'10.77.{index}.0/24').strip()
        network['internet'] = bool(network.get('internet', True))
        if network['id'] in seen_networks:
            raise ValueError(f"Duplicate network id '{network['id']}'.")
        seen_networks.add(network['id'])
        hosts = network.get('hosts')
        if not isinstance(hosts, list) or not hosts:
            raise ValueError(f"Network '{network['name']}' needs at least one host.")
        if len(hosts) > 48:
            raise ValueError(f"Network '{network['name']}' has more than 24 hosts.")
        for host_index, host in enumerate(hosts, start=1):
            host['id'] = normalize_identifier(host.get('id'), f'h{index}_{host_index}')
            host['name'] = normalize_identifier(host.get('name'), f'{network["id"]}-{host_index}')
            host['type'] = host.get('type') if host.get('type') in HOST_TYPES else 'normal-user'
            host['image'] = 'ubuntu:24.04'
            host['generate_data'] = bool(host.get('generate_data'))
            host['data_prompt'] = str(host.get('data_prompt') or '')
            host['data_content'] = str(host.get('data_content') or '')
            try:
                host['repeats'] = max(1, int(host.get('repeats') or 1))
            except (TypeError, ValueError):
                host['repeats'] = 1
            if host['repeats'] > 50:
                host['repeats'] = 50
            host['run_web'] = bool(host.get('run_web'))
            host['profile'] = _normalize_profile(host.get('profile'))
            # Legacy migration: the sensor webpage used to be the host-level
            # run_web flag; it now lives in the services tickbox ('apache').
            if host.get('run_web') and 'apache' not in host['profile']['services']:
                host['profile']['services'].append('apache')
            # Selecting the "static attacker" type makes it a role=attacker node.
            if host.get('type') == 'static-attacker':
                host['profile']['role'] = 'attacker'
            default_user, default_pass = default_credentials(host['profile'])
            host['username'] = normalize_identifier(host.get('username'), default_user)
            host['password'] = str(host.get('password') or default_pass)
        legacy_router_id = network.get('router_id')
        router_ids = network.get('router_ids')
        if not isinstance(router_ids, list):
          router_ids = []
        if legacy_router_id:
            router_ids = [legacy_router_id] + [router_id for router_id in router_ids if router_id != legacy_router_id]
        network['router_ids'] = router_ids
        network['default_router_id'] = network.get('default_router_id') or legacy_router_id or ''

    # Enforce at most one attacker pivot across the whole topology.
    attacker_pivot_count = sum(
        1
        for net in networks
        for host in net.get('hosts', [])
        if (host.get('profile') or {}).get('attacker_pivot')
    )
    if attacker_pivot_count > 1:
        raise ValueError('At most one host may be marked as the attacker pivot.')

    firewall = topology.setdefault('router', {}).setdefault('firewall', {})
    allowed = firewall.get('allowed') or []
    firewall['allowed'] = [
        pair for pair in allowed
        if isinstance(pair, str) and '->' in pair
    ]
    router = topology.setdefault('router', {})
    router['ssh_enabled'] = bool(router.get('ssh_enabled'))
    router['username'] = normalize_identifier(router.get('username'), 'admin')
    router['password'] = str(router.get('password') or 'strato')
    routers = topology.get('routers')
    if not isinstance(routers, list) or not routers:
        routers = [{
            'id': 'router1',
            'name': 'core',
            'parent_router_id': '',
            'ssh_enabled': bool(router.get('ssh_enabled')),
            'username': router['username'],
            'password': router['password'],
        }]
    seen_router_ids = set()
    normalized_routers = []
    for index, router_item in enumerate(routers, start=1):
        router_item['id'] = normalize_identifier(router_item.get('id'), f'router{index}')
        router_item['name'] = str(router_item.get('name') or router_item['id']).strip()
        router_item['parent_router_id'] = normalize_identifier(router_item.get('parent_router_id'), '') if router_item.get('parent_router_id') else ''
        router_item['ssh_enabled'] = bool(router_item.get('ssh_enabled'))
        router_item['username'] = normalize_identifier(router_item.get('username'), 'admin')
        router_item['password'] = str(router_item.get('password') or 'strato')
        if router_item['id'] in seen_router_ids:
            router_item['id'] = f"{router_item['id']}-{index}"
        seen_router_ids.add(router_item['id'])
        normalized_routers.append(router_item)
    root_router_id = normalized_routers[0]['id']
    for router_item in normalized_routers[1:]:
        if not router_item['parent_router_id'] or router_item['parent_router_id'] == router_item['id'] or router_item['parent_router_id'] not in seen_router_ids:
            router_item['parent_router_id'] = root_router_id
    topology['routers'] = normalized_routers
    router_ids = {item['id'] for item in normalized_routers}
    for network in networks:
        attached = [router_id for router_id in (network.get('router_ids') or []) if router_id in router_ids]
        if not attached:
            attached = [root_router_id]
        default_router_id = network.get('default_router_id') if network.get('default_router_id') in router_ids else ''
        if default_router_id not in attached:
            default_router_id = attached[0]
        network['router_ids'] = [default_router_id] + [router_id for router_id in dict.fromkeys(attached) if router_id != default_router_id]
        network['default_router_id'] = network['router_ids'][0]
        network['router_id'] = network['default_router_id']
    infrastructure = topology.setdefault('infrastructure', {})
    hackerlab_network_id = infrastructure.get('hackerlab_network_id')
    if not networks:
        infrastructure['hackerlab_network_id'] = ''
    elif not hackerlab_network_id or hackerlab_network_id not in seen_networks:
        infrastructure['hackerlab_network_id'] = networks[0]['id']
    return topology


def summarize(topology):
    return {
        'id': topology['id'],
        'name': topology['name'],
        'created_at': topology.get('created_at'),
        'updated_at': topology.get('updated_at'),
        'networks': len(topology.get('networks', [])),
        'hosts': sum(len(network.get('hosts', [])) for network in topology.get('networks', [])),
        'running': is_running(topology['id']),
    }


def list_topologies():
    TOPOLOGIES_DIR.mkdir(parents=True, exist_ok=True)
    topologies = []
    for path in sorted(TOPOLOGIES_DIR.glob('*/topology.json')):
        try:
            topology = read_json(path)
            if str(topology.get('name') or '').strip().lower() == 'ssh lab':
                try:
                    path.unlink()
                except OSError:
                    continue
                compose_file = compose_path(path.parent.name)
                if compose_file.exists():
                    try:
                        compose_file.unlink()
                    except OSError:
                        pass
                continue
            topologies.append(summarize(topology))
        except (OSError, json.JSONDecodeError):
            continue
    return topologies


def subnet_prefix(cidr):
    return cidr.split('/')[0].rsplit('.', 1)[0]


def router_ip(cidr):
    return f'{subnet_prefix(cidr)}.254'


def host_ip(cidr, host_index):
    return f'{subnet_prefix(cidr)}.{10 + host_index}'


def hackerlab_ip(cidr):
    return f'{subnet_prefix(cidr)}.2'


def shell_quote(value):
    return "'" + str(value).replace("'", "'\"'\"'") + "'"


def ssh_setup_block(username, password):
    # Root logins need sshd tweaks: stock Ubuntu sshd has
    # "PermitRootLogin prohibit-password", which blocks password auth for root.
    # When a topology explicitly declares root SSH creds (e.g. the Aracne
    # pivot), enable root password login. Non-root users stay untouched.
    root_fix = ''
    if username == 'root':
        root_fix = """sed -i -E 's/^#?PermitRootLogin .*/PermitRootLogin yes/' /etc/ssh/sshd_config || true
grep -qE '^PermitRootLogin' /etc/ssh/sshd_config || echo 'PermitRootLogin yes' >> /etc/ssh/sshd_config
sed -i -E 's/^#?PasswordAuthentication .*/PasswordAuthentication yes/' /etc/ssh/sshd_config || true
"""
    return f"""mkdir -p /var/run/sshd
useradd -m -s /bin/bash {shell_quote(username)} 2>/dev/null || true
echo {shell_quote(username + ':' + password)} | chpasswd || true
{root_fix}/usr/sbin/sshd || true
"""


def pivot_firewall_block():
    # Aracne lab-hygiene firewall for the attack pivot (the host the LLM agent
    # lives on): allow traffic to/from the local docker networks, allow the
    # internet, but explicitly drop anything to/from 147.32.0.0/16 (CTU).
    # Base image has NET_ADMIN + nftables; plain accepts, policy stays accept.
    return """nft add table inet aracne_fw 2>/dev/null || true
nft add chain inet aracne_fw input '{ type filter hook input priority 0; policy accept; }' 2>/dev/null || true
nft add chain inet aracne_fw output '{ type filter hook output priority 0; policy accept; }' 2>/dev/null || true
nft add rule inet aracne_fw input ip saddr '{ 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16 }' accept 2>/dev/null || true
nft add rule inet aracne_fw output ip daddr '{ 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16 }' accept 2>/dev/null || true
nft add rule inet aracne_fw input ip saddr 147.32.0.0/16 drop 2>/dev/null || true
nft add rule inet aracne_fw output ip daddr 147.32.0.0/16 drop 2>/dev/null || true
"""


def host_script(topology, network, host, host_index, gateway):
    role = HOST_TYPES[host['type']]['label']
    ip_addr = host_ip(network['cidr'], host_index)
    data_content = host.get('data_content') or default_data_for_host(topology, network, host)
    service_block = role_service_block(host['type'])
    ssh_block = ''
    if host.get('ssh_enabled'):
        ssh_block = ssh_setup_block(host['username'], host['password'])
    fw_block = ''
    if (host.get('profile') or {}).get('attacker_pivot'):
        # The pivot is where the LLM agent lives; fence off CTU there.
        fw_block = pivot_firewall_block()
    return f"""set -eu
ip route replace default via {gateway} || true
mkdir -p /srv/scl-data /srv/www /srv/files /srv/db /var/log/scl
cat > /etc/scl-host.json <<'JSON'
{json.dumps({'topology': topology['name'], 'network': network['name'], 'host': host['name'], 'role': role, 'ip': ip_addr}, indent=2)}
JSON
cat > /srv/scl-data/README.txt <<'DATA'
{data_content}
DATA
cp /srv/scl-data/README.txt /srv/www/index.txt || true
cp /srv/scl-data/README.txt /srv/files/share.txt || true
{service_block}
{ssh_block}
{fw_block}
tail -f /dev/null
"""


def router_management_block(router):
    if not router.get('ssh_enabled'):
        return ''
    return ssh_setup_block(router.get('username') or 'admin', router.get('password') or 'strato')


def hackerlab_script(network, gateway):
    return f"""set -eu
ip route replace default via {gateway} || true
exec /root/.start-container.sh
"""


def default_data_for_host(topology, network, host):
    return (
        f"Topology: {topology['name']}\n"
        f"Network: {network['name']}\n"
        f"Host: {host['name']}\n"
        f"Role: {HOST_TYPES[host['type']]['label']}\n"
        "No AI-generated data was requested for this host.\n"
    )


def role_service_block(host_type):
    if host_type == 'web-server':
        return "printf '<h1>SCL web server</h1><pre>%s</pre>' \"$(cat /srv/scl-data/README.txt)\" > /srv/www/index.html\npython3 -m http.server 80 -d /srv/www &"
    if host_type == 'file-server':
        return "python3 -m http.server 8080 -d /srv/files &"
    if host_type == 'db':
        return "sqlite3 /srv/db/app.db 'create table if not exists notes(id integer primary key, body text); insert into notes(body) values (readfile(\"/srv/scl-data/README.txt\"));' || true"
    if host_type == 'log-server':
        return "cp /srv/scl-data/README.txt /var/log/scl/training.log || true"
    return ":"


def router_key(router_id):
    return normalize_identifier(router_id, 'router')


def transit_network_key(parent_id, child_id):
    return f"transit_{router_key(parent_id)}_{router_key(child_id)}"


def transit_subnet(index):
    return f"10.250.{index}.0/29"


def network_router_ips(network, router_ids):
    assigned = list(dict.fromkeys(router_ids))
    ip_map = {}
    for offset, router_id in enumerate(assigned):
        if offset == 0:
            host_octet = 254
        else:
            host_octet = max(240, 254 - offset)
        ip_map[router_id] = f"{subnet_prefix(network['cidr'])}.{host_octet}"
    return ip_map


def build_router_maps(topology):
    routers = topology.get('routers') or []
    by_id = {router['id']: router for router in routers}
    children = {router['id']: [] for router in routers}
    for router in routers:
        parent_id = router.get('parent_router_id') or ''
        if parent_id and parent_id in children:
            children[parent_id].append(router['id'])
    networks_by_router = {router['id']: [] for router in routers}
    for network in topology.get('networks', []):
        owner = network.get('default_router_id') or network.get('router_id') or routers[0]['id']
        networks_by_router.setdefault(owner, []).append(network)
    return by_id, children, networks_by_router


def router_descendant_networks(router_id, children_map, networks_by_router):
    nets = list(networks_by_router.get(router_id, []))
    for child_id in children_map.get(router_id, []):
        nets.extend(router_descendant_networks(child_id, children_map, networks_by_router))
    return nets


def router_script(topology, router, descendant_networks, child_routes, transit_subnets, is_root, default_source_ip=''):
    allowed_pairs = set(topology.get('router', {}).get('firewall', {}).get('allowed', []))
    forward_rules = []
    if is_root:
        for network in descendant_networks:
            if network.get('internet'):
                forward_rules.append(f"ip saddr {network['cidr']} oifname \"$wan_if\" accept")
        for subnet in transit_subnets:
            forward_rules.append(f"ip saddr {subnet} oifname \"$wan_if\" accept")
    for source in topology.get('networks', []):
        for dest in topology.get('networks', []):
            if source['id'] == dest['id']:
                continue
            if f"{source['id']}->{dest['id']}" in allowed_pairs:
                forward_rules.append(f"ip saddr {source['cidr']} ip daddr {dest['cidr']} accept")
    if not forward_rules:
        forward_rules.append('counter drop')
    route_lines = []
    if not is_root and router.get('parent_transit_ip'):
        src_clause = f" src {default_source_ip}" if default_source_ip else ''
        route_lines.append(f"ip route replace default via {router['parent_transit_ip']}{src_clause} || true")
    for route in child_routes:
        route_lines.append(f"ip route replace {route['cidr']} via {route['via']} || true")
    if not route_lines:
        route_lines.append(':')
    forward_block = '\n    '.join(forward_rules)
    route_block = '\n'.join(route_lines)
    nat_block = """
table ip nat {
  chain postrouting {
    type nat hook postrouting priority srcnat; policy accept;
    oifname "$wan_if" masquerade
  }
}
""" if is_root else ''
    return f"""set -eu
sysctl -w net.ipv4.ip_forward=1 || true
sysctl -w net.ipv4.conf.all.rp_filter=0 || true
sysctl -w net.ipv4.conf.default.rp_filter=0 || true
{route_block}
{router_management_block(router)}
wan_if="$(ip route show default | awk '{{print $5; exit}}')"
cat > /tmp/router-rules.nft <<EOF
flush ruleset
table inet filter {{
  chain forward {{
    type filter hook forward priority 0; policy drop;
    ct state established,related accept
    iifname "lo" accept
    {forward_block}
  }}
}}
{nat_block}EOF
nft -f /tmp/router-rules.nft || true
    tail -f /dev/null
"""


def host_entrypoint_cmd(host_type):
    """Return a native startup command for a plain generic-role host."""
    return 'tail -f /dev/null'


def compose_dollar_escape(text):
    # docker compose interpolates $VAR / ${VAR} when parsing a compose file;
    # '$$' is the literal-dollar escape. Shell blocks may embed passwords or
    # data containing '$' (e.g. the pivot root password 'rP8!vX3#nM6@qT1$zC9k')
    # which would otherwise be mangled to nothing at parse time.
    return text.replace('$', '$$')


def generate_compose(topology, log_name=None):
    # Segment under EXPERIMENTS_ROOT where this run's SLIPS logs live.
    log_rel = slugify(log_name) if log_name else slugify(topology.get('name') or topology.get('id') or 'lab')
    project_prefix = f"scl-topology-{topology['id']}"
    routers = topology.get('routers') or []
    if not routers:
        routers = defaultRouters()
    router_by_id, children_map, networks_by_router = build_router_maps({**topology, 'routers': routers})
    root_router_id = routers[0]['id']

    compose = {
        'services': {},
        'networks': {
            'playground-net': {'external': True, 'name': 'playground-net'}
        }
    }

    # User-facing network bridges.
    network_router_ip_maps = {}
    router_network_attaches = {router['id']: [] for router in routers}
    for index, network in enumerate(topology['networks'], start=1):
        network_key = f'topo_{network["id"]}'
        compose['networks'][network_key] = {
            'name': f'{project_prefix}-{network["id"]}',
            'internal': True,
            'ipam': {'config': [{'subnet': network['cidr']}]},
        }
        router_ids = network.get('router_ids') or [network.get('default_router_id') or root_router_id]
        network_router_ip_maps[network['id']] = network_router_ips(network, router_ids)
        for router_id in router_ids:
            router_network_attaches.setdefault(router_id, []).append(network)
    router_default_source_ips = {}
    for router_id, attached_networks in router_network_attaches.items():
        if not attached_networks:
            continue
        preferred_network = next((network for network in topology['networks'] if network.get('default_router_id') == router_id), attached_networks[0])
        router_default_source_ips[router_id] = network_router_ip_maps[preferred_network['id']].get(router_id, router_ip(preferred_network['cidr']))

    transit_links = []
    child_routes = {router_id: [] for router_id in router_by_id}
    parent_ip_map = {}
    transit_index = 1
    for parent_id, child_ids in children_map.items():
        for child_id in child_ids:
            subnet = transit_subnet(transit_index)
            parent_ip = f'10.250.{transit_index}.2'
            child_ip = f'10.250.{transit_index}.3'
            key = transit_network_key(parent_id, child_id)
            transit_links.append({
                'key': key,
                'parent_id': parent_id,
                'child_id': child_id,
                'subnet': subnet,
                'parent_ip': parent_ip,
                'child_ip': child_ip,
            })
            parent_ip_map[child_id] = parent_ip
            for network in router_descendant_networks(child_id, children_map, networks_by_router):
                child_routes[parent_id].append({'cidr': network['cidr'], 'via': child_ip})
            transit_index += 1

    for router in routers:
        router_id = router['id']
        service_name = f'router-{router_key(router_id)}'
        router_networks = {'playground-net': {}} if router_id == root_router_id else {}
        for network in router_network_attaches.get(router_id, []):
            network_key = f'topo_{network["id"]}'
            router_networks[network_key] = {'ipv4_address': network_router_ip_maps[network['id']].get(router_id, router_ip(network['cidr']))}
        for link in transit_links:
            if link['parent_id'] == router_id:
                compose['networks'][link['key']] = {
                    'name': f'{project_prefix}-{link["key"]}',
                    'internal': True,
                    'ipam': {'config': [{'subnet': link['subnet']}]},
                }
                router_networks[link['key']] = {'ipv4_address': link['parent_ip']}
            if link['child_id'] == router_id:
                router_networks[link['key']] = {'ipv4_address': link['child_ip']}
        descendant_networks = router_descendant_networks(router_id, children_map, networks_by_router)
        router_script_text = router_script(
            topology,
            {**router, 'parent_transit_ip': parent_ip_map.get(router_id, '')},
            descendant_networks,
            child_routes.get(router_id, []),
            [link['subnet'] for link in transit_links],
            router_id == root_router_id,
            router_default_source_ips.get(router_id, ''),
        )
        compose['services'][service_name] = {
            'image': BASE_IMAGE,
            'container_name': f'{project_prefix}-{service_name}',
            'hostname': router.get('name') or router_id,
            'cap_add': ['NET_ADMIN'],
            'sysctls': {'net.ipv4.ip_forward': '1'},
            'command': ['sh', '-lc', compose_dollar_escape(router_script_text)],
            'networks': router_networks,
            'labels': [
                'scl.plugin=network-topology',
                f'scl.topology={topology["id"]}',
                f'scl.router={router_id}',
            ],
        }

    for index, network in enumerate(topology['networks'], start=1):
        network_key = f'topo_{network["id"]}'
        gateway_router_id = network.get('default_router_id') or network.get('router_ids', [root_router_id])[0]
        gateway_ip = network_router_ip_maps[network['id']].get(gateway_router_id, router_ip(network['cidr']))
        for host_index, host in enumerate(expand_repeats(network['hosts']), start=1):
            service_name = f'{network["id"]}-{host["id"]}'
            profile = host.get('profile') or {}
            managed = is_managed_node(profile)
            is_sensor = profile.get('slips_variant', 'none') != 'none'
            is_attacker = profile.get('role') == 'attacker'
            image = node_image(profile)
            caps = (['NET_ADMIN', 'NET_RAW', 'SYS_ADMIN'] if (is_sensor or is_attacker)
                    else ['NET_ADMIN'])
            svc = {
                'image': image,
                'container_name': f'{project_prefix}-{service_name}',
                'hostname': host['name'],
                'cap_add': caps,
                'networks': {network_key: {'ipv4_address': host_ip(network['cidr'], host_index)}},
                'labels': [
                    'scl.plugin=network-topology',
                    f'scl.topology={topology["id"]}',
                    f'scl.network={network["id"]}',
                    f'scl.host_type={"sensor" if is_sensor else ("service" if managed else host.get("type", "host"))}',
                ],
            }
            if network.get('internet') and SIM_DNS:
                svc['dns'] = list(SIM_DNS)
            # SLIPS capacity from the selected variant (strong/middle/weak).
            if is_sensor:
                resources = SLIPS_PROFILES.get(profile.get('slips_variant', 'none'), {}).get('resources') or {}
                if resources.get('cpus'):
                    svc['cpus'] = resources['cpus']
                if resources.get('mem'):
                    svc['mem_limit'] = resources['mem']
                # Live runtime logs only: bind-mount each peer's /var/log/slips
                # (+ its SLIPS output) to the host so logs are written in real
                # time. Nothing else from the container is mounted.
                peer_log = f'{EXPERIMENTS_ROOT}/{log_rel}/{host["name"]}'
                svc['volumes'] = [
                    f'{peer_log}/slips:/var/log/slips',
                    f'{peer_log}/slips_output:/var/log/slips_output',
                ]
            if managed:
                # Node setup is baked into node.conf (the single source of truth)
                # at boot via the entrypoint — no env vars, no host bind-mounts.
                content = node_config(topology, host, profile, peer_names_of(topology), gateway_ip)
                write_block = (
                    f"mkdir -p /opt/network-setup && "
                    f"cat > {NODE_CONFIG_PATH} <<'EOF'\n{content}EOF\n"
                )
                svc['stop_grace_period'] = '30s'
                svc['entrypoint'] = ['sh', '-lc', compose_dollar_escape(f"{write_block}exec {node_entrypoint(profile)}")]
            else:
                svc['command'] = ['sh', '-lc', compose_dollar_escape(host_script(topology, network, host, host_index, gateway_ip))]
                cron_lines = _connection_cron_lines(topology, profile)
                cronjobs = [line for line in cron_lines if line.strip()]
                if cronjobs:
                    cron_prefix = 'echo "' + '\\n'.join(cronjobs) + '" | crontab - 2>/dev/null; service cron start 2>/dev/null; '
                    svc['command'] = ['sh', '-lc', compose_dollar_escape(cron_prefix + host_script(topology, network, host, host_index, gateway_ip))]
            compose['services'][service_name] = svc
    return compose


def id_name_collision_warnings(topology):
    """Warn when one host's id equals ANOTHER host's name.

    Container names derive from host ids, while log mounts, profiles and
    FL-peer roles follow host names. Ids are sticky by design (validate
    preserves them), so renaming a host leaves its id behind; when the
    stale id is itself the name of a sibling host, the containers swap
    visible identities (a sensor's logs land under the attacker's name).
    Deliberate non-name ids (s1, h1_9_xxxx) do not warn - only an id that
    collides with a sibling host's name is reported.
    """
    warnings = []
    names = set()
    for net in topology.get('networks', []):
        for host in net.get('hosts', []):
            if host.get('name'):
                names.add(host['name'])
    for net in topology.get('networks', []):
        for host in net.get('hosts', []):
            hid = host.get('id')
            if hid and hid in names and hid != host.get('name'):
                warnings.append(
                    f"host {host.get('name')!r} runs with id {hid!r}, which is "
                    'also the name of another host (stale id from a rename; '
                    'containers and log dirs will disagree)'
                )
    return warnings


def _write_inventory(topology_id, topology):
    """(Re)write topologies/<id>/inventory.md from the topology dict."""
    try:
        from make_inventory import inventory_markdown
        md = inventory_markdown(topology, CONNECTION_TYPES, SERVICES)
        (topology_path(topology_id).parent / 'inventory.md').write_text(md)
    except Exception as exc:  # inventory is a convenience, never fatal
        print(f'inventory generation failed for {topology_id}: {exc}')


def seed_topologies():
    """Load repo-bundled topologies into the data volume when absent.

    Absent-only: an id already present in the volume (incl. local edits) is
    left untouched. Writes topology.json, its compose, and inventory.md.
    """
    if not BUNDLED_TOPOLOGIES_DIR.is_dir():
        return
    for bundled in sorted(BUNDLED_TOPOLOGIES_DIR.glob('*/topology.json')):
        try:
            topology = read_json(bundled)
            topology_id = topology.get('id') or bundled.parent.name
            if topology_path(topology_id).exists():
                continue  # already in the volume; do not overwrite
            topology['created_at'] = topology.get('created_at') or now_ts()
            topology['updated_at'] = now_ts()
            write_json(topology_path(topology_id), topology)
            _write_inventory(topology_id, topology)
            with open(compose_path(topology_id), 'w', encoding='utf8') as fh:
                json.dump(generate_compose(topology), fh, indent=2)
                fh.write('\n')
            print(f'seeded topology {topology_id} from bundle')
        except Exception as exc:
            print(f'failed to seed {bundled}: {exc}')


def save_topology(payload):
    topology = validate_topology(payload)
    topology_id = normalize_identifier(topology.get('id'), slugify(topology['name']))
    if not topology.get('id'):
        topology_id = f'{topology_id}-{uuid.uuid4().hex[:6]}'
    topology['id'] = topology_id
    existing_path = topology_path(topology_id)
    existing = read_json(existing_path) if existing_path.exists() else {}
    topology['created_at'] = existing.get('created_at') or now_ts()
    topology['updated_at'] = now_ts()
    write_json(existing_path, topology)
    _write_inventory(topology_id, topology)
    compose = generate_compose(topology)
    with open(compose_path(topology_id), 'w', encoding='utf8') as file:
        json.dump(compose, file, indent=2)
        file.write('\n')
    if is_running(topology_id):
        sync_hackerlab_runtime(topology)
    # Response-only: surface stale id/name collisions to the caller without
    # persisting them (recomputed on every save).
    topology['warnings'] = id_name_collision_warnings(topology)
    return topology


def docker_command():
    if subprocess.run(['docker', 'compose', 'version'], capture_output=True, text=True).returncode == 0:
        return ['docker', 'compose']
    return ['docker-compose']


# Managed federation runtime images that can be built from mounted build sources.
FEDERATION_IMAGES = ['federation_network-slips', 'federation_network-service',
                     'federation_network-attacker']
# Build sources for the federation_network-* images live in THIS plugin
# (federation/: service + SLIPS overlay Dockerfiles, entrypoints, scripts,
# detector configs). FEDERATION_BUILD_SOURCES overrides it for development.
BUILD_SOURCES = Path(os.environ.get(
    'FEDERATION_BUILD_SOURCES', str(Path(__file__).resolve().parent / 'federation')))
# SLIPS itself is never copied in: the peer image is built from this repo's
# branch with the branch's own docker/Dockerfile, then the federation layer
# (federation/slips/Dockerfile) goes on top.
SLIPS_REPO = os.environ.get('SLIPS_REPO', 'https://github.com/stratosphereips/StratosphereLinuxIPS.git')
SLIPS_BRANCH = os.environ.get('SLIPS_BRANCH', 'fl_module_jan_rebased')
SLIPS_BASE_IMAGE = 'federation_network-slips-base'
SLIPS_COMMIT_LABEL = 'org.stratosphere.slips.commit'

# Host base directory for live SLIPS runtime logs, written in real time by
# bind-mounting each peer's /var/log/slips + /var/log/slips_output. The per-run
# subpath is <EXPERIMENTS_ROOT>/<experiment>/<peer> (experiment = the log_name
# passed by the runner, or the topology name). Configurable per device (no
# hardcoded server path is baked anywhere).
EXPERIMENTS_ROOT = os.environ.get('EXPERIMENTS_ROOT', '/var/lib/scl-experiments')


def _load_build_services():
    """Merge service definitions from the mounted build source's services.json
    into SERVICES, so adding a new service does not require editing code.

    services.json is the single source of truth (shared with the service image
    builder and the unified runtime): each entry carries UI metadata
    (label/target_role/group/ports) used here, plus build/runtime keys
    (packages/files/start) consumed by the image build and service-entrypoint.
    """
    extra = BUILD_SOURCES / 'services.json'
    if not extra.is_file():
        return
    try:
        data = json.loads(extra.read_text())
    except (OSError, ValueError):
        return
    for sid, spec in (data.get('services') or {}).items():
        entry = SERVICES.get(sid, {})
        for key in ('label', 'target_role', 'group', 'ports', 'entrypoint'):
            if key in spec:
                entry[key] = spec[key]
        entry.setdefault('entrypoint', f'{sid}-entrypoint.sh')
        SERVICES[sid] = entry


_load_build_services()


def federation_images_status():
    """Report which federation_network images exist locally."""
    try:
        listed = subprocess.run(
            ['docker', 'images', '--format', '{{.Repository}}'],
            capture_output=True, text=True, timeout=30,
        ).stdout.splitlines()
    except Exception:
        listed = []
    have = set(listed)
    return {name: name in have for name in FEDERATION_IMAGES}


def slips_image_commit(image=SLIPS_RUNTIME_IMAGE):
    """SLIPS commit baked into a peer image ('' when unlabeled/missing)."""
    result = subprocess.run(
        ['docker', 'image', 'inspect', '-f',
         '{{index .Config.Labels "' + SLIPS_COMMIT_LABEL + '"}}', image],
        capture_output=True, text=True, timeout=30,
    )
    value = (result.stdout or '').strip() if result.returncode == 0 else ''
    return '' if value in ('', '<no value>') else value


def resolve_slips_commit(ref, repo=SLIPS_REPO):
    """Resolve a branch/tag/sha of the SLIPS GitHub repo to a full commit sha.

    Pinning the exact sha keeps image builds reproducible and stops the
    docker layer cache from silently reusing an older checkout of a moving
    branch.
    """
    if re.fullmatch(r'[0-9a-f]{40}', ref or ''):
        return ref
    match = re.search(r'github\.com[:/]([^/]+)/([^/]+?)(?:\.git)?$', repo)
    if not match:
        raise RuntimeError(f'cannot resolve {ref!r}: {repo} is not a GitHub repo')
    url = f'https://api.github.com/repos/{match.group(1)}/{match.group(2)}/commits/{quote(ref, safe="")}'
    request = urllib_request.Request(url, headers={'Accept': 'application/vnd.github+json'})
    with urllib_request.urlopen(request, timeout=30) as response:
        return json.load(response)['sha']


def _docker_build_slips(branch, ref=None):
    """Build the SLIPS peer image for one exact commit of the SLIPS repo.

    1. base: the commit's own docker/Dockerfile, built from the git URL
       (reused when that commit was built before);
    2. federation layer: federation/slips/Dockerfile on top of the base.
    Returns the commit sha.
    """
    sha = resolve_slips_commit(ref or branch)
    base_tag = f'{SLIPS_BASE_IMAGE}:{sha[:12]}'
    have_base = subprocess.run(['docker', 'image', 'inspect', base_tag],
                               capture_output=True, text=True, timeout=30).returncode == 0
    if not have_base:
        result = subprocess.run(
            ['docker', 'build', '-f', 'docker/Dockerfile',
             '--build-arg', f'SLIPS_GIT_REF={sha}', '-t', base_tag, f'{SLIPS_REPO}#{sha}'],
            capture_output=True, text=True, timeout=7200,
        )
        if result.returncode != 0:
            raise RuntimeError('slips base build failed: ' + (result.stderr or result.stdout)[-2000:])
    result = subprocess.run(
        ['docker', 'build', '-f', str(BUILD_SOURCES / 'slips' / 'Dockerfile'),
         '--build-arg', f'BASE_IMAGE={base_tag}',
         '--build-arg', f'SLIPS_COMMIT={sha}',
         '--build-arg', f'SLIPS_BRANCH={branch}',
         '-t', 'scl-custom_challenge-slips', str(BUILD_SOURCES)],
        capture_output=True, text=True, timeout=3600,
    )
    if result.returncode != 0:
        raise RuntimeError('slips federation layer build failed: ' + (result.stderr or result.stdout)[-2000:])
    subprocess.run(['docker', 'tag', 'scl-custom_challenge-slips', SLIPS_RUNTIME_IMAGE],
                   capture_output=True, text=True, timeout=60)
    return sha


def _docker_build(tag, dockerfile):
    result = subprocess.run(
        ['docker', 'build', '-f', dockerfile, '-t', tag, str(BUILD_SOURCES)],
        capture_output=True, text=True, timeout=3600,
    )
    if result.returncode != 0:
        raise RuntimeError((result.stderr or result.stdout)[-2000:])
    return tag


def build_federation_images(slips_branch=None, slips_ref=None):
    """Build + tag the federation_network-* images from BUILD_SOURCES.

    The SLIPS peer image is built from SLIPS_REPO at `slips_ref` (a commit
    sha) or the head of `slips_branch` (default SLIPS_BRANCH). Falls back to
    building just what's available; raises if nothing could be built.
    """
    if not BUILD_SOURCES.is_dir():
        raise RuntimeError(f'Build sources not mounted at {BUILD_SOURCES}')
    log = []
    if (BUILD_SOURCES / 'service' / 'Dockerfile').exists():
        log.append(_docker_build('federation_network-service:latest',
                                 str(BUILD_SOURCES / 'service' / 'Dockerfile')))
        log.append('federation_network-service: built')
    else:
        log.append('federation_network-service: no build source (service/Dockerfile missing)')
    slips_commit = ''
    if (BUILD_SOURCES / 'slips' / 'Dockerfile').exists():
        branch = slips_branch or SLIPS_BRANCH
        slips_commit = _docker_build_slips(branch, slips_ref)
        log.append(f'federation_network-slips: built from {branch} @ {slips_commit}')
    else:
        log.append('federation_network-slips: no build source (slips/Dockerfile missing)')
    if (BUILD_SOURCES / 'attacker-static' / 'Dockerfile').exists():
        log.append(_docker_build('federation_network-attacker:latest',
                                 str(BUILD_SOURCES / 'attacker-static' / 'Dockerfile')))
        log.append('federation_network-attacker: built')
    else:
        # The static attacker image is defined in THIS plugin repo (very basic
        # ubuntu + nmap) — not in the mounted legacy build source.
        attacker_df = Path(__file__).resolve().parent / 'attacker' / 'Dockerfile'
        if attacker_df.exists():
            result = subprocess.run(
                ['docker', 'build', '-f', str(attacker_df), '-t',
                 'federation_network-attacker:latest', str(attacker_df.parent)],
                capture_output=True, text=True, timeout=600,
            )
            if result.returncode == 0:
                log.append('federation_network-attacker: built (from plugin attacker/)')
            else:
                log.append(f'federation_network-attacker: build failed: {result.stderr.strip()[:200]}')
        else:
            log.append('federation_network-attacker: no Dockerfile (topology plugin attacker/ missing)')
    if not any('built' in line for line in log):
        raise RuntimeError(f'No build sources found under {BUILD_SOURCES}')
    return {'built': federation_images_status(), 'slips_commit': slips_commit, 'log': log}


def ensure_base_image():
    result = subprocess.run(['docker', 'image', 'inspect', BASE_IMAGE], capture_output=True, text=True)
    if result.returncode == 0:
        return
    dockerfile = """FROM ubuntu:24.04
ENV DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends \
    bash ca-certificates curl iproute2 iputils-ping netcat-openbsd nftables nmap openssh-server python3 sqlite3 sudo \
  && mkdir -p /run/sshd \
  && rm -rf /var/lib/apt/lists/*
"""
    errors = []
    for network_args in (['--network', 'host'], []):
        build = subprocess.run(
            ['docker', 'build', *network_args, '-t', BASE_IMAGE, '-'],
            input=dockerfile,
            capture_output=True,
            text=True,
            check=False,
        )
        if build.returncode == 0:
            return
        network_name = network_args[-1] if network_args else 'default'
        output = '\n'.join(
            part.strip() for part in (build.stdout, build.stderr) if part.strip()
        )
        errors.append(f'Docker image build failed with {network_name} networking:\n{output}')
    raise RuntimeError('\n\n'.join(errors))


def compose_project_name(topology_id):
    return f'scl-topology-{topology_id}'


def topology_network_name(topology_id, network_id):
    return f'{compose_project_name(topology_id)}-{network_id}'


def hackerlab_container_name(topology_id):
    return 'scl-hackerlab'


def resolve_topology_network_name(topology_id, network_id):
    expected_suffix = f'-{network_id}'
    expected_tokens = {
        topology_id.lower(),
        compose_project_name(topology_id).lower(),
        topology_id,
    }
    try:
        output = docker_run(['network', 'ls', '--format', '{{.Name}}'])
    except Exception:
        return topology_network_name(topology_id, network_id)
    for name in output.splitlines():
        lowered = name.lower()
        if lowered.endswith(expected_suffix) and any(token.lower() in lowered for token in expected_tokens):
            return name
    return topology_network_name(topology_id, network_id)


def run_compose(topology_id, args):
    file = compose_path(topology_id)
    if not file.exists():
        raise FileNotFoundError('Generated docker-compose.yml not found. Save the topology first.')
    cmd = docker_command() + ['-p', compose_project_name(topology_id), '-f', str(file)] + args
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(result.stderr or result.stdout or f'Compose command failed: {cmd}')
    return result.stdout


def start_topology(topology_id, log_name=None):
    ensure_base_image()
    topology = read_json(topology_path(topology_id))
    log_rel = slugify(log_name) if log_name else slugify(topology.get('name') or topology.get('id') or 'lab')
    compose = generate_compose(topology, log_name=log_rel)
    with open(compose_path(topology_id), 'w', encoding='utf8') as file:
        json.dump(compose, file, indent=2)
        file.write('\n')
    try:
        detach_hackerlab_topology_networks()
        run_compose(topology_id, ['down'])
    except Exception:
        pass
    run_compose(topology_id, ['up', '-d', '--remove-orphans'])
    sync_hackerlab_runtime(topology)
    return {'status': 'started', 'log_dir': f'{EXPERIMENTS_ROOT}/{log_rel}'}


def detach_hackerlab_topology_networks(topology_id=''):
    """Disconnect the hackerlab from scl-topology networks.

    `compose down` cannot remove a network while the hackerlab is still
    attached, so stale networks (and their CIDRs) pile up across runs and a
    later deploy on the same CIDR fails with 'Pool overlaps'. Detach first.
    Limited to one topology's networks when topology_id is given."""
    container_name = 'scl-hackerlab'
    try:
        net_map = docker_inspect_json(
            ['inspect', '-f', '{{json .NetworkSettings.Networks}}', container_name]) or {}
    except Exception:
        return
    for name in list(net_map.keys()):
        if not name.startswith('scl-topology-'):
            continue
        if topology_id and topology_id.lower() not in name.lower():
            continue
        try:
            docker_run(['network', 'disconnect', '-f', name, container_name])
        except Exception:
            pass


def stop_topology(topology_id):
    detach_hackerlab_topology_networks(topology_id)
    run_compose(topology_id, ['down'])
    return {'status': 'stopped'}


def docker_inspect_json(args):
    result = subprocess.run(['docker'] + args, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(result.stderr or result.stdout or f'Docker command failed: {args}')
    output = result.stdout.strip()
    if not output:
        return {}
    return json.loads(output)


def docker_run(args):
    result = subprocess.run(['docker'] + args, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        raise RuntimeError(result.stderr or result.stdout or f'Docker command failed: {args}')
    return result.stdout


def sync_hackerlab_runtime(topology):
    infrastructure = topology.get('infrastructure') or {}
    network_id = infrastructure.get('hackerlab_network_id')
    networks = topology.get('networks') or []
    selected_network = next((network for network in networks if network.get('id') == network_id), None)
    if not selected_network:
        return {'status': 'skipped'}
    container_name = hackerlab_container_name(topology['id'])
    selected_network_name = resolve_topology_network_name(topology['id'], selected_network['id'])
    router_ids = selected_network.get('router_ids') or [selected_network.get('default_router_id') or '']
    router_ids = [router_id for router_id in dict.fromkeys(router_ids) if router_id]
    if not router_ids:
        router_ids = [selected_network.get('default_router_id') or '']
    ip_map = network_router_ips(selected_network, router_ids)
    gateway_router_id = selected_network.get('default_router_id') or router_ids[0]
    gateway_ip = ip_map.get(gateway_router_id) or router_ip(selected_network['cidr'])
    hacker_ip = hackerlab_ip(selected_network['cidr'])
    try:
        current_networks = docker_inspect_json(['inspect', '-f', '{{json .NetworkSettings.Networks}}', container_name]) or {}
    except Exception:
        return {'status': 'missing'}
    attached_network_names = [name for name in current_networks.keys() if topology['id'].lower() in name.lower() and name != 'playground-net']
    for network_name in attached_network_names:
        if network_name != selected_network_name:
            try:
                docker_run(['network', 'disconnect', '-f', network_name, container_name])
            except Exception:
                pass
    try:
        docker_run(['network', 'disconnect', '-f', selected_network_name, container_name])
    except Exception:
        pass
    docker_run(['network', 'connect', '--ip', hacker_ip, selected_network_name, container_name])
    docker_run(['exec', container_name, 'sh', '-lc', f'ip route replace default via {gateway_ip} || true'])
    return {'status': 'updated', 'network': selected_network_name}


def is_running(topology_id):
    file = compose_path(topology_id)
    if not file.exists():
        return False
    try:
        output = run_compose(topology_id, ['ps', '--services', '--filter', 'status=running'])
    except Exception:
        return False
    return bool(output.strip())


def generate_data_with_llm(topology, host):
    prompt = host.get('data_prompt') or (
        f"Generate realistic but fictional training data for a {HOST_TYPES[host['type']]['label']} host "
        f"inside a cyber range topology named {topology.get('name', 'training lab')}."
    )
    message = {
        'role': 'user',
        'content': (
            "/no_think\n"
            "Create concise, realistic, fictional data for a local cyber range host. "
            "Do not include real secrets, real people, or harmful instructions. "
            "Return plain text only.\n\n"
            f"Host: {host.get('name')}\n"
            f"Role: {HOST_TYPES[host['type']]['label']}\n"
            f"Requested data: {prompt}"
        )
    }
    encoded = json.dumps([message]).encode('utf8')
    request = urllib_request.Request(
        LLM_URL,
        data=encoded,
        headers={'Content-Type': 'application/json'},
        method='POST',
    )
    try:
        with urllib_request.urlopen(request, timeout=120) as response:
            messages = json.loads(response.read().decode('utf8'))
    except urllib_error.HTTPError as exc:
        detail = exc.read().decode('utf8', errors='replace').strip()
        if 'All connection attempts failed' in detail:
            detail += '. Start the SCL Ollama service with: docker compose up -d ollama'
        raise RuntimeError(detail or f'SCL LLM request failed with HTTP {exc.code}') from exc
    except urllib_error.URLError as exc:
        raise RuntimeError(f'Could not reach the SCL dashboard LLM endpoint: {exc.reason}') from exc
    if isinstance(messages, list) and messages:
        content = str(messages[-1].get('content') or '')
        return re.sub(r'<think>.*?</think>', '', content, flags=re.DOTALL).strip()
    return ''


class TopologyHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            self.handle_get()
        except Exception as exc:
            self.send_json(500, {'error': str(exc)})

    def do_POST(self):
        try:
            self.handle_post()
        except Exception as exc:
            self.send_json(500, {'error': str(exc)})

    def do_DELETE(self):
        try:
            self.handle_delete()
        except Exception as exc:
            self.send_json(500, {'error': str(exc)})

    def handle_delete(self):
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip('/') or '/'
        match = re.fullmatch(r'/api/topologies/([^/]+)', path)
        if match:
            topology_id = unquote(match.group(1))
            tdir = topology_dir(topology_id)
            if not tdir.exists() or not (tdir / 'topology.json').exists():
                self.send_json(404, {'error': 'Topology not found'})
                return
            try:
                stop_topology(topology_id)
            except Exception:
                pass
            import shutil
            shutil.rmtree(tdir, ignore_errors=True)
            self.send_json(200, {'status': 'deleted'})
            return
        self.send_json(404, {'error': 'Not found'})

    def handle_get(self):
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip('/') or '/'
        if path == '/':
            html = INDEX_HTML.replace('__HOST_TYPES__', json.dumps(HOST_TYPES))
            html = html.replace('__SLIPS_PROFILES__', json.dumps(SLIPS_PROFILES))
            html = html.replace('__SERVICES__', json.dumps(SERVICES))
            html = html.replace('__CONNECTION_TYPES__', json.dumps(CONNECTION_TYPES))
            self.send_html(html)
            return
        if path == '/api/topologies':
            self.send_json(200, {'topologies': list_topologies()})
            return
        if path == '/api/images':
            self.send_json(200, {'images': federation_images_status(),
                                 'slips_commit': slips_image_commit()})
            return
        match = re.fullmatch(r'/api/jobs/([^/]+)', path)
        if match:
            job = get_job(unquote(match.group(1)))
            if not job:
                self.send_json(404, {'error': 'Job not found'})
                return
            self.send_json(200, {'job': job})
            return
        match = re.fullmatch(r'/api/topologies/([^/]+)', path)
        if match:
            topology_id = unquote(match.group(1))
            path_obj = topology_path(topology_id)
            if not path_obj.exists():
                self.send_json(404, {'error': 'Topology not found'})
                return
            self.send_json(200, {'topology': read_json(path_obj), 'running': is_running(topology_id)})
            return
        self.send_json(404, {'error': 'Not found'})

    def handle_post(self):
        parsed = urlsplit(self.path)
        path = parsed.path.rstrip('/') or '/'
        if path == '/api/topologies':
            topology = save_topology(self.read_body())
            self.send_json(200, {'topology': topology})
            return
        if path == '/api/images/build':
            body = self.read_body() or {}
            job_id = start_job(lambda: build_federation_images(
                slips_branch=body.get('slips_branch'), slips_ref=body.get('slips_ref')))
            self.send_json(202, {'job_id': job_id})
            return
        if path == '/api/generate-data':
            body = self.read_body()
            job_id = start_job(lambda: {
                'content': generate_data_with_llm(body.get('topology') or {}, body.get('host') or {})
            })
            self.send_json(202, {'job_id': job_id})
            return
        match = re.fullmatch(r'/api/topologies/([^/]+)/(start|stop)', path)
        if match:
            topology_id = unquote(match.group(1))
            action = match.group(2)
            if action == 'start':
                body = self.read_body()
                log_name = (body.get('log_name') or body.get('experiment') or None)
                job_id = start_job(lambda: start_topology(topology_id, log_name=log_name))
            else:
                job_id = start_job(lambda: stop_topology(topology_id))
            self.send_json(202, {'job_id': job_id})
            return
        self.send_json(404, {'error': 'Not found'})

    def read_body(self):
        length = int(self.headers.get('Content-Length') or '0')
        if length == 0:
            return {}
        return json.loads(self.rfile.read(length).decode('utf8'))

    def log_message(self, format_string, *args):
        print(format_string % args)

    def send_html(self, body):
        encoded = body.encode('utf8')
        self.send_response(200)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def send_json(self, status_code, payload):
        encoded = json.dumps(payload).encode('utf8')
        self.send_response(status_code)
        self.send_header('Content-Type', 'application/json; charset=utf-8')
        self.send_header('Content-Length', str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)


def handle_shutdown(signum, _frame):
    print(f'Received signal {signum}, shutting down network topology plugin.')
    if SERVER is not None:
        threading.Thread(target=SERVER.shutdown, daemon=True).start()


if __name__ == '__main__':
    TOPOLOGIES_DIR.mkdir(parents=True, exist_ok=True)
    seed_topologies()
    SERVER = ThreadingHTTPServer((HOST, PORT), TopologyHandler)
    signal.signal(signal.SIGINT, handle_shutdown)
    signal.signal(signal.SIGTERM, handle_shutdown)
    print(f'Network topology plugin listening on http://{HOST}:{PORT}')
    try:
        SERVER.serve_forever()
    finally:
        SERVER.server_close()
        print('Network topology plugin stopped.')
