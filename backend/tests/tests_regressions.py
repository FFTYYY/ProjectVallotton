"""
Behaviour that was once wrong, pinned so it stays right.

Each class is one rule, stated in its docstring, driven through the same
entry points the app uses (the HTTP views, run_generation, the patrol's
write, the provider's complete).
"""

from __future__ import annotations

import io
import json
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import Client, TestCase, override_settings
from PIL import Image

from core import ui_text
from core.models import (
    Attachment, Character, CharacterVariant, Conversation, Folder, LibraryProposal, Message,
    QuickPhrase, Setting,
)
from core.services import continuous, gensettings, jobs, library, library_lines, llm, pipeline, proposals
from core.services.providers import base, deepseek
from core.services.providers.base import LLMError

TEST_CREDS = {"APP_USERNAME": "yyy", "APP_PASSWORD": "pw"}
P = library.PROJECT_PREFIX


def _png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 96), (180, 190, 210)).save(buf, "PNG")
    return buf.getvalue()


def _draw(description: str) -> dict:
    return {"description": description, "expose": [], "inherits": "", "text": "", "size": "portrait"}


def _drawn(description: str) -> dict:
    return {
        "nai_prompts": {"size": "portrait", "base_prompt": f"tags for {description}",
                        "character_prompts": [], "negative_prompt": ""},
        "assembly": [],
        "answer": {"entries": {}, "positive": [], "negative": [], "prose": "", "subjects": [], "size": "portrait"},
        "asked": description, "reasoning": "", "lookups": [], "usage": {},
    }


def _lead(**extra) -> dict:
    return {"reply": "here you go", "settings": [], "characters": [], "edits": None,
            "draw": _draw("a picture"), "usage": {"prompt_tokens": 10}, **extra}


def _item(key, **kw) -> dict:
    return {"key": key, "note": kw.get("note", ""), "positive": kw.get("positive", ""),
            "negative": kw.get("negative", ""), "prose": kw.get("prose", "")}


class _Sync:
    """Background jobs run inline, and titles are not asked for."""

    def __init__(self):
        self.parts = [
            mock.patch.multiple(jobs, start_generation=pipeline.run_generation,
                                start_redraw=pipeline.run_redraw),
            mock.patch.object(pipeline.llm, "make_title", return_value=""),
        ]

    def __enter__(self):
        for p in self.parts:
            p.__enter__()

    def __exit__(self, *exc):
        for p in reversed(self.parts):
            p.__exit__(*exc)


@override_settings(**TEST_CREDS)
class _Logged(TestCase):
    def setUp(self):
        self.c = Client()
        self.c.force_login(get_user_model().objects.create_user(username="rg", password="x"))

    def post(self, url, body=None):
        return self.c.post(url, json.dumps(body or {}), content_type="application/json")


# ------------------------------------------------------------ continuous runs
class TheLastRoundOfARunIsRetriedToo(_Logged):
    """A failed turn is asked again while the run has retries left, on the
    last round as on any other; the run ends as failed only when they are
    spent."""

    def setUp(self):
        super().setUp()
        self.conv = Conversation.objects.create(title="run")
        QuickPhrase.objects.get_or_create(title="again", defaults={"content": "next one"})

    def _arm(self, rounds):
        with mock.patch.object(jobs, "start_generation"):
            r = self.c.post(f"/api/conversations/{self.conv.id}/messages",
                            {"text": "draw", "continuous_rounds": str(rounds)})
        self.assertEqual(r.status_code, 201)

    def _pending(self):
        return self.conv.messages.filter(role="assistant", archived=False, status="pending").first()

    def _end(self, status):
        Message.objects.filter(id=self._pending().id).update(status=status)
        with mock.patch.object(jobs, "start_generation"):
            continuous.reconcile(self.conv.id)

    def _summary(self):
        row = self.conv.messages.filter(role="system", notice_kind="continuous").first()
        return row.notice if row else None

    def test_a_last_round_that_fails_once_is_asked_again(self):
        self._arm(2)
        self._end("done")
        self._end("error")
        self.assertIsNotNone(self._pending())
        self.assertIsNone(self._summary())
        self._end("done")
        self.assertEqual(self._summary()["how"], "done")
        self.assertEqual(self._summary()["done"], 2)

    def test_a_run_ends_failed_once_its_retries_are_spent(self):
        self._arm(2)
        # two free retries, one paid from the rounds (which refills the free
        # ones), two more free ones: six failures before there is nothing left
        for _ in range(6):
            self.assertIsNotNone(self._pending())
            self._end("error")
        self.assertIsNone(self._pending())
        self.assertEqual(self._summary()["how"], "failed")

    def test_a_retry_paid_for_with_a_round_is_run(self):
        self._arm(2)
        for _ in range(3):   # two free retries, then one paid from the rounds
            self._end("error")
        self.assertIsNotNone(self._pending())
        self._end("done")
        self.assertEqual(self._summary()["how"], "done")
        self.assertEqual(self._summary()["done"], 1)


