import base64

import pytest
from googleapiclient.errors import HttpError

from mailsieve import gmail


def part(mime, text):
    return {"mimeType": mime, "body": {"data": base64.urlsafe_b64encode(text.encode()).decode()}}


def msg(*parts, headers=()):
    return {"payload": {"headers": [{"name": n, "value": v} for n, v in headers], "parts": list(parts)}}


HTML = "<html><head><style>p{color:red}</style></head><body><p>Your code is 123456. It expires soon.</p></body></html>"


@pytest.mark.parametrize(
    "plain",
    [
        "",
        "bodyPlain",
        "Please use an HTML email reader",
        "body { margin: 0; } .x { color: red }",
        "\u200c\u200b \u00ad",
    ],
)
def test_body_falls_back_to_html_when_plain_is_junk(plain):
    assert gmail.body_text(msg(part("text/plain", plain), part("text/html", HTML))) == (
        "Your code is 123456. It expires soon."
    )


def test_body_shrinks_urls_to_host():
    text = "Your receipt ( https://ablink.mail.parkmobile.io/ls/click?upn=u001.MkIq ) see https://x.com/a"
    assert gmail.body_text(msg(part("text/plain", text))) == "Your receipt ( [ablink.mail.parkmobile.io] ) see [x.com]"


def test_body_keeps_real_plain_text():
    text = "Hi Jack, your package was delivered to the front porch today."
    assert gmail.body_text(msg(part("text/plain", text), part("text/html", HTML))) == text


ONE_CLICK = [("List-Unsubscribe", "<https://x.com/u/1>"), ("List-Unsubscribe-Post", "List-Unsubscribe=One-Click")]


@pytest.mark.parametrize(
    "m, via",
    [
        (msg(part("text/html", "<p>hi</p>"), headers=ONE_CLICK), "gmail"),
        (
            msg(part("text/html", "<p>hi</p>"), headers=[("List-Unsubscribe", "<mailto:x@y>, <https://x.com/u>")]),
            "email",
        ),
        (msg(part("text/html", "<p>hi</p>"), headers=[("List-Unsubscribe", "<https://x.com/u>")]), "link"),
        (msg(part("text/html", '<a href="https://x.com/unsubscribe?u=1">here</a>')), "link"),
        (msg(part("text/html", '<a href="https://click.x.com/abc">Unsubscribe</a>')), "link"),
        (msg(part("text/plain", "To unsubscribe, reply STOP.")), "link"),
        (msg(part("text/html", '<a href="mailto:list@x.com?subject=Unsubscribe">Stop</a>')), "email"),
        (msg(part("text/html", "<p>Your receipt</p>")), "none"),
    ],
)
def test_unsubscribe_via(m, via):
    assert gmail.facts(m)["unsubscribe"] == via


class Flaky:
    def __init__(self, errors):
        self.errors = errors

    def execute(self):
        if self.errors:
            raise self.errors.pop(0)
        return "ok"


def http_error(status, content=b"{}") -> HttpError:
    import httplib2

    return HttpError(httplib2.Response({"status": status}), content)


def test_execute_retries_per_user_rate_limit(monkeypatch):
    monkeypatch.setattr(gmail.time, "sleep", lambda s: None)
    assert gmail.execute(Flaky([http_error(403, b'{"reason": "rateLimitExceeded"}'), http_error(429)])) == "ok"
    with pytest.raises(HttpError):
        gmail.execute(Flaky([http_error(403, b'{"reason": "insufficientPermissions"}')]))


def test_body_drops_markup_but_keeps_words():
    page = "<!DOCTYPE html><html><head><style>p{color:red}</style></head><body><!-- <b>note</b> --><p>Refill ready</p></body></html>"
    assert gmail.body_text(msg(part("text/plain", page))) == "Refill ready"
    text = "AMC Theatres &zwnj; &zwnj; Your order is confirmed .btn{color:#fff;margin:0} Tickets: 2 for the late show tonight"
    assert gmail.body_text(msg(part("text/plain", text))) == (
        "AMC Theatres Your order is confirmed Tickets: 2 for the late show tonight"
    )


def test_repeated_links_show_their_host_once():
    text = "Shop now https://a.com/1 then again https://a.com/2 or somewhere else https://b.com/x"
    assert gmail.body_text(msg(part("text/plain", text))) == "Shop now [a.com] then again or somewhere else [b.com]"


def test_footer_holds_unsubscribe_wording_past_the_cut():
    text = "Sale " * 100 + "You are receiving this email because you joined our list. Unsubscribe here."
    footer = gmail.footer_text(text, 300)
    assert "because you joined our list. Unsubscribe" in footer
    assert gmail.footer_text("Short note. Unsubscribe", 300) == ""


def test_modify_uses_the_cheap_call_for_one_message():
    from unittest.mock import MagicMock

    messages = MagicMock()
    svc = MagicMock()
    svc.users().messages.return_value = messages
    gmail.modify(svc, ["a"], add=["L"])
    messages.modify.assert_called_once_with(userId="me", id="a", body={"addLabelIds": ["L"], "removeLabelIds": []})
    messages.batchModify.assert_not_called()
    gmail.modify(svc, ["a", "b"], remove=["INBOX"])
    assert messages.batchModify.call_args.kwargs["body"]["ids"] == ["a", "b"]
