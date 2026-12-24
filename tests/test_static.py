def test_static_revalidation_keeps_the_header(client):
    first = client.get("/static/creation.js")
    again = client.get("/static/creation.js", headers={"If-None-Match": first.headers["etag"]})

    assert again.status_code == 304
    assert again.headers["cache-control"] == "no-cache"


def test_sending_a_message_returns_the_transcript_to_the_bottom(client):
    """Sending is a request to see the reply, so the newest bubbles come into view even after
    the reader scrolled up, and a new bubble follows the bottom like any new content."""
    script = client.get("/static/turn_stream.js").text

    assert "transcript.append(bubble);\n    scrollDown();" in script
    # The composer and the prompt-answer form both add the reply bubble and pin the bottom.
    assert script.count('const reply = addBubble("assistant", "Cygnus");\n    pinBottom();') == 2
