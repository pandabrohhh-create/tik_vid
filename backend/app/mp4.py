"""Read MP4 container metadata without decoding, transcoding or external binaries."""
import io
import struct


def inspect_stream(stream, size):
    result = {}

    def walk(start, end, depth=0):
        if depth > 6:
            return
        offset = start
        while offset + 8 <= end:
            stream.seek(offset)
            header = stream.read(8)
            if len(header) != 8:
                break
            length, kind = struct.unpack('>I4s', header)
            header_size = 8
            if length == 1:
                extended = stream.read(8)
                if len(extended) != 8:
                    break
                length, = struct.unpack('>Q', extended)
                header_size = 16
            if length == 0:
                length = end - offset
            if length < header_size or offset + length > end:
                break
            payload = offset + header_size
            if kind in (b'moov', b'trak', b'mdia'):
                walk(payload, offset + length, depth + 1)
            elif kind == b'tkhd' and length >= header_size + 84:
                stream.seek(offset + length - 8)
                width, height = struct.unpack('>II', stream.read(8))
                width, height = width >> 16, height >> 16
                # Matrix fields immediately precede dimensions (a,b,u,c,d,v,x,y,w).
                stream.seek(offset + length - 44)
                matrix = stream.read(36)
                a, b, _, c, d, *_ = struct.unpack('>9i', matrix)
                if a == 0 and d == 0 and b and c:
                    width, height = height, width
                if width * height > result.get('width', 0) * result.get('height', 0):
                    result.update(width=width, height=height)
            elif kind == b'mvhd':
                stream.seek(payload)
                data = stream.read(min(40, length - header_size))
                if len(data) >= 20:
                    if data[0] == 1 and len(data) >= 32:
                        scale, duration = struct.unpack('>IQ', data[20:32])
                    else:
                        scale, duration = struct.unpack('>II', data[12:20])
                    if scale and duration not in (0, 0xffffffff, 0xffffffffffffffff):
                        result['duration_seconds'] = round(duration / scale, 3)
            offset += length
    walk(0, size)
    return result


def inspect_bytes(data):
    return inspect_stream(io.BytesIO(data), len(data))


def inspect_ranges(prefix, tail, tail_offset, size):
    """Inspect exact file offsets without allocating/downloading the missing mdat."""
    class Ranges:
        position = 0

        def seek(self, offset):
            self.position = offset

        def read(self, count):
            for offset, data in ((0, prefix), (tail_offset, tail)):
                start = self.position - offset
                if 0 <= start < len(data):
                    value = data[start:start + count]
                    self.position += len(value)
                    return value
            return b''
    return inspect_stream(Ranges(), size)


def inspect_file(path):
    with path.open('rb') as stream:
        result = inspect_stream(stream, path.stat().st_size)
    if result.get('duration_seconds'):
        result['bitrate'] = round(path.stat().st_size * 8 / result['duration_seconds'])
    return result
