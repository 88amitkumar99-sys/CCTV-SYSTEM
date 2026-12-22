"""Tiny ONVIF client: WS-Discovery search + GetCapabilities / GetProfiles / GetStreamUri.
Pure standard library + requests (no heavy onvif packages on the Pi)."""
import base64
import hashlib
import os
import re
import select
import socket
import subprocess
import time
import uuid
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from urllib.parse import quote, urlparse

import requests

from .util import mask

COMMON_PORTS = [80, 8000, 8080, 2020, 8899, 554]
NS_ENV = "http://www.w3.org/2003/05/soap-envelope"


class OnvifError(Exception):
    pass


# ------------------------------------------------------------------ discovery
def _local_ipv4s():
    ips = []
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 4 and not parts[1].startswith(("lo", "docker", "veth")):
                ips.append(parts[3].split("/")[0])
    except (OSError, subprocess.SubprocessError):
        pass
    return [i for i in ips if not i.startswith("127.")] or [""]


_PROBE = """<?xml version="1.0" encoding="UTF-8"?>
<e:Envelope xmlns:e="http://www.w3.org/2003/05/soap-envelope"
 xmlns:w="http://schemas.xmlsoap.org/ws/2004/08/addressing"
 xmlns:d="http://schemas.xmlsoap.org/ws/2005/04/discovery"
 xmlns:dn="http://www.onvif.org/ver10/network/wsdl">
<e:Header><w:MessageID>uuid:{mid}</w:MessageID>
<w:To e:mustUnderstand="true">urn:schemas-xmlsoap-org:ws:2005:04:discovery</w:To>
<w:Action e:mustUnderstand="true">http://schemas.xmlsoap.org/ws/2005/04/discovery/Probe</w:Action></e:Header>
<e:Body><d:Probe><d:Types>dn:NetworkVideoTransmitter</d:Types></d:Probe></e:Body></e:Envelope>"""


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def discover(timeout=4.0):
    """Search the LAN for ONVIF cameras (WS-Discovery). Returns a list of dicts."""
    found = {}
    socks = []
    for ip in _local_ipv4s():
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 4)
            if ip:
                s.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_IF, socket.inet_aton(ip))
                s.bind((ip, 0))
            s.sendto(_PROBE.format(mid=uuid.uuid4()).encode(), ("239.255.255.250", 3702))
            socks.append(s)
        except OSError:
            continue
    end = time.time() + timeout
    while socks and time.time() < end:
        ready, _, _ = select.select(socks, [], [], 0.3)
        for s in ready:
            try:
                data, addr = s.recvfrom(65535)
            except OSError:
                continue
            cam = _parse_probe_match(data)
            if cam:
                cam["ip"] = cam.get("ip") or addr[0]
                found[cam["ip"]] = cam
    for s in socks:
        s.close()
    return sorted(found.values(), key=lambda c: tuple(int(p) for p in c["ip"].split(".")) if
                  re.fullmatch(r"\d+\.\d+\.\d+\.\d+", c["ip"]) else (0,))


def _parse_probe_match(data):
    try:
        root = ET.fromstring(data)
    except ET.ParseError:
        return None
    xaddrs, scopes = "", ""
    for el in root.iter():
        n = _local(el.tag)
        if n == "XAddrs" and el.text:
            xaddrs = el.text.strip()
        elif n == "Scopes" and el.text:
            scopes = el.text
    if not xaddrs:
        return None
    url = next((u for u in xaddrs.split() if u.startswith("http")), "")
    p = urlparse(url)
    name = hardware = ""
    for sc in scopes.split():
        if "/name/" in sc:
            name = sc.split("/name/", 1)[1]
        elif "/hardware/" in sc:
            hardware = sc.split("/hardware/", 1)[1]
    from urllib.parse import unquote
    return {"ip": p.hostname or "", "port": p.port or 80, "xaddr": url,
            "name": unquote(name), "hardware": unquote(hardware)}


# ------------------------------------------------------------------ SOAP
def _security(user, password, digest=True):
    if not user:
        return ""
    if digest:
        nonce = os.urandom(16)
        created = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        d = base64.b64encode(hashlib.sha1(nonce + created.encode() + (password or "").encode()).digest()).decode()
        pw = (f'<wsse:Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-'
              f'profile-1.0#PasswordDigest">{d}</wsse:Password>'
              f'<wsse:Nonce EncodingType="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-soap-message-'
              f'security-1.0#Base64Binary">{base64.b64encode(nonce).decode()}</wsse:Nonce>'
              f'<wsu:Created>{created}</wsu:Created>')
    else:
        pw = (f'<wsse:Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-'
              f'profile-1.0#PasswordText">{_esc(password or "")}</wsse:Password>')
    return ('<s:Header><wsse:Security s:mustUnderstand="1" '
            'xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd" '
            'xmlns:wsu="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
            f'<wsse:UsernameToken><wsse:Username>{_esc(user)}</wsse:Username>{pw}</wsse:UsernameToken>'
            '</wsse:Security></s:Header>')