# ------------------------------------------------------------------- redraws
class ARedrawNeverUndoesTheTurn(_Logged):
    """A redraw adds to a finished turn: however it ends, the turn stays done
    with its reply, and only what the redraw itself did is noted on it."""

    def setUp(self):
        super().setUp()
        self.conv = Conversation.objects.create(title="redraw")
        Message.objects.create(conversation=self.conv, seq=1, role="user", content="draw", status="done")
        self.src = Message.objects.create(
            conversation=self.conv, seq=2, role="assistant", content="here it is", status="done", kind="image",
            nai_prompts={"base_prompt": "1girl", "character_prompts": [], "negative_prompt": "",
                         "size": "portrait", "n_images": 1},
            run_settled=True)
        att = Attachment(message=self.src, kind="generated", mime="image/png", position=0, seed=1)
        att.file.save("orig.png", ContentFile(_png()), save=True)

    def test_a_failed_redraw_leaves_the_turn_done_with_a_note(self):
        def boom(*a, **k):
            raise pipeline.novelai.NovelAIError("novelai HTTP 500", status=500)

        with _Sync(), mock.patch.object(pipeline.novelai, "generate_one", side_effect=boom):
            r = self.post(f"/api/messages/{self.src.id}/redraw")
        self.assertEqual(r.status_code, 201)
        self.src.refresh_from_db()
        self.assertEqual(self.src.status, "done")
        self.assertEqual(self.src.content, "here it is")
        self.assertIn("novelai HTTP 500", self.src.error)
        self.assertEqual(self.src.attachments.count(), 1)

    def test_a_redraw_stopped_before_painting_leaves_no_note(self):
        def stop_then_fail(*a, **k):
            Message.objects.filter(id=self.src.id, status="pending").update(status="cancelled",
                                                                           cancel_requested=True)
            raise pipeline.novelai.NovelAIError("cut off", status=500)

        with _Sync(), mock.patch.object(pipeline.novelai, "generate_one", side_effect=stop_then_fail):
            self.post(f"/api/messages/{self.src.id}/redraw")
        self.src.refresh_from_db()
        self.assertEqual(self.src.status, "done")
        self.assertEqual(self.src.error, "")


# ------------------------------------------------------- stop, then 重跑 at once
class AReplacedTurnLeavesNoEntriesBehind(_Logged):
    """Stop pressed while the picture is at NovelAI, then 重跑 straight away:
    when the stopped worker comes back, the turn it was running has been
    replaced, and none of its library writes land."""

    def setUp(self):
        super().setUp()
        self.conv = Conversation.objects.create(title="rerun")

    def _send(self, lead):
        conv, c = self.conv, self.c

        def generate(*a, **k):
            m = Message.objects.get(role="assistant", conversation=conv, archived=False)
            c.post(f"/api/messages/{m.id}/cancel")
            with mock.patch.object(jobs, "start_generation"):
                r = c.post(f"/api/conversations/{conv.id}/rerun", "{}", content_type="application/json")
            self.assertEqual(r.status_code, 201)
            return _png(), 7

        with _Sync(), mock.patch.object(pipeline.llm, "lead_turn", return_value=lead), \
                mock.patch.object(pipeline.llm, "draw", side_effect=lambda d, *a, **k: _drawn(d)), \
                mock.patch.object(pipeline.novelai, "generate_one", side_effect=generate):
            r = c.post(f"/api/conversations/{conv.id}/messages", {"text": "draw one", "n_images": "1"})
        self.assertEqual(r.status_code, 201)

    def test_its_conversation_entries_are_not_written(self):
        self._send(_lead(settings=[{"key": "rooftop", "note": "a rooftop at night", "positive": ["rooftop"],
                                    "negative": [], "prose": "", "category": ""}]))
        self.assertFalse(Setting.objects.filter(conversation=self.conv).exists())

    def test_its_project_edit_is_not_recorded(self):
        folder = Folder.objects.create(name="proj")
        self.conv.folder = folder
        self.conv.save()
        gensettings.merge(self.conv, {"auto_library": "all"})
        Setting.objects.create(folder=folder, title="style", category="style", positive=["oil painting (medium)"])
        edit = {"settings": [{"key": "@style", "category": "style", "note": "",
                              "positive": ["watercolor (medium)"], "negative": [], "prose": ""}],
                "characters": []}
        self._send(_lead(edits=edit))
        self.assertEqual(Setting.objects.get(folder=folder, title="style").positive, ["oil painting (medium)"])
        self.assertFalse(LibraryProposal.objects.filter(conversation=self.conv).exists())


