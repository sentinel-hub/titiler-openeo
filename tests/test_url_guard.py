"""Tests for `titiler.openeo.urlguard`, the check on caller-supplied locations."""

import socket

import pystac
import pytest

from titiler.openeo import urlguard
from titiler.openeo.errors import ProcessParameterInvalid
from titiler.openeo.urlguard import (
    ITEM_CALLER_SUPPLIED,
    check_url,
    checked_signer,
    stamp_caller_supplied,
)

PUBLIC_V4 = "93.184.215.14"
PUBLIC_V6 = "2606:2800:21f:cb07:6820:80da:af6b:8b2c"

#: Names these tests resolve, so no test makes a real DNS query.
DNS = {
    "public.test": [PUBLIC_V4],
    "v6public.test": [PUBLIC_V6],
    "dual.test": [PUBLIC_V4, "10.0.0.5"],
    "metadata.test": ["169.254.169.254"],
    "localhost": ["127.0.0.1", "::1"],
    "empty.test": [],
}

_real_getaddrinfo = socket.getaddrinfo


def _fake_getaddrinfo(host, port, *args, **kwargs):
    if host in DNS:
        return [
            (
                socket.AF_INET6 if ":" in a else socket.AF_INET,
                socket.SOCK_STREAM,
                socket.IPPROTO_TCP,
                "",
                (a, port or 0),
            )
            for a in DNS[host]
        ]
    # IP literals only: AI_NUMERICHOST never queries DNS, and fails for a name.
    return _real_getaddrinfo(
        host, port, proto=socket.IPPROTO_TCP, flags=socket.AI_NUMERICHOST
    )


