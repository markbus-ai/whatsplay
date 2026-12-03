"""A bubble without data-pre-plain-text was stamped with the time it was read,
so a message from yesterday looked as if it had just arrived (prod 2026-12-02)."""

import os
from datetime import datetime

import pytest

from whatsplay.chat_manager import ChatManager
from whatsplay.object.message import Message, _model_bubbles

SENT = 1796165283  # seconds, as WhatsApp's message model stores it
READ = datetime(2026, 12, 2, 16, 53)

PAGE = f"""<script>
const models = [
  {{id: {{id: 'OLD1'}}, type: 'chat', body: 'Hola', t: {SENT}}},
  {{id: {{id: 'NOTIME'}}, type: 'chat', body: 'Hola'}},
  {{id: {{id: 'BROKEN'}}, type: 'chat', body: 'Hola', t: 1e18}},
];
window.require = () => ({{Msg: {{get: () => undefined, getModelsArray: () => models}}}});
</script>
<div data-testid="conv-msg-1" data-id="OLD1"></div>
<div data-testid="conv-msg-2" data-id="NOTIME"></div>
<div data-testid="conv-msg-3" data-id="BROKEN"></div>"""


@pytest.mark.asyncio
async def test_the_model_gives_the_time_each_message_was_sent():
    async_api = pytest.importorskip("playwright.async_api")
    async with async_api.async_playwright() as p:
        try:
            browser = await p.chromium.launch(executable_path=os.environ.get("CHROMIUM_PATH") or None)
        except Exception as e:  # no browser installed in this environment
            pytest.skip(f"chromium unavailable: {e}")
        page = await browser.new_page()
        await page.set_content(PAGE)
        texts, kinds, times = await _model_bubbles(page)
        await browser.close()
    # Local time without a zone, like the times read from the page.
    assert times == {"OLD1": datetime.fromtimestamp(SENT)}
    # A missing or impossible time never costs the rest of the message.
    assert set(texts) == set(kinds) == {"OLD1", "NOTIME", "BROKEN"}


@pytest.mark.parametrize("msg_id, expected", [
    ("OLD1", datetime.fromtimestamp(SENT)),
    ("false_5491122334455@c.us_OLD1", datetime.fromtimestamp(SENT)),
    ("false_120363@g.us_OLD1_5491122334455@c.us", datetime.fromtimestamp(SENT)),
    ("GONE", READ),  # model not loaded: the time already read stays
    ("", READ),      # bubble without id
])
def test_collected_messages_get_their_time_from_the_model(msg_id, expected):
    msg = Message(page=None, sender="x", timestamp=READ, text="", container=None, msg_id=msg_id)
    ChatManager._attach_times([msg], {"OLD1": datetime.fromtimestamp(SENT)})
    assert msg.timestamp == expected
