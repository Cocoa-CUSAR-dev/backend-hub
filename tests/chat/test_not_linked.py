from linebot.v3.messaging import FlexContainer

from src.auth import service
from src.chat.ui import messages
from src.chat.ui.flex_builders import build_link_flex


def test_the_address_is_only_behind_the_button() -> None:
    url = "https://app.example/liff-link#t=" + "x" * 300
    card = build_link_flex(messages.LINK_TEXT, url, title=messages.LINK_TITLE)
    assert FlexContainer.from_dict(card) is not None
    assert str(card).count(url) == 1
    assert card["footer"]["contents"][0]["action"]["uri"] == url
    assert "http" not in messages.LINK_TEXT


def test_no_card_without_a_page_to_send_to() -> None:
    assert service.line_link_url("U1") == ""
