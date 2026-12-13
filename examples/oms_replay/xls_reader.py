"""Read the OLE2/BIFF8 subset used by OMS exports."""
from collections.abc import Iterator
from math import isfinite
import struct


OLE_MAGIC = bytes.fromhex('D0 CF 11 E0 A1 B1 1A E1')
END, FREE, FAT, DIFAT = 0xfffffffe, 0xffffffff, 0xfffffffd, 0xfffffffc
Table = tuple[str, list[str], list[dict[str, str | None]]]


class XlsReadError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def require(condition: bool, reason: str = 'invalid') -> None:
    if not condition:
        raise XlsReadError(reason)
    else:
        pass


def u16(data: bytes, offset: int = 0) -> int:
    return struct.unpack_from('<H', data, offset)[0]


def u32(data: bytes, offset: int = 0) -> int:
    return struct.unpack_from('<I', data, offset)[0]


def words(data: bytes) -> tuple[int, ...]:
    return struct.unpack(f'<{len(data) // 4}I', data)


def chain(start: int, allocation: tuple[int, ...], limit: int) -> Iterator[int]:
    seen = set()
    while start != END:
        require(start < min(len(allocation), limit) and start not in seen)
        seen.add(start)
        yield start
        start = allocation[start]


def extract_workbook(data: bytes) -> bytes:
    require(len(data) >= 512 and data.startswith(OLE_MAGIC))
    major, byte_order, shift, mini_shift = struct.unpack_from('<4H', data, 26)
    require(byte_order == 0xfffe and (major, shift) in ((3, 9), (4, 12)) and mini_shift == 6)
    sector_size = 1 << shift
    require(len(data) >= sector_size and len(data) % sector_size == 0)
    sector_count = len(data) // sector_size - 1
    dir_count, fat_count, dir_start, _, cutoff, mini_start, mini_count, ext_start, ext_count = struct.unpack_from('<9I', data, 40)
    require(cutoff == 4096 and 0 < fat_count <= sector_count and ext_count <= sector_count)

    def sector(number: int) -> bytes:
        require(number < sector_count)
        first = (number + 1) * sector_size
        return data[first:first + sector_size]

    fat_sectors = [number for number in words(data[76:512]) if number != FREE]
    extensions = set()
    for _ in range(ext_count):
        require(ext_start not in extensions)
        extensions.add(ext_start)
        *entries, ext_start = words(sector(ext_start))
        fat_sectors.extend(number for number in entries if number != FREE)
    require(ext_start == END and len(fat_sectors) == len(set(fat_sectors)) == fat_count)
    fat = words(b''.join(sector(number) for number in fat_sectors))
    require(len(fat) >= sector_count and all(fat[number] == FAT for number in fat_sectors)
            and all(fat[number] == DIFAT for number in extensions))

    def regular(start: int, size: int | None = None) -> bytes:
        blocks = list(chain(start, fat, sector_count))
        if size is None:
            return b''.join(sector(number) for number in blocks)
        else:
            require(len(blocks) == (size + sector_size - 1) // sector_size)
            return b''.join(sector(number) for number in blocks)[:size]

    directory = regular(dir_start, dir_count * sector_size if major == 4 else None)
    require(len(directory) >= 128 and directory[66] == 5)
    entries = [directory[offset:offset + 128] for offset in range(0, len(directory), 128)]
    pending, visited = [u32(entries[0], 76)], {0}
    workbook = None
    while pending:
        number = pending.pop()
        if number == FREE:
            continue
        else:
            require(number < len(entries) and number not in visited)
        visited.add(number)
        entry = entries[number]
        length = u16(entry, 64)
        require(2 <= length <= 64 and length % 2 == 0)
        name = entry[:length - 2].decode('utf-16-le')
        pending.extend((u32(entry, 68), u32(entry, 72)))
        if entry[66] == 2 and name == 'Workbook':
            require(workbook is None)
            workbook = entry
        else:
            continue
    if workbook is None:
        raise XlsReadError('invalid')
    else:
        size = u32(workbook, 120) if major == 3 else struct.unpack_from('<Q', workbook, 120)[0]
    start = u32(workbook, 116)
    require(size > 0)
    if size >= cutoff:
        return regular(start, size)
    else:
        root = entries[0]
        root_size = u32(root, 120) if major == 3 else struct.unpack_from('<Q', root, 120)[0]
        mini_fat = words(regular(mini_start, mini_count * sector_size))
        mini_stream = regular(u32(root, 116), root_size)
        blocks = list(chain(start, mini_fat, len(mini_stream) // 64))
        require(len(blocks) == (size + 63) // 64)
        return b''.join(mini_stream[block * 64:(block + 1) * 64] for block in blocks)[:size]


def records(stream: bytes, offset: int) -> Iterator[tuple[int, bytes]]:
    while offset < len(stream):
        kind, size = struct.unpack_from('<HH', stream, offset)
        offset += 4
        require(size <= 8224 and offset + size <= len(stream))
        yield kind, stream[offset:offset + size]
        offset += size
        if kind == 0x000a:
            return
        else:
            continue
    raise XlsReadError('invalid')


class StringSegments:
    """Consume BIFF string bytes, handling the option byte on character continuation."""

    def __init__(self, segments: list[bytes]) -> None:
        self.segments = iter(segments)
        self.data = b''
        self.offset = 0

    def advance(self) -> None:
        self.data = next(self.segments, b'')
        self.offset = 0
        require(bool(self.data))

    def take(self, size: int) -> bytes:
        parts = []
        while size:
            if self.offset == len(self.data):
                self.advance()
            else:
                pass
            count = min(size, len(self.data) - self.offset)
            parts.append(self.data[self.offset:self.offset + count])
            self.offset += count
            size -= count
        return b''.join(parts)

    def text(self) -> str:
        count, flags = struct.unpack('<HB', self.take(3))
        require(not (flags & ~0x0d))
        rich_size = 4 * u16(self.take(2)) if flags & 8 else 0
        ext_size = u32(self.take(4)) if flags & 4 else 0
        width = 2 if flags & 1 else 1
        parts = []
        while count:
            if self.offset == len(self.data):
                self.advance()
                option = self.take(1)[0]
                require(option in (0, 1))
                width = option + 1
            else:
                pass
            available = min(count, (len(self.data) - self.offset) // width)
            require(available > 0)
            part = self.take(available * width)
            parts.append(part if width == 2 else part.decode('latin1').encode('utf-16-le'))
            count -= available
        self.take(rich_size + ext_size)
        return b''.join(parts).decode('utf-16-le')


def shared_strings(segments: list[bytes]) -> list[str]:
    if not segments:
        return []
    else:
        table = StringSegments(segments)
        total, unique = struct.unpack('<II', table.take(8))
        require(unique <= total and unique <= (sum(map(len, segments)) - 8) // 3)
        return [table.text() for _ in range(unique)]


def biff_header(record: tuple[int, bytes], role: int) -> None:
    kind, body = record
    require(kind in (0x0809, 0x0409, 0x0209, 0x0009))
    require(kind == 0x0809 and u16(body) == 0x0600, 'version')
    require(u16(body, 2) == role)


def rk_value(raw: int) -> float:
    if raw & 2:
        signed = raw if raw < 2**31 else raw - 2**32
        value = float(signed >> 2)
    else:
        value = struct.unpack('<d', struct.pack('<II', 0, raw & ~3))[0]
    return value / 100 if raw & 1 else value


def decode_cell(kind: int, data: bytes, strings: list[str], header: bool, column: str | None) -> str | None:
    if kind in (0x0201, 0x00be):
        require(len(data) == 2)
        return None
    elif kind == 0x00fd:
        index, = struct.unpack('<I', data[2:])
        require(index < len(strings), 'shared')
        return strings[index]
    elif kind in (0x0204, 0x00d6):
        return StringSegments([data[2:]]).text()
    elif kind in (0x0203, 0x027e, 0x00bd):
        require(column != '证券代码', 'security')
        require(not header, 'header_names')
        if kind == 0x0203:
            value, = struct.unpack('<d', data[2:])
        else:
            raw, = struct.unpack('<I', data[2:])
            value = rk_value(raw)
        require(isfinite(value), 'non_finite')
        return str(int(value)) if value.is_integer() and abs(value) <= 2**53 else repr(value)
    else:
        raise XlsReadError('cell')


def read_xls(data: bytes, allowed: set[str]) -> Table:
    stream = extract_workbook(data)
    global_records = records(stream, 0)
    biff_header(next(global_records), 0x0005)
    sheets, sst = [], []
    in_sst = False
    for kind, body in global_records:
        if kind == 0x002f:
            raise XlsReadError('encrypted')
        elif kind == 0x0085:
            sheets.append(body)
        elif kind == 0x00fc:
            require(not sst)
            sst.append(body)
        elif kind == 0x003c and in_sst:
            sst.append(body)
        else:
            pass
        in_sst = kind == 0x00fc or (kind == 0x003c and in_sst)
    require(len(sheets) == 1, 'sheets')
    sheet = sheets[0]
    offset, _, sheet_type, count, wide = struct.unpack_from('<IBBBB', sheet)
    require(sheet_type == 0 and wide in (0, 1) and count > 0 and len(sheet) == 8 + count * (wide + 1))
    name = sheet[8:].decode('utf-16-le' if wide else 'latin1')
    strings = shared_strings(sst)
    sheet_records = records(stream, offset)
    biff_header(next(sheet_records), 0x0010)
    # Old cell IDs can occur in a malformed workbook. Their row/column still locate the bad cell.
    single = {0x0001, 0x0002, 0x0003, 0x0004, 0x0005, 0x0006, 0x007e, 0x00d6, 0x00fd,
              0x0201, 0x0202, 0x0203, 0x0204, 0x0205, 0x0206, 0x027e, 0x0406}
    cells: dict[int, list[tuple[int, int, bytes]]] = {}
    for kind, body in sheet_records:
        if kind in single:
            row, col = struct.unpack_from('<HH', body)
            cells.setdefault(row, []).append((col, kind, body[4:]))
        elif kind in (0x00bd, 0x00be):
            row, first = struct.unpack_from('<HH', body)
            last = u16(body, len(body) - 2)
            stride = 6 if kind == 0x00bd else 2
            require(first <= last <= 255 and len(body) == 6 + (last - first + 1) * stride)
            items = cells.setdefault(row, [])
            items.extend((col, kind, body[pos:pos + stride])
                         for col, pos in enumerate(range(4, len(body) - 2, stride), first))
        else:
            continue
    require(bool(cells), 'header_missing')
    first_row = min(cells)
    headings = sorted(cells.pop(first_row), key=lambda item: item[0])
    require([col for col, _, _ in headings] == list(range(len(headings))), 'header_layout')
    header = []
    for _, kind, body in headings:
        text = decode_cell(kind, body, strings, True, None)
        if not text or text in header:
            raise XlsReadError('header_names')
        else:
            header.append(text)
    selected = {index: column for index, column in enumerate(header) if column in allowed}
    rows = []
    for _, items in sorted(cells.items()):
        row = {selected[col]: decode_cell(kind, body, strings, False, selected[col])
               for col, kind, body in items if col in selected}
        if any(value not in (None, '') for value in row.values()):
            rows.append(row)
        else:
            continue
    return name, header, rows