# ------------------------------------------------------------- folder moves
class MovingAFolderDropsSelectionsOutOfReach(_Logged):
    """A folder that changes parent takes its conversations with it, and they
    let go of entries their new chain does not hold -- as a conversation
    moved on its own does."""

    def setUp(self):
        super().setUp()
        self.parent = Folder.objects.create(name="P")
        self.child = Folder.objects.create(name="C", parent=self.parent)
        self.style = Setting.objects.create(folder=self.parent, title="画风", content="厚涂")
        self.mine = Setting.objects.create(folder=self.child, title="雨", content="雨")
        self.conv = Conversation.objects.create(title="x", folder=self.child)
        self.conv.selected_settings.add(self.style, self.mine)

    def _selected(self):
        return set(self.conv.selected_settings.values_list("title", flat=True))

    def test_dragging_it_to_the_root(self):
        r = self.post("/api/projects/move", {"kind": "folder", "id": str(self.child.id), "parent_id": None})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._selected(), {"雨"})
        self.assertNotIn(self.style, library.selection_for(self.conv).settings)

    def test_reordering_it_in_place_keeps_everything(self):
        r = self.post("/api/projects/move",
                      {"kind": "folder", "id": str(self.child.id), "parent_id": str(self.parent.id), "index": 0})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self._selected(), {"画风", "雨"})

    def test_bringing_it_back_to_the_root_from_an_archived_parent(self):
        self.post(f"/api/folders/{self.parent.id}/archive", {"archived": True})
        self.post(f"/api/folders/{self.child.id}/archive", {"archived": False})
        self.child.refresh_from_db()
        self.assertIsNone(self.child.parent_id)
        self.assertEqual(self._selected(), {"雨"})


# ------------------------------------------------------------------ proposals
class AProposalForAProjectLeftBehindIsNotWritten(_Logged):
    """A proposal edits the project it was raised in. Once the conversation
    has moved out of that project it can be dismissed, not approved: written
    there, it would land where the conversation cannot see it."""

    def setUp(self):
        super().setUp()
        self.a = Folder.objects.create(name="A")
        self.b = Folder.objects.create(name="B")
        self.conv = Conversation.objects.create(title="x", folder=self.a)
        self.own = Setting.objects.create(conversation=self.conv, title="雨", content="下雨", positive=["rain"])
        self.conv.selected_settings.add(self.own)
        turn = Message.objects.create(conversation=self.conv, seq=2, role="assistant", status="done")
        self.p = proposals.record(self.conv, turn, {
            "settings": [_item(P + "雨", note="下雨", positive="rain"), _item(P + "雪", note="下雪", positive="snow")],
            "characters": []})

    def test_approving_after_a_move_is_refused_and_writes_nothing(self):
        self.post(f"/api/conversations/{self.conv.id}/folder", {"folder_id": str(self.b.id)})
        r = self.post(f"/api/proposals/{self.p.id}/resolve", {"approve": True})
        self.assertEqual(r.status_code, 409)
        self.assertIn("A", r.json()["error"])
        self.own.refresh_from_db()
        self.assertEqual(self.own.conversation_id, self.conv.id)
        self.assertFalse(Setting.objects.filter(folder=self.a).exists())
        self.p.refresh_from_db()
        self.assertEqual(self.p.status, "pending")
        r = self.post(f"/api/proposals/{self.p.id}/resolve", {"approve": False})
        self.assertEqual(r.json()["status"], "rejected")

    def test_a_move_into_a_subfolder_keeps_the_project_in_reach(self):
        sub = Folder.objects.create(name="A1", parent=self.a)
        self.post(f"/api/conversations/{self.conv.id}/folder", {"folder_id": str(sub.id)})
        r = self.post(f"/api/proposals/{self.p.id}/resolve", {"approve": True})
        self.assertEqual(r.status_code, 200)
        self.assertTrue(Setting.objects.filter(folder=self.a, title="雪").exists())


