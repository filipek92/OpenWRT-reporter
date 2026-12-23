#!/usr/bin/env python3
# Version: 1.1.0
# OpenWRT MQTT Reporter with UCI configuration support

import time
import json
import re
import shlex
import socket
import subprocess
import threading
import atexit
import sys
import uuid
from paho.mqtt import client as mqtt

VERSION = "1.1.0"

# --- Configuration ---
VERBOSE = "--verbose" in sys.argv
SHOW_CONFIG = "--config" in sys.argv

DEFAULT_GLOBAL = {
    'ping_interval': 30,       # seconds between ping rounds per target
    'ping_count': 3,           # packets per round
    'dns_check': True,         # resolve a random name through local dnsmasq
    'dns_check_domain': 'google.com',
    'dns_interval': 60,
}

DEFAULT_PING_V4 = ['gateway', '1.1.1.1']
DEFAULT_PING_V6 = ['gateway', '2001:4860:4860::8888']


def parse_uci_value(value):
    """Parse a value from `uci show`: 'a' -> 'a', 'a' 'b' -> ['a', 'b']"""
    try:
        parts = shlex.split(value)
    except ValueError:
        parts = [value.strip("'\"")]
    if len(parts) > 1:
        return parts
    return parts[0] if parts else ''


def as_bool(value):
    return str(value) in ('1', 'true', 'yes', 'on')


def as_list(value):
    if isinstance(value, list):
        return value
    return [value] if value else []


# Load UCI configuration
def load_uci_config():
    """Load configuration from UCI"""
    config = {
        'enabled': True,
        'verbose': VERBOSE,  # Command line overrides UCI
        'global': dict(DEFAULT_GLOBAL),
        'mqtt': {
            'host': 'mqtt.lan',
            'port': 1883,
            'username': '',
            'password': '',
            'base_topic': 'openwrt',
            'discovery_prefix': 'homeassistant'
        },
        'interfaces': {
            'base': [],
            'virtual': []
        }
    }

    try:
        result = subprocess.run(['uci', 'show', 'openwrt-reporter'],
                                capture_output=True, text=True)
        if result.returncode != 0:
            if VERBOSE: print("[WARN] UCI config not found, using defaults")
            return get_default_config()

        for line in result.stdout.strip().split('\n'):
            if '=' not in line:
                continue
            key, raw = line.split('=', 1)
            value = parse_uci_value(raw)

            if VERBOSE: print(f"[DEBUG] Parsing UCI: {key} = {value}")

            parts = key.split('.')
            if len(parts) < 3:
                # Section definition line, e.g. openwrt-reporter.wan=interface
                continue
            section, attr = parts[1], parts[2]

            if section == 'global':
                if attr == 'enabled':
                    config['enabled'] = as_bool(value)
                elif attr == 'verbose':
                    if not VERBOSE:  # CLI overrides
                        config['verbose'] = as_bool(value)
                elif attr in ('ping_interval', 'ping_count', 'dns_interval'):
                    config['global'][attr] = int(value)
                elif attr == 'dns_check':
                    config['global'][attr] = as_bool(value)
                else:
                    config['global'][attr] = value
            elif section == 'mqtt':
                if attr == 'port':
                    config['mqtt']['port'] = int(value)
                else:
                    config['mqtt'][attr] = value
            else:
                # Interface config: openwrt-reporter.wan.enabled
                iface_config = None
                for iface in config['interfaces']['base'] + config['interfaces']['virtual']:
                    if iface.get('section') == section:
                        iface_config = iface
                        break

                if not iface_config:
                    iface_config = {'section': section, 'name': section, 'enabled': True, 'type': 'base'}
                    config['interfaces']['base'].append(iface_config)

                if attr == 'enabled':
                    iface_config['enabled'] = as_bool(value)
                elif attr == 'type':
                    # Move to correct list if type changed
                    if iface_config in config['interfaces']['base'] and value == 'virtual':
                        config['interfaces']['base'].remove(iface_config)
                        config['interfaces']['virtual'].append(iface_config)
                    elif iface_config in config['interfaces']['virtual'] and value == 'base':
                        config['interfaces']['virtual'].remove(iface_config)
                        config['interfaces']['base'].append(iface_config)
                    iface_config['type'] = value
                elif attr in ('monitor_ipv4', 'monitor_ipv6', 'ping'):
                    iface_config[attr] = as_bool(value)
                elif attr == 'ping_target':
                    iface_config['ping_target'] = as_list(value)
                else:
                    iface_config[attr] = value

    except Exception as e:
        if VERBOSE: print(f"[WARN] Failed to load UCI config: {e}")
        return get_default_config()

    # Filter enabled interfaces
    config['interfaces']['base'] = [i for i in config['interfaces']['base'] if i.get('enabled', True)]
    config['interfaces']['virtual'] = [i for i in config['interfaces']['virtual'] if i.get('enabled', True)]

    # If no interfaces configured, use defaults
    if not config['interfaces']['base'] and not config['interfaces']['virtual']:
        default = get_default_config()
        default['mqtt'] = config['mqtt']
        default['global'] = config['global']
        return default

    return config


