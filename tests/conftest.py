"""Test harness: every test session gets a private data dir, so nothing touches the real database or .env."""
import os
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="citadel-test-")
os.environ["HUB_DATA_DIR"] = _TMP
os.environ["HUB_PORT"] = "18080"
os.environ["HUB_NO_MACHINES"] = "1"                              # never SSH to the real machines from tests
os.environ["HUB_NO_FETCH"] = "1"                                  # no live MusicBrainz / RSS / calendar traffic from tests
os.environ["HUB_MUSIC_DB"] = os.path.join(_TMP, "no-music-db.sqlite")   # never seed from (or touch) the real Music Companion
os.environ["HUB_HOUSE_DB"] = os.path.join(_TMP, "no-house-db.sqlite")   # never touch real Home Improvements data
os.environ["HUB_POKER_DB"] = os.path.join(_TMP, "no-poker-db.sqlite")   # never touch real Poker Companion data
os.environ["HUB_OVERLAND_DIR"] = os.path.join(_TMP, "no-overland")      # never read real Overland state from tests
os.environ["HUB_CLAUDE_PROJECTS_DIR"] = os.path.join(_TMP, "no-claude-projects")  # never read real Claude transcripts from tests
os.environ["HUB_GEMINI_BRAIN_DIR"] = os.path.join(_TMP, "no-gemini-brain")        # never read real Gemini transcripts from tests
os.environ["HUB_CODEX_SESSIONS_DIR"] = os.path.join(_TMP, "no-codex-sessions")    # never read real Codex sessions from tests
os.environ["HUB_CLAUDE_USAGE_FILE"] = os.path.join(_TMP, "no-claude-usage.json")  # never read real Claude usage cache from tests
os.environ["HUB_AGY_BIN"] = os.path.join(_TMP, "no-agy-bin")                      # never run real agy CLI from tests
os.environ["HUB_BACKUP_STATUS"] = os.path.join(_TMP, "no-backup-status.json")   # never read the real Phoenix backup's status
os.environ["HUB_BACKUP_UNIT"] = "none"                                          # and never start the real backup
os.environ["HUB_HA_TOKEN_FILE"] = os.path.join(_TMP, "no-ha-token")                # never speak on the real Echos
os.environ["HUB_COOLERCONTROL_TOKEN_FILE"] = os.path.join(_TMP, "no-cc-token")    # never touch live GPU fan control from tests
os.environ["HUB_FCM_KEY_FILE"] = os.path.join(_TMP, "no-fcm-key.json")             # never send real FCM pushes from tests
# Make sure no real secrets/settings leak into tests via the environment.
for var in ("BINS_UPRN", "DIARY_ICAL_URL", "JELLYFIN_URL", "HUB_SECRET"):
    os.environ[var] = ""

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

# Import after the environment is set (config reads it at import time). load_dotenv doesn't override
# values that are already present, so the blanks above win over the real .env.
from app import auth, coverart, db  # noqa: E402
from app.main import app  # noqa: E402
from app.widgets import releases  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_cover_art(monkeypatch):
    """Never hit the real Cover Art Archive from a test — same "nothing external in tests" principle as
    HUB_NO_FETCH, for the one network call that isn't gated by it (releases.widget.fetch() is called directly
    by several tests, bypassing the scheduler). A test that wants to exercise art-fetching overrides this."""
    async def _no_art(_mbid):
        return None
    monkeypatch.setattr(coverart.client, "front_thumb", _no_art)


@pytest.fixture(autouse=True)
def _no_real_wikipedia(monkeypatch):
    """Never hit live Wikipedia from a test when releases.widget.fetch() runs directly."""
    async def _no_wiki(*_args, **_kwargs):
        return None
    monkeypatch.setattr(releases, "fetch_wikipedia_releases", _no_wiki)


@pytest.fixture(scope="session")
def client():
    """A running app (lifespan included) against the temp database."""
    with TestClient(app) as c:
        yield c


@pytest.fixture()
def owner_client(client):
    """A client that has enrolled as an owner device, sending the X-Hub header like the real UI does."""
    token = auth.create_enrol_token("owner", "pytest")
    with TestClient(app, base_url="http://testserver") as c:
        r = c.post(f"/enrol/{token}", follow_redirects=False)
        assert r.status_code == 303, r.text
        c.headers["X-Hub"] = "1"
        yield c


@pytest.fixture()
def guest_client(client):
    with TestClient(app) as c:
        yield c