# --------------------------------------------------------------------- patrol
@override_settings(**TEST_CREDS)
class ThePatrolWritesOnlyOverWhatItWasShown(TestCase):
    """The patrol's answer replaces the entry it was given. If the entry
    changed during the call -- a hand edit, the lead rewriting it -- the
    newer write stands."""

    def setUp(self):
        self.c = Client()
        self.c.force_login(get_user_model().objects.create_user(username="pt", password="x"))

    def _edit(self, s, body):
        r = self.c.patch(f"/api/settings/{s.id}", json.dumps(body), content_type="application/json")
        self.assertEqual(r.status_code, 200)
        return r.json()

    def test_a_hand_edit_during_the_call_is_kept(self):
        s = Setting.objects.create(folder=Folder.objects.create(name="A"), title="画风", content="old")
        self.assertTrue(self._edit(s, {"content": "水彩，柔和"})["lines_stale"])

        def fill(brief):
            self._edit(s, {"positive": "watercolor, MY_TAG"})
            return {"positive": ["watercolor"], "negative": [], "prose": "soft"}, {}

        with mock.patch.object(llm, "fill_entry", side_effect=fill):
            self.assertFalse(library_lines.write(library_lines.stale()[0]))
        s.refresh_from_db()
        self.assertIn("MY_TAG", s.positive)

    def test_the_leads_write_during_the_call_is_kept(self):
        conv = Conversation.objects.create(title="x")
        library.write_conversation_entries(conv, 2, [_item("天台", note="天台", positive="rooftop")], [])
        s = Setting.objects.get(conversation=conv, title="天台")
        self._edit(s, {"content": "天台，夜里"})

        def fill(brief):
            library.write_conversation_entries(
                conv, 4, [_item("天台", note="天台，夜里", positive="rooftop, night, LEAD_TAG")], [])
            return {"positive": ["rooftop", "night"], "negative": [], "prose": ""}, {}

        with mock.patch.object(llm, "fill_entry", side_effect=fill):
            library_lines.write(library_lines.stale()[0])
        s.refresh_from_db()
        self.assertIn("LEAD_TAG", s.positive)
        self.assertFalse(s.lines_stale)

    def test_an_edit_right_after_a_fill_does_not_wait_out_the_failure_rest(self):
        s = Setting.objects.create(folder=Folder.objects.create(name="A"), title="画风", content="")
        self._edit(s, {"content": "水彩"})
        with mock.patch.object(llm, "fill_entry",
                               return_value=({"positive": ["watercolor"], "negative": [], "prose": ""}, {})):
            self.assertEqual(library_lines.sweep(), 1)
        self.assertTrue(self._edit(s, {"content": "油画"})["lines_stale"])
        self.assertEqual([o.id for o in library_lines.stale()], [s.id])