def get_default_config():
    """Default configuration fallback"""
    return {
        'enabled': True,
        'verbose': VERBOSE,
        'global': dict(DEFAULT_GLOBAL),
        'mqtt': {
            'host': 'mqtt.lan',
            'port': 1883,
            'username': '',
            'password': '',
            'base_topic': 'openwrt',
            'discovery_prefix': 'homeassistant'
        },
        'interfaces': {
            'base': [
                {'name': 'wan', 'label': 'Wan', 'enabled': True, 'monitor_ipv4': True, 'monitor_ipv6': False},
            ],
            'virtual': [
                {'name': 'wan6', 'label': 'Wan6', 'enabled': True, 'monitor_ipv4': False, 'monitor_ipv6': True}
            ]
        }
    }


def ping_targets_for(iface_config, virtual):
    """Ping targets of an interface: UCI list ping_target, or defaults by IP family"""
    if not iface_config.get('ping', True):
        return []
    if 'ping_target' in iface_config:
        return iface_config['ping_target']
    if virtual:
        return list(DEFAULT_PING_V6) if iface_config.get('monitor_ipv6', True) else []
    return list(DEFAULT_PING_V4) if iface_config.get('monitor_ipv4', True) else []


# Load configuration
CONFIG = load_uci_config()

VERBOSE = CONFIG['verbose']  # Update VERBOSE from config
GLOBAL = CONFIG['global']

# Build interface lists from config
BASE_INTERFACES = [i['name'] for i in CONFIG['interfaces']['base']]
VIRTUAL_INTERFACES = [i['name'] for i in CONFIG['interfaces']['virtual']]
ALL_INTERFACES = BASE_INTERFACES + VIRTUAL_INTERFACES

# Build interface labels
INTERFACE_LABELS = {}
for iface in CONFIG['interfaces']['base'] + CONFIG['interfaces']['virtual']:
    INTERFACE_LABELS[iface['name']] = iface.get('label', iface['name'].upper())

# Ping targets per interface
PING_TARGETS = {}
for iface in CONFIG['interfaces']['base']:
    PING_TARGETS[iface['name']] = ping_targets_for(iface, virtual=False)
for iface in CONFIG['interfaces']['virtual']:
    PING_TARGETS[iface['name']] = ping_targets_for(iface, virtual=True)

# Show configuration and exit if requested
if SHOW_CONFIG:
    print(f"=== OpenWRT MQTT Reporter {VERSION} Configuration ===")
    print()
    print(f"Service enabled: {CONFIG['enabled']}")
    print(f"Verbose logging: {CONFIG['verbose']}")
    print()
    print("MQTT Configuration:")
    print(f"  Host: {CONFIG['mqtt']['host']}")
    print(f"  Port: {CONFIG['mqtt']['port']}")
    print(f"  Username: {CONFIG['mqtt']['username'] or '(none)'}")
    print(f"  Password: {'***' if CONFIG['mqtt']['password'] else '(none)'}")
    print(f"  Base topic: {CONFIG['mqtt']['base_topic']}")
    print(f"  Discovery prefix: {CONFIG['mqtt']['discovery_prefix']}")
    print()
    print("Diagnostics:")
    print(f"  Ping interval: {GLOBAL['ping_interval']} s, {GLOBAL['ping_count']} packets")
    print(f"  DNS check: {GLOBAL['dns_check']} (*.{GLOBAL['dns_check_domain']}, every {GLOBAL['dns_interval']} s)")
    print()
    for title, key in (("Base Interfaces", 'base'), ("Virtual Interfaces", 'virtual')):
        print(f"{title}:")
        if CONFIG['interfaces'][key]:
            for iface in CONFIG['interfaces'][key]:
                targets = ', '.join(PING_TARGETS.get(iface['name'], [])) or '(none)'
                print(f"  {iface['name']}: {iface.get('label', 'N/A')} "
                      f"(IPv4:{iface.get('monitor_ipv4', key == 'base')}, IPv6:{iface.get('monitor_ipv6', key == 'virtual')}) "
                      f"ping: {targets}")
        else:
            print("  (none)")
        print()
    print("All monitored interfaces:", ', '.join(ALL_INTERFACES) if ALL_INTERFACES else '(none)')
    print()
    sys.exit(0)

