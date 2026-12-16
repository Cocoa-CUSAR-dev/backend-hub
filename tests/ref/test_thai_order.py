"""ref.service.thai_order: the order of the address dropdowns."""

from src.ref.service import thai_order


def test_thai_names_sort_in_dictionary_order() -> None:
    names = ["ลำพูน", "เชียงใหม่", "กรุงเทพมหานคร", "แพร่", "ชัยนาท", "ไทรน้อย", "นนทบุรี", "ขอนแก่น"]

    assert sorted(names, key=thai_order) == [
        "กรุงเทพมหานคร",
        "ขอนแก่น",
        "ชัยนาท",
        "เชียงใหม่",
        "ไทรน้อย",
        "นนทบุรี",
        "แพร่",
        "ลำพูน",
    ]


def test_a_tone_mark_only_breaks_a_tie() -> None:
    assert sorted(["ก้าน", "กาบ", "กาน"], key=thai_order) == ["กาน", "ก้าน", "กาบ"]
    assert thai_order(None) == ("", "")