# ----------------------------------------------------------------- entry names
class EntryNamesCannotBeKeySyntax(_Logged):
    """Entries are named to the models by key, where `@`, `/` and a leading
    `-` mean something. A name a person gives cannot contain them; one from
    before the rule can be kept while the rest of the entry is edited."""

    def test_new_entries(self):
        folder = Folder.objects.create(name="F")
        conv = Conversation.objects.create(title="x")
        for url, body in [
            (f"/api/folders/{folder.id}/settings", {"title": "白天/夜晚"}),
            (f"/api/folders/{folder.id}/characters", {"name": "AC/DC"}),
            (f"/api/conversations/{conv.id}/settings", {"title": "@home"}),
            (f"/api/conversations/{conv.id}/characters", {"name": "-林"}),
        ]:
            r = self.post(url, body)
            self.assertEqual(r.status_code, 400, url)
            self.assertEqual(r.json()["error"], ui_text.ENTRY_NAME_RESERVED_CHARS)
        self.assertEqual(self.post(f"/api/folders/{folder.id}/settings", {"title": "白天与夜晚"}).status_code, 201)

    def test_renames_and_costumes(self):
        lin = Character.objects.create(folder=Folder.objects.create(name="F"), name="林")
        r = self.c.patch(f"/api/characters/{lin.id}", json.dumps({"name": "林/影"}), content_type="application/json")
        self.assertEqual(r.status_code, 400)
        r = self.post(f"/api/characters/{lin.id}/variants", {"title": "@校服"})
        self.assertEqual(r.status_code, 400)

    def test_an_old_name_survives_an_unrelated_edit(self):
        s = Setting.objects.create(folder=Folder.objects.create(name="F"), title="白天/夜晚", content="")
        r = self.c.patch(f"/api/settings/{s.id}", json.dumps({"title": "白天/夜晚", "content": "黄昏"}),
                         content_type="application/json")
        self.assertEqual(r.status_code, 200)


# ---------------------------------------------------------------------- roads
@override_settings(LLM_PROVIDER="deepseek", DEEPSEEK_API_KEY="k", OPENROUTER_API_KEY="or",
                   DEEPSEEK_RETRIES=1, LLM_ANSWER_SECONDS=None)
class ARoadThatAnswersWithAFailureIsSteppedOver(TestCase):
    """A 200 whose body is a failure -- an error object, a vendor out of
    capacity, something that is not JSON -- is the road failing, and the
    request moves to the next road; one that is about the request stays
    with it."""

    GOOD = json.dumps({"choices": [{"message": {"content": '{"x": 1}'}, "finish_reason": "stop"}],
                       "usage": {}}).encode()

    def setUp(self):
        deepseek._known = base.Roads(blocked_for=1800.0)

    def _complete(self, official: bytes):
        hits: list[str] = []

        def read(client, url, headers, payload, answer_seconds):
            hits.append("openrouter" if "openrouter" in url else "deepseek")
            return 200, (self.GOOD if "openrouter" in url else official)

        with mock.patch.object(base, "_read_in_time", side_effect=read), mock.patch.object(base.time, "sleep"):
            out = deepseek.DeepSeekProvider().complete(
                system="s", messages=[{"role": "user", "content": "hi"}], schema=llm.DRAW_SCHEMA, timeout=5)
        return out, hits

    def _assert_stepped_over(self, official: bytes):
        out, hits = self._complete(official)
        self.assertEqual(out.parsed, {"x": 1})
        self.assertEqual(hits, ["deepseek", "openrouter"])
        self.assertTrue(deepseek._known.blocked(deepseek.DeepSeekProvider()._roads()[0]))

    def test_out_of_capacity(self):
        self._assert_stepped_over(json.dumps({
            "choices": [{"message": {"content": ""}, "finish_reason": "insufficient_system_resource"}]}).encode())

    def test_an_error_object(self):
        self._assert_stepped_over(json.dumps({"error": {"message": "Provider returned error", "code": 502}}).encode())

    def test_a_body_that_is_not_json(self):
        self._assert_stepped_over(b"\n\n\n\n")

    def test_an_error_about_the_request_stays_with_it(self):
        with self.assertRaises(LLMError) as caught:
            self._complete(json.dumps({"error": {"message": "context too long", "code": 400}}).encode())
        self.assertEqual(caught.exception.status, 400)


# ------------------------------------------------------------ booleans, as said
class AnEntryTurnedDownStaysOut(TestCase):
    """`use` is read by meaning: an answer that writes it as the string
    "false" leaves the entry out, as false does. And the sample a provider
    without native structured output is shown draws booleans and numbers
    bare, the way they are to be written."""

    def test_use_written_as_a_word(self):
        from core.services import assemble

        for said, used in [(False, False), ("false", False), ("False", False), ("no", False), ("0", False),
                           (True, True), ("true", True), (None, True), ("", True)]:
            parsed = {"entries": [{"key": "林/泳装", "use": said}]}
            self.assertIs(assemble.clean_answer(parsed)["entries"]["林/泳装"]["use"], used, said)

    def test_the_sample_draws_non_strings_bare(self):
        from core.services.providers.base import schema_prose

        prose = schema_prose(llm.DRAW_SCHEMA)
        self.assertIn('"use": true | false,', prose)
        self.assertNotIn('"<true|false>"', prose)
        self.assertIn('"center_x": <number> | null', prose)
        self.assertNotIn(" | \"", schema_prose(llm.LEAD_SCHEMA))   # no empty enum choice