if not CONFIG['enabled']:
    print("[INFO] OpenWRT Reporter is disabled in configuration")
    sys.exit(0)

# Apply configuration
MQTT_HOST = CONFIG['mqtt']['host']
MQTT_PORT = CONFIG['mqtt']['port']
MQTT_USERNAME = CONFIG['mqtt']['username']
MQTT_PASSWORD = CONFIG['mqtt']['password']
BASE_TOPIC = CONFIG['mqtt']['base_topic']
DISCOVERY_PREFIX = CONFIG['mqtt']['discovery_prefix']

# One availability topic for everything, backed by the MQTT last will:
# if the router or the script dies, the broker marks all entities unavailable.
AVAILABILITY_TOPIC = f"{BASE_TOPIC}/availability"

# Thread safety
mqtt_lock = threading.Lock()
stats_lock = threading.Lock()

client = mqtt.Client()

# Set authentication if provided
if MQTT_USERNAME:
    client.username_pw_set(MQTT_USERNAME, MQTT_PASSWORD)

client.will_set(AVAILABILITY_TOPIC, "offline", retain=True)


# --- Utilities ---
def log(msg):
    if VERBOSE: print(msg, flush=True)


def safe_publish(topic, payload, retain=False):
    """Thread-safe MQTT publish"""
    with mqtt_lock:
        try:
            client.publish(topic, payload, retain=retain)
        except Exception as e:
            log(f"[ERROR] Failed to publish to {topic}: {e}")


def run_cmd(cmd):
    try:
        return subprocess.check_output(cmd, shell=True, stderr=subprocess.STDOUT).decode().strip()
    except subprocess.CalledProcessError as e:
        log(f"[ERROR] {cmd} → {e.output.decode().strip()}")
        return "unavailable"


def ubus_call(path, method, args=None):
    try:
        out = subprocess.check_output(
            ['ubus', 'call', path, method, json.dumps(args or {})],
            stderr=subprocess.STDOUT, timeout=10)
        return json.loads(out.decode() or '{}')
    except Exception as e:
        log(f"[ERROR] ubus call {path} {method}: {e}")
        return {}


def ubus_status(interface):
    return ubus_call(f"network.interface.{interface}", "status")


def get_interface_device(interface):
    return ubus_status(interface).get("l3_device", "")


def get_ip(interface, version="ipv4"):
    key = "ipv4-address" if version == "ipv4" else "ipv6-address"
    status = ubus_status(interface)
    addrs = status.get(key, [])
    if not isinstance(addrs, list):
        log(f"[WARN] {interface} {version} address list is not a list: {addrs}")
        return "unavailable"
    for item in addrs:
        if isinstance(item, dict) and "address" in item:
            return item["address"]
    log(f"[WARN] {interface} {version} address not found in: {addrs}")
    return "unavailable"


def get_gateway(status, ipv6=False):
    """Default-route next hop of an interface from its ubus status"""
    default = '::' if ipv6 else '0.0.0.0'
    for route in status.get('route', []) or []:
        if route.get('target') == default and route.get('mask') == 0:
            nexthop = route.get('nexthop')
            if nexthop and nexthop != default:
                return nexthop
    return None


def get_operstate(dev):
    try:
        with open(f"/sys/class/net/{dev}/operstate") as f:
            return f.read().strip().lower() or "unavailable"
    except Exception:
        return "unavailable"