def _esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _soap(url, body, user="", password="", timeout=6):
    last = None
    modes = [True, False] if user else [True]
    for digest in modes:
        env = (f'<?xml version="1.0" encoding="utf-8"?><s:Envelope xmlns:s="{NS_ENV}" '
               f'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" '
               f'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
               f'xmlns:tt="http://www.onvif.org/ver10/schema">{_security(user, password, digest)}'
               f'<s:Body>{body}</s:Body></s:Envelope>')
        try:
            r = requests.post(url, data=env.encode("utf-8"), timeout=timeout,
                              headers={"Content-Type": 'application/soap+xml; charset=utf-8'})
        except requests.RequestException as e:
            raise OnvifError(f"Cannot reach camera: {mask(e)}")
        if r.status_code == 401:
            last = OnvifError("Wrong username or password (401)")
            continue
        try:
            root = ET.fromstring(r.content)
        except ET.ParseError:
            last = OnvifError(f"Camera sent an invalid answer (HTTP {r.status_code})")
            continue
        fault = next((el for el in root.iter() if _local(el.tag) == "Fault"), None)
        if fault is not None:
            reason = " ".join((e.text or "").strip() for e in fault.iter() if _local(e.tag) in ("Text", "Reason")
                              and e.text)
            last = OnvifError(reason or "Camera returned a SOAP fault")
            if "auth" in reason.lower() or "sender" in reason.lower():
                continue
            raise last
        return root
    raise last or OnvifError("ONVIF request failed")


def _find_service(host, port, user, password):
    """Return the device-service URL (probing common ports when none is given)."""
    ports = [port] if port else COMMON_PORTS
    err = None
    for p in ports:
        url = f"http://{host}:{p}/onvif/device_service"
        try:
            _soap(url, "<tds:GetSystemDateAndTime/>", "", "", timeout=3)
            return url
        except OnvifError as e:
            err = e
            if "401" in str(e):
                return url
    raise OnvifError(f"No ONVIF service found on {host}" + (f" ({err})" if err else ""))


def _media_url(device_url, user, password):
    try:
        root = _soap(device_url, '<tds:GetCapabilities><tds:Category>Media</tds:Category></tds:GetCapabilities>',
                     user, password)
        for el in root.iter():
            if _local(el.tag) == "Media":
                for c in el:
                    if _local(c.tag) == "XAddr" and c.text:
                        return _fix_host(c.text.strip(), device_url)
    except OnvifError as e:
        if "password" in str(e).lower():
            raise
    return device_url


def _fix_host(url, ref_url):
    """Some cameras report an internal IP. Always talk to the host we were given."""
    u, r = urlparse(url), urlparse(ref_url)
    if u.hostname != r.hostname:
        return url.replace(u.netloc, f"{r.hostname}:{u.port or 80}")
    return url


def get_profiles(host, port=None, user="", password=""):
    """Connect and list media profiles. Returns {device_url, media_url, profiles:[...]}."""
    host = host.strip()
    if ":" in host and not port:
        host, _, p = host.partition(":")
        port = int(p) if p.isdigit() else None
    device = _find_service(host, int(port) if port else None, user, password)
    media = _media_url(device, user, password)
    root = _soap(media, "<trt:GetProfiles/>", user, password)
    profiles = []
    for el in root.iter():
        if _local(el.tag) == "Profiles" and el.get("token"):
            prof = {"token": el.get("token"), "name": "", "width": 0, "height": 0, "encoding": ""}
            for c in el.iter():
                n = _local(c.tag)
                if n == "Name" and not prof["name"] and c.text:
                    prof["name"] = c.text
                elif n == "Width" and not prof["width"] and (c.text or "").isdigit():
                    prof["width"] = int(c.text)
                elif n == "Height" and not prof["height"] and (c.text or "").isdigit():
                    prof["height"] = int(c.text)
                elif n == "Encoding" and not prof["encoding"] and c.text:
                    prof["encoding"] = c.text
            profiles.append(prof)
    if not profiles:
        raise OnvifError("The camera did not list any media profile")
    return {"device_url": device, "media_url": media, "profiles": profiles}


def get_stream_uri(media_url, token, user="", password=""):
    body = ('<trt:GetStreamUri><trt:StreamSetup><tt:Stream>RTP-Unicast</tt:Stream><tt:Transport>'
            '<tt:Protocol>RTSP</tt:Protocol></tt:Transport></trt:StreamSetup>'
            f'<trt:ProfileToken>{_esc(token)}</trt:ProfileToken></trt:GetStreamUri>')
    root = _soap(media_url, body, user, password)
    for el in root.iter():
        if _local(el.tag) == "Uri" and el.text and el.text.strip().startswith("rtsp"):
            return el.text.strip()
    raise OnvifError("The camera did not return a stream address")


def with_credentials(uri, user, password, host=None):
    """Insert user:password into an rtsp:// URI (and force the camera's real host)."""
    p = urlparse(uri)
    netloc = p.hostname or ""
    if host and netloc != host:
        netloc = host
    if p.port:
        netloc += f":{p.port}"
    if user:
        netloc = f"{quote(user, safe='')}:{quote(password or '', safe='')}@{netloc}"
    return p._replace(netloc=netloc).geturl()


def resolve_rtsp(cfg_onvif):
    """cfg_onvif: {host, port, username, password, profile_token}. Returns a ready-to-use rtsp:// URL."""
    host, port = cfg_onvif["host"], cfg_onvif.get("port") or None
    user, password = cfg_onvif.get("username", ""), cfg_onvif.get("password", "")
    info = get_profiles(host, port, user, password)
    token = cfg_onvif.get("profile_token")
    if token not in [p["token"] for p in info["profiles"]]:
        token = info["profiles"][0]["token"]
    uri = get_stream_uri(info["media_url"], token, user, password)
    return with_credentials(uri, user, password, host=host.partition(":")[0]), info