# ------------------------------------------------------------ reflection notes
class AReflectionRoundSeesWhatThePictureExposed(TestCase):
    """The note in front of a reflection round names the entries the picture
    it is looking at exposed, as the ordinary history's note does: a round's
    `expose` adds to and takes from that list."""

    def test_the_note_names_the_exposure(self):
        from core.services import reflection

        seen = []

        def look(messages, on_retry=None, check=None):
            seen.append(json.dumps(messages, ensure_ascii=False))
            return {"reply": "ok", "settings": [], "characters": [], "edits": None, "draw": None, "usage": {}}

        att = object()
        hooks = reflection.Hooks(
            redraw=lambda v: ({}, []), check_cancel=lambda: None, set_phase=lambda p: None,
            image_url=lambda a: "data:image/png;base64,AA", exposed=lambda: ["@画风", "@苏棠", "@苏棠/通勤装"],
        )
        with mock.patch.object(llm, "reflect_turn", side_effect=look):
            reflection.run(base_history=[], first_reply="", brief=_draw("x"),
                           nai_prompts={"base_prompt": "1girl", "draw_id": "abc234"},
                           images=[att], rounds=1, hooks=hooks)
        self.assertIn("这次绘图暴露给绘图AI的条目：@画风、@苏棠、@苏棠/通勤装", seen[0])


# ------------------------------------------------------------------- edits
class AnEditIsDrawnAsAChangeToThePictureItContinues(_Logged):
    """An edit shows the drawing model the picture it continues -- that
    picture's description and the answer it was drawn from -- so what the
    request does not touch is copied rather than translated again. A new
    picture is shown nothing of the kind."""

    def setUp(self):
        super().setUp()
        self.conv = Conversation.objects.create(title="edit")

    def test_the_edit_carries_the_previous_answer(self):
        seen: list = []

        def drawn(description, exposed, *, text="", size="", previous=None, on_retry=None, on_lookup=None):
            seen.append(previous)
            out = _drawn(description)
            out["answer"] = {**out["answer"], "positive": [f"for {description}"]}
            return out

        def lead(messages, **kw):
            first = Message.objects.filter(conversation=self.conv, role="assistant", status="done").first()
            if first is None:
                return _lead()
            return _lead(draw={**_draw("the same, holding a cup"),
                               "inherits": first.nai_prompts["draw_id"]})

        with _Sync(), mock.patch.object(pipeline.llm, "lead_turn", side_effect=lead), \
                mock.patch.object(pipeline.llm, "draw", side_effect=drawn), \
                mock.patch.object(pipeline.novelai, "generate_one", return_value=(_png(), 7)):
            for text in ("draw one", "give her a cup"):
                r = self.c.post(f"/api/conversations/{self.conv.id}/messages", {"text": text, "n_images": "1"})
                self.assertEqual(r.status_code, 201)
        self.assertIsNone(seen[0])
        self.assertEqual(seen[1]["description"], "a picture")
        self.assertEqual(seen[1]["answer"]["positive"], ["for a picture"])

    def test_the_drawing_message_shows_it_in_the_shape_it_answers_in(self):
        from core.prompts import wording
        from core.services import assemble

        answer = assemble.clean_answer({
            "entries": [{"key": "林晚", "use": True, "add_positive": "holding book, sitting",
                         "remove_prose": "She stands."}],
            "positive": "1girl, solo", "prose": "Sunlight from the left.", "size": "portrait"})
        asked = llm.format_draw("new", [], previous={"description": "old", "answer": answer})
        self.assertIn(wording.DRAW_PREVIOUS_DESCRIPTION_HEADING + "\nold", asked)
        shown = json.loads(asked.split(wording.DRAW_PREVIOUS_ANSWER_HEADING + "\n", 1)[1].split("\n\n")[0])
        self.assertEqual(assemble.clean_answer(shown), answer)
        self.assertNotIn(wording.DRAW_PREVIOUS_ANSWER_HEADING, llm.format_draw("new", []))