def get_bytes(dev, direction):
    try:
        with open(f"/sys/class/net/{dev}/statistics/{direction}_bytes") as f:
            return int(f.read().strip())
    except Exception as e:
        log(f"[WARN] Failed to read {direction}_bytes for {dev}: {e}")
        return "unavailable"


def get_mwan_interfaces():
    """mwan3 per-interface state via ubus (much cheaper than parsing `mwan3 status`)"""
    return ubus_call("mwan3", "status", {"section": "interfaces"}).get("interfaces", {})


def get_active_mwan():
    """Interface that mwan3 currently sends IPv4 traffic through (highest share in the first used policy)"""
    policies = ubus_call("mwan3", "status", {"section": "policies"}).get("policies", {})
    for members in (policies.get("ipv4") or {}).values():
        if members:
            best = max(members, key=lambda m: m.get("percent", 0))
            return best.get("interface", "unknown")
    return "unknown"


def target_slug(target):
    return 'gateway' if target == 'gateway' else re.sub(r'[^0-9a-zA-Z]+', '_', target).strip('_')


def target_label(target):
    return 'brána' if target == 'gateway' else target


PING_STATS_RE = re.compile(r'(\d+) packets transmitted, (\d+) (?:packets )?received')
PING_RTT_RE = re.compile(r'(?:round-trip|rtt) min/avg/max(?:/mdev)? = [\d.]+/([\d.]+)/')


def ping(dev, target, ipv6, count):
    """Ping target out of a specific device. Returns (loss %, avg latency ms or None)"""
    cmd = ['ping', '-q', '-c', str(count), '-W', '1', '-w', str(count + 2), '-I', dev]
    if ipv6:
        cmd.insert(1, '-6')
    cmd.append(target)
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=count + 5).stdout
    except Exception as e:
        log(f"[ERROR] ping {target} via {dev}: {e}")
        return 100.0, None
    stats = PING_STATS_RE.search(out)
    if not stats or int(stats.group(1)) == 0:
        return 100.0, None
    sent, received = int(stats.group(1)), int(stats.group(2))
    loss = round(100.0 * (sent - received) / sent, 1)
    rtt = PING_RTT_RE.search(out)
    latency = round(float(rtt.group(1)), 1) if (rtt and received) else None
    return loss, latency


# --- Discovery ---
def device_info(iface):
    label = INTERFACE_LABELS.get(iface, iface.upper())
    return {
        "identifiers": [f"{BASE_TOPIC}_{iface}"],
        "name": f"{label} Interface",
        "manufacturer": "OpenWRT",
        "model": "MWAN3 Reporter",
        "sw_version": VERSION,
        "suggested_area": "Network",
    }


def entity_base(unique_key, name, state_topic, icon, device):
    return {
        "availability_topic": AVAILABILITY_TOPIC,
        "payload_available": "online",
        "payload_not_available": "offline",
        "name": name,
        "state_topic": state_topic,
        "icon": icon,
        "unique_id": f"{BASE_TOPIC}_{unique_key}",
        "device": device,
    }


def publish_binary_sensor(iface, key, name, payload_on, payload_off, icon, attributes_topic=None):
    payload = entity_base(f"{iface}_{key}", name, f"{BASE_TOPIC}/{iface}/{key}", icon, device_info(iface))
    payload.update({
        "payload_on": payload_on,
        "payload_off": payload_off,
        "device_class": "connectivity",
    })
    if attributes_topic:
        payload["json_attributes_topic"] = attributes_topic
    safe_publish(
        f"{DISCOVERY_PREFIX}/binary_sensor/{BASE_TOPIC}_{iface}_{key}/config",
        json.dumps(payload), retain=True
    )


def publish_sensor(iface, key, name, unit, device_class, icon, state_class=None):
    payload = entity_base(f"{iface}_{key}", name, f"{BASE_TOPIC}/{iface}/{key}", icon, device_info(iface))
    if unit:
        payload["unit_of_measurement"] = unit
    if device_class:
        payload["device_class"] = device_class
    if state_class:
        payload["state_class"] = state_class
    safe_publish(
        f"{DISCOVERY_PREFIX}/sensor/{BASE_TOPIC}_{iface}_{key}/config",
        json.dumps(payload), retain=True
    )


