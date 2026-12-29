from collections import Counter
from pathlib import Path
import struct

path = Path("data/base/KLADR.DBF")

with path.open("rb") as file:
    header = file.read(32)
    count = struct.unpack_from("<I", header, 4)[0]
    header_size = struct.unpack_from("<H", header, 8)[0]
    record_size = struct.unpack_from("<H", header, 10)[0]

    fields = []
    offset = 1

    while True:
        descriptor = file.read(32)
        if descriptor[0] == 0x0D:
            break

        name = descriptor[:11].split(b"\0")[0].decode("ascii")
        length = descriptor[16]

        fields.append((name, offset, length))
        offset += length

    file.seek(header_size)
    types = Counter()

    for _ in range(count):
        record = file.read(record_size)

        if record[:1] == b"*":
            continue

        values = {
            name: record[start:start + length].decode("cp866").strip()
            for name, start, length in fields
        }

        types[values["SOCR"]] += 1

print("Всего записей:", count)
print("\nТипы объектов:")

for name, amount in types.most_common(40):
    print(f"{name or '(пусто)':12} {amount}")

print("\nПроверка актуальности записей:")

from collections import Counter

actuality = Counter()

with path.open("rb") as file:
    file.seek(header_size)

    for _ in range(count):
        record = file.read(record_size)

        if record[:1] == b"*":
            continue

        values = {
            name: record[start:start + length].decode("cp866").strip()
            for name, start, length in fields
        }

        code = values["CODE"]

        if len(code) == 13 and code.isdigit():
            actuality[code[-2:]] += 1

for code, amount in sorted(actuality.items()):
    print(f"Код актуальности {code}: {amount}")

print("\nЗаписи Нижнекамска:")

with path.open("rb") as file:
    file.seek(header_size)

    for _ in range(count):
        record = file.read(record_size)

        if record[:1] == b"*":
            continue

        values = {
            name: record[start:start + length].decode("cp866").strip()
            for name, start, length in fields
        }

        if values["NAME"].casefold() == "нижнекамск":
            print(
                values["NAME"],
                values["SOCR"],
                values["CODE"],
                values["STATUS"]
            )
