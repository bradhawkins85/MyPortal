"""Company icons on Unifi Talk contacts."""

import base64

import httpx
import pytest

from app.repositories import unifi_talk_contact_links as links_repo
from app.services import company_logo_files
from app.services import unifi_talk_contact_sync as sync
from tests.test_unifi_talk_contact_sync import SETTINGS, FakeConsole, _staff, store  # noqa: F401


class PictureConsole(FakeConsole):
    """Stores pictures like Talk: a new filename each time, and an empty reply."""

    def __init__(self, contacts=None, *, refuse_pictures=False, fail_reread=False):
        super().__init__(contacts)
        self.refuse_pictures = refuse_pictures
        self.fail_reread = fail_reread
        self.saved = 0
        self.reads = 0

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.endswith("/contacts"):
            self.reads += 1
            if self.fail_reread and self.reads > 1:
                return httpx.Response(500)
        response = super().handle(request)
        if request.method == "PUT":
            body = self.requests[-1][2]
            contact = next(c for c in self.contacts if c["id"] == body["id"])
            if "temporary_avatar" in body:
                if self.refuse_pictures:
                    return httpx.Response(413, text="too big")
                self.saved += 1
                contact["avatar_filename"] = f"talk-{self.saved}.jpeg"
            else:
                contact["avatar_filename"] = body["avatar_filename"]
            return httpx.Response(200)
        return response

    @property
    def puts(self):
        return [body for method, _path, body in self.requests if method == "PUT"]


@pytest.fixture
def pictures(store, monkeypatch):  # noqa: F811
    async def set_avatar(staff_id, *, icon_hash, filename):
        store["links"][staff_id].update(avatar_hash=icon_hash, avatar_filename=filename)

    original = links_repo.save_link

    async def save_link(**kwargs):
        kept = next((v for v in store["links"].values() if v["talk_uuid"] == kwargs["talk_uuid"]), {})
        await original(**kwargs)
        store["links"][kwargs["staff_id"]].update(
            avatar_hash=kept.get("avatar_hash"), avatar_filename=kept.get("avatar_filename")
        )

    async def talk_picture(company_id, storage_name):
        return f"{company_id}:{storage_name}".encode()

    monkeypatch.setattr(links_repo, "set_avatar", set_avatar)
    monkeypatch.setattr(links_repo, "save_link", save_link)
    monkeypatch.setattr(company_logo_files, "talk_picture", talk_picture)
    return store


def _with_icon(staff, icon="h1"):
    return {**staff, "company_id": 7, "company_icon_hash": icon, "company_icon_name": f"{icon}.png" if icon else None}


async def _run(console):
    return await sync.sync_contacts(SETTINGS, transport=console.transport())


def _linked(store, staff, talk_uuid="u5", **avatar):  # noqa: F811
    store["links"][staff["id"]] = {
        "staff_id": staff["id"], "talk_id": 5, "talk_uuid": talk_uuid, "last_error": None,
        "content_hash": sync.contact_hash(sync.build_contact(staff)), "keep_as_ex_staff": 0, **avatar,
    }


def _talk(filename=None, contact_id=5):
    return {"id": contact_id, "uuid": f"u{contact_id}", "avatar_filename": filename,
            "phone_numbers": [{"did": "+61400000000"}]}


@pytest.mark.asyncio
async def test_new_contact_gets_the_icon_once_then_is_left_alone(pictures):
    pictures["staff"].append(_with_icon(_staff(1)))
    console = PictureConsole()
    summary = await _run(console)
    assert summary["errors"] == 0 and summary["counts"]["create"] == 1
    [body] = console.puts
    assert base64.b64decode(body["temporary_avatar"]) == b"7:h1.png"
    assert body["first_name"] == "Bob" and body["numbers"]  # a PUT replaces the whole contact
    link = pictures["links"][1]
    assert (link["avatar_hash"], link["avatar_filename"]) == ("h1", "talk-1.jpeg")
    await _run(console)
    assert len(console.puts) == 1