def publish_ping_discovery(iface):
    for target in PING_TARGETS.get(iface, []):
        slug, label = target_slug(target), target_label(target)
        publish_binary_sensor(iface, f"ping_{slug}_ok", f"Ping {label}",
                              "ON", "OFF", "mdi:lan-pending")
        publish_sensor(iface, f"ping_{slug}_latency", f"Ping {label} odezva",
                       "ms", "duration", "mdi:timer-outline", "measurement")
        publish_sensor(iface, f"ping_{slug}_loss", f"Ping {label} ztrátovost",
                       "%", None, "mdi:package-variant-remove", "measurement")


def mwan_device_info():
    lan_ip = get_ip("lan", "ipv4")
    info = {
        "identifiers": [f"{BASE_TOPIC}_mwan3"],
        "name": "MWAN3 Load Balancer",
        "manufacturer": "OpenWRT",
        "model": "MWAN3 Reporter",
        "sw_version": VERSION,
        "suggested_area": "Network",
    }
    if lan_ip != "unavailable":
        info["configuration_url"] = f"http://{lan_ip}/"
    return info


def publish_discovery():
    for iface in BASE_INTERFACES:
        publish_binary_sensor(iface, "status", "MWAN Stav", "online", "offline", "mdi:wan",
                              attributes_topic=f"{BASE_TOPIC}/{iface}/mwan3")
        publish_binary_sensor(iface, "link_status", "Link Stav", "up", "down", "mdi:lan-connect")
        for d in ["rx", "tx"]:
            publish_sensor(iface, f"{d}_bytes", f"{d.upper()} Bytes", "B", "data_size", "mdi:counter",
                           "total_increasing")
            publish_sensor(iface, f"{d}_rate", f"{d.upper()} Rate", "B/s", "data_rate", "mdi:speedometer",
                           "measurement")
        publish_sensor(iface, "ipv4", "IPv4", None, None, "mdi:ip")
        publish_ping_discovery(iface)
    for iface in VIRTUAL_INTERFACES:
        publish_binary_sensor(iface, "status", "Stav", "online", "offline", "mdi:wan",
                              attributes_topic=f"{BASE_TOPIC}/{iface}/mwan3")
        publish_sensor(iface, "ipv6", "IPv6", None, None, "mdi:ip")
        publish_ping_discovery(iface)

    # MWAN3 sensors s vlastním device
    mwan_device = mwan_device_info()
    labels = [INTERFACE_LABELS.get(i, i) for i in BASE_INTERFACES]

    safe_publish(
        f"{DISCOVERY_PREFIX}/sensor/{BASE_TOPIC}_mwan3_active/config",
        json.dumps({
            **entity_base("mwan3_active", "Aktivní WAN", f"{BASE_TOPIC}/mwan3/active", "mdi:network", mwan_device),
            "device_class": "enum",
            "options": BASE_INTERFACES + ["unknown"],
        }), retain=True
    )

    safe_publish(
        f"{DISCOVERY_PREFIX}/sensor/{BASE_TOPIC}_mwan3_active_name/config",
        json.dumps({
            **entity_base("mwan3_active_name", "Aktivní WAN Název", f"{BASE_TOPIC}/mwan3/active_name", "mdi:wan",
                          mwan_device),
            "device_class": "enum",
            "options": list(dict.fromkeys(labels)) + ["unknown"],
        }), retain=True
    )

    if GLOBAL['dns_check']:
        safe_publish(
            f"{DISCOVERY_PREFIX}/binary_sensor/{BASE_TOPIC}_mwan3_dns_ok/config",
            json.dumps({
                **entity_base("mwan3_dns_ok", "DNS", f"{BASE_TOPIC}/mwan3/dns_ok", "mdi:dns", mwan_device),
                "payload_on": "ON",
                "payload_off": "OFF",
                "device_class": "connectivity",
            }), retain=True
        )
        safe_publish(
            f"{DISCOVERY_PREFIX}/sensor/{BASE_TOPIC}_mwan3_dns_latency/config",
            json.dumps({
                **entity_base("mwan3_dns_latency", "DNS odezva", f"{BASE_TOPIC}/mwan3/dns_latency",
                              "mdi:timer-outline", mwan_device),
                "unit_of_measurement": "ms",
                "device_class": "duration",
                "state_class": "measurement",
            }), retain=True
        )


