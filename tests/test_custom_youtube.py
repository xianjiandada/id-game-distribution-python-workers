from fastapi.testclient import TestClient

from app import custom_youtube
from app.main import app


def test_custom_youtube_metadata(monkeypatch):
    async def fake_enrich(items):
        return [{**items[0], "youtubeTitle": "Sample"}]

    monkeypatch.setattr(custom_youtube, "enrich", fake_enrich)
    client = TestClient(app)
    response = client.get("/custom/youtube/h0zdJVKRnxM/metadata")
    assert response.status_code == 200
    assert response.json()["youtubeTitle"] == "Sample"
    assert client.get("/custom/youtube/invalid/metadata").status_code == 400
    assert client.get("/custom/youtube/h0zdJVKRnxM/video").status_code == 404
    assert client.post("/custom/youtube/h0zdJVKRnxM/archive").status_code == 404
