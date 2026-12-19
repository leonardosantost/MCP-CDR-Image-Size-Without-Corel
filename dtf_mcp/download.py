import ipaddress
import socket
import ssl
from pathlib import Path
from time import monotonic
from urllib.parse import urljoin, urlsplit, urlunsplit

import urllib3


class DownloadError(Exception):
    pass


MAX_FILE_BYTES = 50 * 1024 * 1024
TLS_CONTEXT = ssl.create_default_context()
REDIRECTS = {301, 302, 303, 307, 308}


def download(url: str, destination: Path, allowed_hosts: set[str]) -> None:
    deadline = monotonic() + 30
    try:
        for _ in range(5):
            next_url = download_once(url, destination, allowed_hosts, deadline)
            if next_url is None:
                return
            url = next_url
    except (ValueError, OSError, urllib3.exceptions.HTTPError) as error:
        raise DownloadError("Não foi possível baixar o anexo. Verifique se a URL ainda está válida.") from error
    raise DownloadError("O download excedeu o limite de redirecionamentos.")


def download_once(url: str, destination: Path, allowed_hosts: set[str], deadline: float) -> str | None:
    if not url.isascii() or any(ord(char) <= 32 or ord(char) == 127 for char in url):
        raise DownloadError("Use a URL HTTPS original do anexo.")

    parsed = urlsplit(url)
    host = parsed.hostname
    if (
        parsed.scheme != "https"
        or host not in allowed_hosts
        or parsed.port not in (None, 443)
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise DownloadError("A URL do anexo precisa usar HTTPS e um domínio cadastrado em ANEXO_HOSTS.")

    addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    ip_addresses = list(dict.fromkeys(ipaddress.ip_address(address[4][0]) for address in addresses))
    if not ip_addresses or any(not ip.is_global or ip.is_multicast or ip.is_reserved for ip in ip_addresses):
        raise DownloadError("O domínio do anexo precisa resolver somente para endereços públicos.")

    target = urlunsplit(("", "", parsed.path or "/", parsed.query, ""))
    # Conecta no IP aprovado sem uma segunda consulta DNS, mantendo SNI e TLS do domínio.
    response = None
    pool = None
    try:
        for ip in ip_addresses:
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise DownloadError("O download excedeu o tempo limite.")
            pool = urllib3.HTTPSConnectionPool(
                str(ip), port=443, server_hostname=host, assert_hostname=host, ssl_context=TLS_CONTEXT,
            )
            try:
                response = pool.urlopen(
                    "GET", target, headers={"Host": host, "Accept-Encoding": "identity"},
                    timeout=urllib3.Timeout(connect=min(3, remaining), read=min(8, remaining)),
                    preload_content=False, redirect=False, retries=False, decode_content=False,
                )
            except (urllib3.exceptions.ConnectTimeoutError, urllib3.exceptions.NewConnectionError):
                pool.close()
                continue
            break

        if response is None:
            raise DownloadError("Não foi possível conectar ao domínio do anexo.")
        if response.status in REDIRECTS and response.headers.get("Location"):
            return urljoin(url, response.headers["Location"])
        if response.status != 200:
            raise DownloadError(f"O servidor do arquivo respondeu HTTP {response.status}. Use o link original válido.")
        if response.headers.get("Content-Encoding", "identity").lower() != "identity":
            raise DownloadError("O servidor do arquivo precisa entregar o anexo original sem compressão HTTP.")
        if int(response.headers.get("Content-Length") or 0) > MAX_FILE_BYTES:
            raise DownloadError("O anexo ultrapassa o limite de 50 MiB.")

        total = 0
        with destination.open("wb") as output:
            for chunk in iter(lambda: response.read1(64 * 1024), b""):
                total += len(chunk)
                if total > MAX_FILE_BYTES:
                    raise DownloadError("O anexo ultrapassa o limite de 50 MiB.")
                if monotonic() > deadline:
                    raise DownloadError("O download excedeu o tempo limite.")
                output.write(chunk)
        return None
    finally:
        if response is not None:
            response.close()
        if pool is not None:
            pool.close()