def clear_legacy_availability():
    """Up to 1.0.x every interface had its own retained availability topic; drop those."""
    for iface in ALL_INTERFACES:
        safe_publish(f"{BASE_TOPIC}/{iface}/availability", "", retain=True)
    safe_publish(f"{BASE_TOPIC}/mwan3/availability", "", retain=True)


def on_connect(client, userdata, flags, rc):
    if rc != 0:
        log(f"[ERROR] MQTT connect failed, rc={rc}")
        return
    log(f"[INFO] Connected to MQTT broker at {MQTT_HOST}:{MQTT_PORT}")
    # Re-announce on every (re)connect, so a restarted broker gets discovery back
    publish_discovery()
    clear_legacy_availability()
    safe_publish(AVAILABILITY_TOPIC, "online", retain=True)


def on_disconnect(client, userdata, rc):
    if rc != 0:
        log(f"[WARN] MQTT disconnected (rc={rc}), reconnecting...")


client.on_connect = on_connect
client.on_disconnect = on_disconnect


# --- Main Loops ---
last_stats = {}


def fast_loop():
    while True:
        now = time.time()
        mwan = get_mwan_interfaces()
        for iface in ALL_INTERFACES:
            info = mwan.get(iface, {})
            if info:
                online = info.get("status") == "online"
            else:
                # Not managed by mwan3: fall back to the link state
                dev = get_interface_device(iface)
                online = bool(dev) and get_operstate(dev) == "up"
            safe_publish(f"{BASE_TOPIC}/{iface}/status", "online" if online else "offline")
            if info:
                safe_publish(f"{BASE_TOPIC}/{iface}/mwan3", json.dumps({
                    "mwan3_status": info.get("status"),
                    "tracking": info.get("tracking"),
                    "score": info.get("score"),
                    "lost": info.get("lost"),
                    "online_s": info.get("online"),
                    "offline_s": info.get("offline"),
                    "track_ip": {t.get("ip"): t.get("status") for t in info.get("track_ip", [])},
                }))

        for iface in BASE_INTERFACES:
            dev = get_interface_device(iface)
            if not dev:
                log(f"[WARN] Skipping {iface}, no l3_device found (interface is likely down)")
                safe_publish(f"{BASE_TOPIC}/{iface}/link_status", "down")
                continue
            safe_publish(f"{BASE_TOPIC}/{iface}/link_status", get_operstate(dev))
            rx, tx = get_bytes(dev, "rx"), get_bytes(dev, "tx")
            if isinstance(rx, int): safe_publish(f"{BASE_TOPIC}/{iface}/rx_bytes", rx)
            if isinstance(tx, int): safe_publish(f"{BASE_TOPIC}/{iface}/tx_bytes", tx)

            with stats_lock:
                if iface in last_stats:
                    elapsed = now - last_stats[iface]["time"]
                    if elapsed > 0 and isinstance(rx, int) and isinstance(tx, int):
                        rx_rate = (rx - last_stats[iface]["rx"]) / elapsed
                        tx_rate = (tx - last_stats[iface]["tx"]) / elapsed
                        # Ignore negative rates (counter reset)
                        if rx_rate >= 0:
                            safe_publish(f"{BASE_TOPIC}/{iface}/rx_rate", round(rx_rate))
                        if tx_rate >= 0:
                            safe_publish(f"{BASE_TOPIC}/{iface}/tx_rate", round(tx_rate))
                if isinstance(rx, int) and isinstance(tx, int):
                    last_stats[iface] = {"rx": rx, "tx": tx, "time": now}

        active = get_active_mwan()
        safe_publish(f"{BASE_TOPIC}/mwan3/active", active)
        safe_publish(f"{BASE_TOPIC}/mwan3/active_name", INTERFACE_LABELS.get(active, active))
        time.sleep(5)