@pytest.mark.asyncio
async def test_unchanged_contact_only_gets_the_picture(pictures):
    staff = _with_icon(_staff(1))
    pictures["staff"].append(staff)
    _linked(pictures, staff)
    console = PictureConsole([_talk()])
    summary = await _run(console)
    assert summary["counts"]["update"] == 1
    assert ["temporary_avatar" in body for body in console.puts] == [True]


@pytest.mark.asyncio
async def test_changed_icon_replaces_ours_and_removed_icon_clears_it(pictures):
    staff = _with_icon(_staff(1), "h2")
    pictures["staff"].append(staff)
    _linked(pictures, staff, avatar_hash="h1", avatar_filename="ours.jpeg")
    console = PictureConsole([_talk("ours.jpeg")])
    await _run(console)
    assert pictures["links"][1]["avatar_hash"] == "h2"
    assert console.contacts[0]["avatar_filename"] == "talk-1.jpeg"
    pictures["staff"][0] = _with_icon(staff, None)
    summary = await _run(console)
    assert summary["errors"] == 0
    assert console.contacts[0]["avatar_filename"] is None
    assert pictures["links"][1]["avatar_hash"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("icon", ["h2", None])
@pytest.mark.parametrize("avatar", [{}, {"avatar_hash": "h1", "avatar_filename": "ours.jpeg"}])
async def test_picture_set_by_hand_in_talk_is_kept(pictures, icon, avatar):
    staff = _with_icon(_staff(1), icon)
    pictures["staff"].append(staff)
    _linked(pictures, staff, **avatar)
    console = PictureConsole([_talk("by-hand.jpeg")])
    await _run(console)
    assert console.puts == []
    pictures["staff"][0]["last_name"] = "Changed"
    await _run(console)
    assert console.contacts[0]["avatar_filename"] == "by-hand.jpeg"


@pytest.mark.asyncio
async def test_failed_picture_still_syncs_details_and_is_retried(pictures):
    pictures["staff"].append(_with_icon(_staff(1)))
    pictures["links"][1] = {"staff_id": 1, "talk_id": 5, "talk_uuid": "u5", "content_hash": "old", "last_error": None}
    console = PictureConsole([_talk()], refuse_pictures=True)
    summary = await _run(console)
    assert summary["errors"] == 1
    link = pictures["links"][1]
    assert link["content_hash"] == sync.contact_hash(sync.build_contact(pictures["staff"][0]))
    assert "413" in link["last_error"] and not link.get("avatar_hash")
    console.refuse_pictures = False
    assert (await _run(console))["errors"] == 0
    assert pictures["links"][1]["avatar_hash"] == "h1"


@pytest.mark.asyncio
async def test_picture_is_still_ours_when_talk_cannot_be_read_back(pictures):
    staff = _with_icon(_staff(1))
    pictures["staff"].append(staff)
    _linked(pictures, staff)
    console = PictureConsole([_talk()], fail_reread=True)
    await _run(console)
    assert pictures["links"][1]["avatar_hash"] == "h1"
    assert pictures["links"][1]["avatar_filename"] is None
    console.fail_reread = False
    await _run(console)
    assert len(console.puts) == 1
    assert pictures["links"][1]["avatar_filename"] == "talk-1.jpeg"


@pytest.mark.asyncio
async def test_picture_ownership_follows_a_contact_taken_over_from_ex_staff(pictures):
    gone = _with_icon({**_staff(1), "enabled": 0}, "old-company")
    new = _with_icon({**_staff(2), "enabled": 1}, "new-company")
    pictures["staff"] += [gone, new]
    _linked(pictures, gone, avatar_hash="old-company", avatar_filename="ours.jpeg")
    pictures["links"][1]["keep_as_ex_staff"] = 1
    console = PictureConsole([_talk("ours.jpeg")])
    summary = await _run(console)
    assert summary["errors"] == 0
    assert pictures["links"][2]["avatar_hash"] == "new-company"


@pytest.mark.asyncio
async def test_preview_changes_nothing(pictures):
    staff = _with_icon(_staff(1))
    pictures["staff"].append(staff)
    _linked(pictures, staff)
    console = PictureConsole([_talk()])
    summary = await sync.sync_contacts(SETTINGS, dry_run=True, transport=console.transport())
    assert summary["actions"][0]["picture"] == "send"
    assert console.puts == []
