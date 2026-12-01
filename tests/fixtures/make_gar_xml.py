"""Сгенерировать мини-выгрузку ГАР в настоящем формате ФИАС.

Фикстура нужна, чтобы тестировать ``etl.gar_loader`` без 70 ГБ данных:
те же имена элементов (``OBJECT``, ``HOUSE``, ``ITEM``), те же поля
(``OBJECTID``, ``OBJECTGUID``, ``TYPEID``, ``REGIONCODE``, ``PARENTGUID``),
тот же потоковый разбор через ``lxml.iterparse``.

Запуск::

    python tests/fixtures/make_gar_xml.py /tmp/gar_fixture

Файлы пишутся в кодировке UTF-8, как и настоящие выгрузки ГАР.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path

NS = uuid.UUID("2f1c9a4e-3b1e-4c6f-9c1b-8a1e2b3c4d5e")
VERSION = "20240101"


def guid(*parts: str) -> str:
    return str(uuid.uuid5(NS, "|".join(parts))).upper()


def write_addr_obj(path: Path) -> None:
    """AS_ADDR_OBJ: регион, город, населённый пункт, улицы."""
    rows = [
        # OBJECTID, OBJECTGUID, NAME, TYPEID, LEVEL_HINT, PARENTGUID, REGIONCODE
        (1, guid("region", "77"), "Москва", "1", None, "77"),
        (2, guid("city", "msk"), "Москва", "4", guid("region", "77"), "77"),
        (10, guid("street", "tverskaya"), "Тверская", "7", guid("city", "msk"), "77"),
        (11, guid("street", "tverskaya-yamskaya-1"), "Тверская-Ямская 1-я", "7", guid("city", "msk"), "77"),
        (12, guid("street", "arbat"), "Арбат", "7", guid("city", "msk"), "77"),
        (13, guid("street", "lenina"), "Ленина", "7", guid("city", "msk"), "77"),
        (20, guid("region", "78"), "Санкт-Петербург", "1", None, "78"),
        (21, guid("city", "spb"), "Санкт-Петербург", "4", guid("region", "78"), "78"),
        (30, guid("street", "nevsky"), "Невский", "8", guid("city", "spb"), "78"),
        (31, guid("street", "spb-lenina"), "Ленина", "7", guid("city", "spb"), "78"),
        (40, guid("region", "50"), "Московская", "5", None, "50"),
        (41, guid("city", "krasnogorsk"), "Красногорск", "4", guid("region", "50"), "50"),
        (50, guid("street", "krasnogorsk-lenina"), "Ленина", "7", guid("city", "krasnogorsk"), "50"),
        (60, guid("settlement", "solar"), "Солнечное", "6", guid("city", "spb"), "78"),
    ]
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        f'<AddressObjects xmlns="http://fias.nalog.ru/WebServices/Public/{VERSION}">',
    ]
    for object_id, object_guid, name, type_id, parent, region in rows:
        parent_xml = f"<PARENTGUID>{parent}</PARENTGUID>" if parent else ""
        lines.append(
            "  <OBJECT "
            f'OBJECTID="{object_id}" OBJECTGUID="{object_guid}" '
            f'CHANGEID="{object_id * 10}" NAME="{name}" TYPENAME="ул" TYPEID="{type_id}" '
            f'LEVEL="{_level(type_id)}" REGIONCODE="{region}" '
            f'ISACTUAL="1" ISACTIVE="1" UPDATEDATE="2024-01-01">'
            f"{parent_xml}</OBJECT>"
        )
    lines.append("</AddressObjects>")
    path.write_text("\n".join(lines), encoding="utf-8")


def _level(type_id: str) -> int:
    return {"1": 1, "4": 4, "5": 5, "6": 5, "7": 7, "8": 7}.get(type_id, 7)


def write_houses(path: Path) -> None:
    """AS_HOUSES: дома с корпусами и строениями."""
    rows = [
        (guid("house", "tverskaya", "1"), guid("street", "tverskaya"), "1", None, None, "125009"),
        (guid("house", "tverskaya", "1-k1"), guid("street", "tverskaya"), "1", "1", None, "125009"),
        (guid("house", "tverskaya", "10"), guid("street", "tverskaya"), "10", None, None, "125009"),
        (guid("house", "tverskaya", "10-str1"), guid("street", "tverskaya"), "10", None, "1", "125009"),
        (guid("house", "tverskaya", "12"), guid("street", "tverskaya"), "12", None, None, "125009"),
        (guid("house", "tverskaya", "1a"), guid("street", "tverskaya"), "1А", None, None, "125009"),
        (guid("house", "nevsky", "1"), guid("street", "nevsky"), "1", None, None, "191186"),
        (guid("house", "nevsky", "10"), guid("street", "nevsky"), "10", None, None, "191186"),
        (guid("house", "arbat", "7"), guid("street", "arbat"), "7", None, None, "119019"),
        (guid("house", "msk-lenina", "5"), guid("street", "lenina"), "5", None, None, "119991"),
        (guid("house", "spb-lenina", "5"), guid("street", "spb-lenina"), "5", None, None, "190000"),
        (guid("house", "krasnogorsk-lenina", "5"), guid("street", "krasnogorsk-lenina"), "5", None, None, "143400"),
    ]
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<Houses xmlns="http://fias.nalog.ru/WebServices/Public/' + VERSION + '">',
    ]
    for index, (object_guid, parent, number, add1, add2, postal) in enumerate(rows, start=1):
        add1_xml = f"<ADDNUM1>{add1}</ADDNUM1>" if add1 else ""
        add2_xml = f"<ADDNUM2>{add2}</ADDNUM2>" if add2 else ""
        lines.append(
            "  <HOUSE "
            f'HOUSEID="{1000 + index}" HOUSEGUID="{object_guid}" '
            f'AOGUID="{parent}" PARENTGUID="{parent}" POSTALCODE="{postal}" '
            f'HOUSENUM="{number}" HOUSETYPE="2" ISACTIVE="1">'
            f"{add1_xml}{add2_xml}</HOUSE>"
        )
    lines.append("</Houses>")
    path.write_text("\n".join(lines), encoding="utf-8")


def write_addr_obj_types(path: Path) -> None:
    """AS_ADDR_OBJ_TYPES: справочник типов."""
    rows = [
        (1, "регион", "рег"),
        (4, "город", "г"),
        (5, "область", "обл"),
        (6, "посёлок", "п"),
        (7, "улица", "ул"),
        (8, "проспект", "пр-кт"),
    ]
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        '<AddressObjectTypes>',
    ]
    for type_id, name, short in rows:
        lines.append(
            f'  <ADDRESSOBJECTTYPE ID="{type_id}" NAME="{name}" '
            f'SHORTNAME="{short}" DESC="{name}" />'
        )
    lines.append("</AddressObjectTypes>")
    path.write_text("\n".join(lines), encoding="utf-8")


def write_houses_types(path: Path) -> None:
    """AS_HOUSES_TYPES: справочник типов домов."""
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        "<HouseTypes>",
        '  <HOUSETYPE ID="2" NAME="дом" SHORTNAME="д" />',
        '  <HOUSETYPE ID="4" NAME="владение" SHORTNAME="влд" />',
        "</HouseTypes>",
    ]
    path.write_text("\n".join(lines), encoding="utf-8")


def write_adm_hierarchy(path: Path) -> None:
    """AS_ADM_HIERARCHY: связи родитель-ребёнок."""
    links = [
        (2, 1), (10, 2), (11, 2), (12, 2), (13, 2),
        (21, 20), (30, 21), (31, 21), (60, 21),
        (41, 40), (50, 41),
    ]
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        "<Items>",
    ]
    for child, parent in links:
        lines.append(
            f'  <ITEM OBJECTID="{child}" PARENTOBJID="{parent}" '
            f'CHANGEID="{child * 3}" REGIONCODE="77" ISACTIVE="1" />'
        )
    lines.append("</Items>")
    path.write_text("\n".join(lines), encoding="utf-8")


def write_delta(path_dir: Path) -> None:
    """AS_DEL_ADDR_OBJ: дельта, которая переименовывает улицу и удаляет дом."""
    lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        "<AddressObjects>",
        # Улица «Арбат» переименована в «Новый Арбат» (обновление)
        "  <OBJECT "
        f'OBJECTID="12" OBJECTGUID="{guid("street", "arbat")}" '
        'CHANGEID="999" NAME="Новый Арбат" TYPENAME="ул" TYPEID="7" '
        'LEVEL="7" REGIONCODE="77" ISACTUAL="1" ISACTIVE="1" UPDATEDATE="2024-06-01">'
        f"<PARENTGUID>{guid('city', 'msk')}</PARENTGUID></OBJECT>",
        "</AddressObjects>",
    ]
    (path_dir / f"AS_DEL_ADDR_OBJ_{VERSION}.XML").write_text("\n".join(lines), encoding="utf-8")

    house_lines = [
        '<?xml version="1.0" encoding="utf-8"?>',
        "<Houses>",
        # Дом 12 по Тверской удалён: ISACTUAL=0
        "  <HOUSE "
        f'HOUSEID="1005" HOUSEGUID="{guid("house", "tverskaya", "12")}" '
        f'AOGUID="{guid("street", "tverskaya")}" PARENTGUID="{guid("street", "tverskaya")}" '
        'POSTALCODE="125009" HOUSENUM="12" HOUSETYPE="2" ISACTIVE="1" ISACTUAL="0" />',
        "</Houses>",
    ]
    (path_dir / f"AS_DEL_HOUSES_{VERSION}.XML").write_text(
        "\n".join(house_lines), encoding="utf-8"
    )


def make(target: Path) -> Path:
    """Создать все файлы мини-ГАР в каталоге ``target``."""
    target.mkdir(parents=True, exist_ok=True)
    write_addr_obj(target / f"AS_ADDR_OBJ_{VERSION}.XML")
    write_houses(target / f"AS_HOUSES_{VERSION}.XML")
    write_addr_obj_types(target / f"AS_ADDR_OBJ_TYPES_{VERSION}.XML")
    write_houses_types(target / f"AS_HOUSES_TYPES_{VERSION}.XML")
    write_adm_hierarchy(target / f"AS_ADM_HIERARCHY_{VERSION}.XML")
    write_delta(target)
    return target


if __name__ == "__main__":
    out = Path(sys.argv[1] if len(sys.argv) > 1 else "/tmp/gar_fixture")
    print(make(out))