@pytest.fixture(autouse=True)
def _mock_dns(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", _fake_getaddrinfo)


@pytest.mark.parametrize(
    "url",
    [
        "https://public.test/a.tif",
        "http://public.test/a.tif",
        "HTTPS://public.test/a.tif",
        "https://public.test:8443/a.tif?x=1#frag",
        "https://v6public.test/a.tif",
        f"https://{PUBLIC_V4}/a.tif",
        f"https://[{PUBLIC_V6}]/a.tif",
        # IPv6 forms that carry a public IPv4 address.
        "https://[::ffff:93.184.215.14]/a.tif",
        "https://[64:ff9b::5db8:d70e]/a.tif",
    ],
)
def test_allows_public_http_urls(url):
    check_url(url)


@pytest.mark.parametrize(
    "url",
    [
        # Not a URL, or not http(s).
        "/etc/passwd",
        "relative/path.tif",
        "file:///etc/passwd",
        "/vsizip//tmp/a.zip/a.tif",
        "/vsicurl/https://public.test/a.tif",
        "/vsis3/bucket/a.tif",
        "s3://bucket/a.tif",
        "gs://bucket/a.tif",
        "az://container/a.tif",
        "ftp://public.test/a.tif",
        "zip+https://public.test/a.zip",
        "https:///etc/passwd",
        "https:public.test/a.tif",
        "",
        None,
        42,
        # Characters parsers disagree on.
        "http://127.0.0.1\\@public.test/a.tif",
        "http://public.test /a.tif",
        "http://public.test/a.tif\n",
        "http://public.test:99999/a.tif",
        # Hosts that are, or resolve to, non-public addresses.
        "http://localhost/",
        "http://127.0.0.1/",
        "http://127.0.0.2:8080/",
        "http://0.0.0.0/",
        "http://[::1]/",
        "http://[::]/",
        "http://10.1.2.3/",
        "http://172.16.0.1/",
        "http://192.168.1.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://metadata.test/latest/meta-data/",
        "http://100.64.0.1/",
        "http://192.0.2.1/",
        "http://[fc00::1]/",
        "http://[fd12:3456::1]/",
        "http://[fe80::1]/",
        "http://[fec0::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://[::ffff:169.254.169.254]/",
        "http://[::127.0.0.1]/",
        "http://[64:ff9b::a00:1]/",
        "http://[2002:a00:1::]/",
        "http://224.0.0.1/",
        "http://[ff0e::1]/",
        "http://240.0.0.1/",
        "http://255.255.255.255/",
        "http://[2001:db8::1]/",
        # Every address must be public, not just one.
        "http://dual.test/",
        # Unresolvable, or resolving to nothing.
        "http://nxdomain.test/",
        "http://empty.test/",
        # The host is what follows the userinfo.
        "http://public.test@127.0.0.1/",
    ],
)
def test_rejects(url):
    with pytest.raises(ProcessParameterInvalid):
        check_url(url)


def test_rejection_is_a_400_naming_only_the_url():
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        check_url("http://metadata.test/latest/meta-data/")
    assert excinfo.value.status_code == 400
    assert "http://metadata.test/latest/meta-data/" in excinfo.value.message
    assert "169.254" not in excinfo.value.message


def test_resolves_with_the_url_port(monkeypatch):
    seen = []
    monkeypatch.setattr(
        urlguard, "_addresses", lambda host, port: seen.append((host, port)) or []
    )
    with pytest.raises(ProcessParameterInvalid):
        check_url("https://public.test:8443/a.tif")
    assert seen == [("public.test", 8443)]


def _item(properties=None):
    return pystac.Item(
        id="i",
        geometry=None,
        bbox=None,
        datetime=pystac.utils.str_to_datetime("2021-01-01T00:00:00Z"),
        properties=properties or {},
    )


def test_stamp_marks_dicts_and_items_and_overrides_the_caller():
    as_dict = stamp_caller_supplied({"properties": {ITEM_CALLER_SUPPLIED: False}})
    assert as_dict["properties"][ITEM_CALLER_SUPPLIED] is True
    assert stamp_caller_supplied({})["properties"][ITEM_CALLER_SUPPLIED] is True
    assert stamp_caller_supplied(_item()).properties[ITEM_CALLER_SUPPLIED] is True


def test_checked_signer_leaves_unstamped_items_alone():
    def sign(href):
        return href + "?sig=x"

    assert checked_signer(_item(), None) is None
    assert checked_signer(_item(), sign) is sign
    assert checked_signer({"properties": {}}, sign) is sign


def test_checked_signer_checks_before_signing():
    signed = []

    def sign(href):
        signed.append(href)
        return href + "?sig=secret"

    check = checked_signer(stamp_caller_supplied(_item()), sign)
    assert check("https://public.test/a.tif") == "https://public.test/a.tif?sig=secret"

    with pytest.raises(ProcessParameterInvalid) as excinfo:
        check("s3://bucket/a.tif")
    assert "secret" not in excinfo.value.message
    assert signed == ["https://public.test/a.tif"]


def test_checked_signer_without_signer_returns_the_href():
    check = checked_signer(stamp_caller_supplied({"properties": {}}), None)
    assert check("https://public.test/a.tif") == "https://public.test/a.tif"
    with pytest.raises(ProcessParameterInvalid):
        check("/etc/passwd")


@pytest.mark.parametrize(
    "url, libc_answer",
    [
        # libcurl reads each as 127.0.0.1 or 10.0.0.1; libc may answer a
        # public address (macOS reads 0177.0.0.1 as 177.0.0.1).
        ("http://0177.0.0.1/a.tif", "177.0.0.1"),
        ("http://012.0.0.1/a.tif", "12.0.0.1"),
        ("http://0x7f.0.0.1/a.tif", PUBLIC_V4),
        ("http://2130706433/a.tif", PUBLIC_V4),
        ("http://127.1/a.tif", PUBLIC_V4),
    ],
)
def test_rejects_ipv4_forms_libc_and_libcurl_may_disagree_on(
    monkeypatch, url, libc_answer
):
    def getaddrinfo(host, port, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (libc_answer, port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    with pytest.raises(ProcessParameterInvalid):
        check_url(url)


@pytest.mark.parametrize("host", ["1.0x.example", "2024.example", "a1.test"])
def test_allows_names_that_only_contain_a_number(monkeypatch, host):
    monkeypatch.setitem(DNS, host, [PUBLIC_V4])
    check_url(f"https://{host}/a.tif")