def slow_loop():
    while True:
        # Monitor IPv4 for base interfaces
        for iface_config in CONFIG['interfaces']['base']:
            if iface_config.get('monitor_ipv4', True):
                iface = iface_config['name']
                safe_publish(f"{BASE_TOPIC}/{iface}/ipv4", get_ip(iface, "ipv4") or "unavailable")

        # Monitor IPv6 for virtual interfaces
        for iface_config in CONFIG['interfaces']['virtual']:
            if iface_config.get('monitor_ipv6', True):
                iface = iface_config['name']
                safe_publish(f"{BASE_TOPIC}/{iface}/ipv6", get_ip(iface, "ipv6") or "unavailable")

        # Also monitor IPv6 for base interfaces if configured
        for iface_config in CONFIG['interfaces']['base']:
            if iface_config.get('monitor_ipv6', False):
                iface = iface_config['name']
                safe_publish(f"{BASE_TOPIC}/{iface}/ipv6", get_ip(iface, "ipv6") or "unavailable")

        time.sleep(60)


def ping_loop(iface, target, ipv6):
    """Ping one target out of one interface, forever. One thread per target keeps timing steady."""
    slug = target_slug(target)
    topic = f"{BASE_TOPIC}/{iface}/ping_{slug}"
    while True:
        started = time.time()
        status = ubus_status(iface)
        dev = status.get("l3_device")
        dest = get_gateway(status, ipv6) if target == 'gateway' else target
        if dev and dest and status.get("up"):
            loss, latency = ping(dev, dest, ipv6, GLOBAL['ping_count'])
        else:
            loss, latency = 100.0, None
        log(f"[PING] {iface} {target} ({dest} via {dev}): loss={loss}% latency={latency}")
        safe_publish(f"{topic}_loss", loss)
        # "None" makes an MQTT sensor unknown in Home Assistant
        safe_publish(f"{topic}_latency", "None" if latency is None else latency)
        safe_publish(f"{topic}_ok", "ON" if loss < 100 else "OFF")
        time.sleep(max(1, GLOBAL['ping_interval'] - (time.time() - started)))


def dns_loop():
    """Resolve a random name through the router's own resolver (dnsmasq), so the cache never answers.
    NXDOMAIN is a success: the upstream server answered."""
    while True:
        name = f"{uuid.uuid4().hex[:12]}.{GLOBAL['dns_check_domain']}"
        started = time.time()
        try:
            socket.getaddrinfo(name, None)
            ok = True
        except socket.gaierror as e:
            ok = e.errno in (socket.EAI_NONAME, getattr(socket, 'EAI_NODATA', -5))
        except Exception:
            ok = False
        elapsed_ms = round((time.time() - started) * 1000, 1)
        log(f"[DNS] {name}: ok={ok} {elapsed_ms} ms")
        safe_publish(f"{BASE_TOPIC}/mwan3/dns_ok", "ON" if ok else "OFF")
        safe_publish(f"{BASE_TOPIC}/mwan3/dns_latency", elapsed_ms if ok else "None")
        time.sleep(max(1, GLOBAL['dns_interval'] - (time.time() - started)))


# --- Start ---
def publish_offline():
    log("[INFO] Publishing offline status...")
    safe_publish(AVAILABILITY_TOPIC, "offline", retain=True)
    time.sleep(1)  # Give time for messages to be sent


atexit.register(publish_offline)


def start_thread(target, *args):
    threading.Thread(target=target, args=args, daemon=True).start()


if __name__ == "__main__":
    log(f"[INFO] Starting OpenWRT MQTT Reporter {VERSION}...")
    # Keep trying until the broker is reachable; paho reconnects on its own afterwards
    while True:
        try:
            client.connect(MQTT_HOST, MQTT_PORT, 60)
            break
        except Exception as e:
            print(f"[ERROR] Failed to connect to MQTT broker {MQTT_HOST}:{MQTT_PORT}: {e}, retrying in 30 s",
                  flush=True)
            time.sleep(30)
    client.loop_start()

    start_thread(fast_loop)
    start_thread(slow_loop)
    for iface in BASE_INTERFACES:
        for target in PING_TARGETS.get(iface, []):
            start_thread(ping_loop, iface, target, ':' in target)
    for iface in VIRTUAL_INTERFACES:
        for target in PING_TARGETS.get(iface, []):
            start_thread(ping_loop, iface, target, target == 'gateway' or ':' in target)
    if GLOBAL['dns_check']:
        start_thread(dns_loop)

    try:
        while True:
            time.sleep(60)
    except KeyboardInterrupt:
        log("[INFO] Shutting down...")
        publish_offline()
        client.loop_stop()
        client.disconnect()
