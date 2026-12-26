"""Manage credentials explicitly saved by Wayline, scoped to one URL origin."""

import ctypes as ct
from ctypes import wintypes as wt
from urllib.parse import urlsplit


def origin(url):
    if not isinstance(url, str) or any(ord(ch) <= 32 or ord(ch) == 127 for ch in url):
        raise ValueError('Choose an HTTP, HTTPS or FTP origin.')
    parts = urlsplit(url)
    ports = {'http': 80, 'https': 443, 'ftp': 21}
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError('Choose an HTTP, HTTPS or FTP origin with a valid port.') from exc
    if not parts.hostname or parts.scheme not in ports or port == 0:
        raise ValueError('Choose an HTTP, HTTPS or FTP origin.')
    host = parts.hostname.encode('idna').decode('ascii').lower()
    if ':' in host:
        host = '[' + host + ']'
    return f'{parts.scheme}://{host}:{port or ports[parts.scheme]}'


class Credential(ct.Structure):
    _fields_ = [('Flags', wt.DWORD), ('Type', wt.DWORD), ('TargetName', wt.LPWSTR),
                ('Comment', wt.LPWSTR), ('LastWritten', wt.FILETIME), ('CredentialBlobSize', wt.DWORD),
                ('CredentialBlob', ct.c_void_p), ('Persist', wt.DWORD), ('AttributeCount', wt.DWORD),
                ('Attributes', ct.c_void_p), ('TargetAlias', wt.LPWSTR), ('UserName', wt.LPWSTR)]


def _api(name, args):
    fn = getattr(ct.WinDLL('Advapi32', use_last_error=True), name)
    fn.argtypes = args
    fn.restype = wt.BOOL
    return fn


def save(url, username, password):
    key = 'Wayline Downloads/' + origin(url)
    data = password.encode('utf-16-le')
    if len(data) > 2560:
        raise ValueError('The password exceeds the Windows credential size limit.')
    blob = ct.create_string_buffer(data)
    cred = Credential(Type=1, TargetName=key, CredentialBlobSize=len(data), CredentialBlob=ct.addressof(blob),
                      Persist=2, UserName=username)
    try:
        if not _api('CredWriteW', [ct.POINTER(Credential), wt.DWORD])(ct.byref(cred), 0):
            raise ct.WinError(ct.get_last_error())
    finally:
        ct.memset(blob, 0, len(blob))


def load(url):
    pointer = ct.POINTER(Credential)()
    read = _api('CredReadW', [wt.LPCWSTR, wt.DWORD, wt.DWORD, ct.POINTER(ct.POINTER(Credential))])
    if not read('Wayline Downloads/' + origin(url), 1, 0, ct.byref(pointer)):
        code = ct.get_last_error()
        if code == 1168:
            return '', ''
        raise ct.WinError(code)
    try:
        item = pointer.contents
        secret = (ct.string_at(item.CredentialBlob, item.CredentialBlobSize).decode('utf-16-le')
                  if item.CredentialBlob and item.CredentialBlobSize else '')
        return item.UserName or '', secret
    finally:
        cred_free = ct.WinDLL('Advapi32', use_last_error=True).CredFree
        cred_free.argtypes = [ct.c_void_p]
        cred_free.restype = None
        cred_free(pointer)


def forget(url):
    delete = _api('CredDeleteW', [wt.LPCWSTR, wt.DWORD, wt.DWORD])
    if not delete('Wayline Downloads/' + origin(url), 1, 0) and ct.get_last_error() != 1168:
        raise ct.WinError(ct.get_last_error())
