"""Separate authenticated API requests from untrusted image downloads."""
import http.client
import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request


class UnsafeDownload(ValueError):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _public_address(host: str, port: int):
    addresses = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    if not addresses:
        raise OSError("No address")
    for family, _, _, _, address in addresses:
        ip = ipaddress.ip_address(address[0])
        if not ip.is_global or ip.is_multicast or getattr(ip, "ipv4_mapped", None):
            raise UnsafeDownload
    return addresses[0]


class _DownloadConnection(http.client.HTTPSConnection):
    def connect(self):
        if self._tunnel_host:
            # The configured HTTPS proxy controls final DNS for its CONNECT tunnel.
            _public_address(self._tunnel_host, self._tunnel_port)
            return super().connect()
        # Pin the approved IP to the connection. TLS still authenticates the URL hostname.
        family, kind, proto, _, address = _public_address(self.host, self.port)
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(self.timeout)
            sock.connect(address)
            self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
        except BaseException:
            sock.close()
            raise


class _DownloadHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_DownloadConnection, req)


def _check_download(url: str) -> None:
    try:
        parts = urllib.parse.urlsplit(url)
        if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                or parts.port not in (None, 443) or "\\" in parts.netloc
                or any(ord(char) <= 32 for char in url)):
            raise UnsafeDownload
    except ValueError as exc:
        raise UnsafeDownload from exc


def open_api(request, *, timeout):
    return urllib.request.build_opener(_NoRedirect()).open(request, timeout=timeout)


def open_download(request, *, timeout):
    # urllib's default redirects drain the *entire* body before checking the next URL.
    opener = urllib.request.build_opener(
        _DownloadHandler(), _NoRedirect()
    )
    for hop in range(5):
        _check_download(request.full_url)
        try:
            return opener.open(request, timeout=timeout)
        except urllib.error.HTTPError as exc:
            if exc.code not in (301, 302, 303, 307, 308):
                raise
            with exc:
                location = exc.headers.get("Location")
                if not location or hop == 4:
                    raise UnsafeDownload from exc
                request = urllib.request.Request(
                    urllib.parse.urljoin(request.full_url, location),
                    headers={"Accept": "image/*", "User-Agent": request.get_header("User-agent", "")},
                )
