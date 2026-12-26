"""Read the directory of a remote ZIP using bounded, validator-checked requests."""

import io
import zipfile

from transfer import (_CONTENT_RANGE, _TIMEOUT, _encoding, _length, _opener, _probe_http,
                      _request, _same_response, _stop_check)


class RemoteDirectory(io.RawIOBase):
    def __init__(self, url, options, stop):
        self.info, probe_response = _probe_http(url, options, stop)
        if probe_response is not None:
            probe_response.close()
        if not self.info.total or not self.info.ranges or not self.info.validator:
            raise ValueError('ZIP preview requires a server that supports byte ranges and a stable file validator.')
        self.origin_url = url
        self.url, self.options, self.stop = self.info.resolved_url or url, options, stop
        self.opener = _opener(options)
        self.offset = 0
        self.budget = 3 * 1024 * 1024

    def tell(self):
        return self.offset

    def seek(self, offset, whence=0):
        origin = (0, self.offset, self.info.total)[whence]
        if origin + offset < 0:
            raise OSError('Invalid ZIP offset.')
        self.offset = origin + offset
        return self.offset

    def read(self, size=-1):
        _stop_check(self.stop)
        remaining = self.info.total - self.offset
        count = min(size, remaining) if size >= 0 else remaining
        if count <= 0:
            return b''
        if count > self.budget:
            raise ValueError('The ZIP directory exceeds the 3 MiB preview limit.')
        self.budget -= count
        first, last = self.offset, self.offset + count - 1
        headers = {'Range': f'bytes={first}-{last}', 'If-Range': self.info.validator}
        request = _request(self.url, self.options, headers, origin_url=self.origin_url)
        with self.opener.open(request, timeout=_TIMEOUT) as response:
            actual = _CONTENT_RANGE.fullmatch(response.headers.get('Content-Range', ''))
            if (response.status != 206 or not actual or tuple(map(int, actual.groups())) != (first, last, self.info.total)
                    or _length(response.headers) not in (None, count)):
                raise ValueError('The server changed the archive or declined the requested byte range.')
            _encoding(response.headers)
            _same_response(self.info, response, require_validator=True)
            data = response.read(count + 1)
        if len(data) != count:
            raise ValueError('The ZIP directory was incomplete.')
        self.offset += count
        return data


def archive_entries(url, options, stop):
    with RemoteDirectory(url, options, stop) as remote, zipfile.ZipFile(remote) as archive:
        entries = archive.infolist()
        if len(entries) > 10000:
            raise ValueError('This archive exceeds the 10,000-entry preview limit.')
        return [(item.filename, item.file_size, item.compress_size) for item in entries]
