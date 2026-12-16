import zipfile

import pytest

from cs2_coach.inputs import ValidationError, append_roster, prepare_demo, read_reference, read_roster


@pytest.mark.parametrize("value", ["7.6561198341843192e16", "7656119834184319", "12345678901234567", "", "76561198000001001.0"])
def test_reject_invalid_identifiers(tmp_path, value):
    path = tmp_path / "roster.csv"
    path.write_text("steamid\n" + value + "\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        read_roster(path)


def test_bom_and_identifier_precision(tmp_path):
    path = tmp_path / "roster.csv"
    path.write_text("steamid\n76561198000000001\n", encoding="utf-8-sig")
    assert read_roster(path) == ["76561198000000001"]


def test_roster_csv_accepts_several_identifiers(tmp_path):
    path = tmp_path / "roster.csv"
    path.write_text("steamid\n76561198000000001\n76561198000000002\n", encoding="utf-8")
    assert read_roster(path) == ["76561198000000001", "76561198000000002"]
    path.write_text("steamid\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        read_roster(path)
    path.write_text("steamid\n76561198000000001\n76561198000000001\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        read_roster(path)


def test_append_roster_adds_once_and_keeps_existing_ids(tmp_path):
    path = tmp_path / "reference" / "steamid.csv"
    assert append_roster(path, "76561198000000001") is True
    assert append_roster(path, "76561198000000002") is True
    assert append_roster(path, "76561198000000001") is False
    assert read_roster(path) == ["76561198000000001", "76561198000000002"]
    with pytest.raises(ValidationError):
        append_roster(path, "not-a-steamid")


@pytest.mark.parametrize("body", [
    "A,1,2,3,4,nan", "A,1,2.5,3,4,100", "A,1,2,3,4,-1",
    "A,1,2,3,4,100\n A ,1,2,3,4,100", "A,1,2,3,4",
])
def test_reference_rejects_ambiguous_or_invalid_rows(tmp_path, body):
    path = tmp_path / "stats.csv"
    path.write_text("name,rating,k,d,a,adr\n" + body, encoding="utf-8")
    with pytest.raises(ValidationError):
        read_reference(path)


def test_zip_preserves_source_and_reuses_identical_extraction(tmp_path):
    archive = tmp_path / "input.zip"
    payload = b"PBDEMS2\0example"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("nested/input.dem", payload)
    original = archive.read_bytes()
    demo, meta = prepare_demo(archive, tmp_path / "data")
    assert demo.read_bytes() == payload
    again, second = prepare_demo(archive, tmp_path / "data")
    assert demo == again and meta == second
    assert archive.read_bytes() == original
    demo.write_bytes(b"PBDEMS2\0changed")
    with pytest.raises(ValidationError, match="拒绝覆盖"):
        prepare_demo(archive, tmp_path / "data")
    assert demo.read_bytes() == b"PBDEMS2\0changed"


@pytest.mark.parametrize("names", [["../outside.dem"], ["a.dem", "b.dem"], ["C:\\outside.dem"], ["/outside.dem"], ["readme.txt"]])
def test_zip_rejects_unsafe_or_ambiguous_members(tmp_path, names):
    archive = tmp_path / "input.zip"
    with zipfile.ZipFile(archive, "w") as z:
        for name in names:
            z.writestr(name, b"PBDEMS2\0")
    with pytest.raises(ValidationError):
        prepare_demo(archive, tmp_path / "data")
