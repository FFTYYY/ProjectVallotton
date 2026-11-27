"""
NovelAI Diffusion V5 Precise Reference:
  * per-conversation setting defaults to OFF (costs 5 Anlas/ref outside Opus)
  * reference images bind to Setting / Character / CharacterVariant via upload
    or attachment_id (from any generated/uploaded chat image) and serve cleanly
  * automatic mode & strength orchestration (single char, costume swap, style,
    scene + fresh seed, 2-OC horizontal composite stitch, OC+IP outfit guard,
    low-quality V4.5 skip)
  * reflection rounds keep carrying precise references on every redraw
  * branch / rerun / promote preserve bound reference images
  * single-account serialization in novelai._generate_one & sequential _paint
"""

from __future__ import annotations

import base64
import io
import json
import threading
import time
from unittest import mock

from PIL import Image
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, SimpleTestCase, TestCase, override_settings

from core import i18n, ui_text
from core.models import (
    Attachment,
    Character,
    CharacterVariant,
    Conversation,
    Folder,
    Message,
    ReferenceImage,
    Setting,
)
from core.services import gensettings, library, novelai, pipeline, precise_ref

TEST_CREDS = {"APP_USERNAME": "yyy", "APP_PASSWORD": "pw"}


def _png_bytes(size: tuple[int, int] = (200, 300), color: tuple[int, int, int] = (120, 160, 210)) -> bytes:
    img = Image.new("RGB", size, color)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_ref(size: tuple[int, int] = (200, 300), color: tuple[int, int, int] = (100, 140, 200)) -> ReferenceImage:
    data = _png_bytes(size=size, color=color)
    ref = ReferenceImage(mime="image/png", width=size[0], height=size[1], size_bytes=len(data))
    ref.file.save("sheet.png", ContentFile(data), save=True)
    return ref


class PreciseRefPlannerTests(SimpleTestCase):
    def _char(self, key: str, ref_id: str | None = None) -> dict:
        d = {"kind": "character", "key": key, "shown_key": key}
        if ref_id:
            d["ref_image_id"] = ref_id
        return d

    def _variant(self, char: str, title: str, ref_id: str | None = None) -> dict:
        d = {"kind": "variant", "key": f"{char}/{title}", "character": char}
        if ref_id:
            d["ref_image_id"] = ref_id
        return d

    def _setting(self, key: str, category: str = "", ref_id: str | None = None) -> dict:
        d = {"kind": "setting", "key": key, "category": category}
        if ref_id:
            d["ref_image_id"] = ref_id
        return d

    def test_disabled_returns_nothing(self):
        exposed = [self._char("Alice", "r1")]
        assembly = [{"key": "Alice", "kind": "character", "used": True}]
        chars = [{"key": "Alice", "prompt": "1girl", "negative": ""}]
        refs, notes, reset = precise_ref.plan_references(
            exposed, assembly, chars, tier="mid", enabled=False
        )
        self.assertEqual(refs, [])
        self.assertEqual(notes, [])
        self.assertFalse(reset)

    def test_low_quality_skips_with_note(self):
        exposed = [self._char("Alice", "r1")]
        assembly = [{"key": "Alice", "kind": "character", "used": True}]
        chars = [{"key": "Alice", "prompt": "1girl", "negative": ""}]
        with i18n.use("zh"):
            refs, notes, reset = precise_ref.plan_references(
                exposed, assembly, chars, tier="low", enabled=True
            )
            self.assertEqual(refs, [])
            self.assertEqual(notes, [ui_text.PRECISE_REF_SKIPPED_LOW_QUALITY])
            self.assertFalse(reset)

    def test_single_character_without_costume_uses_mainoutfit(self):
        exposed = [self._char("Alice", "r1"), self._variant("Alice", "日常")]
        assembly = [
            {"key": "Alice", "kind": "character", "used": True},
            {"key": "Alice/日常", "kind": "variant", "used": True},
        ]
        chars = [{"key": "Alice", "prompt": "1girl", "negative": ""}]
        refs, notes, reset = precise_ref.plan_references(
            exposed, assembly, chars, tier="mid", enabled=True
        )
        self.assertEqual(notes, [])
        self.assertFalse(reset)
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["mode"], "character_mainoutfit")
        self.assertEqual(refs[0]["strength"], 1.0)
        self.assertEqual(refs[0]["ref_image_id"], "r1")

    def test_single_character_with_costume_and_style_disentangles_all_three(self):
        exposed = [
            self._char("Alice", "r_char"),
            self._variant("Alice", "礼服", "r_dress"),
            self._setting("水彩画风", "画风", "r_style"),
        ]
        assembly = [
            {"key": "Alice", "kind": "character", "used": True},
            {"key": "Alice/礼服", "kind": "variant", "used": True},
            {"key": "水彩画风", "kind": "setting", "used": True},
        ]
        chars = [{"key": "Alice", "prompt": "1girl", "negative": ""}]
        refs, notes, reset = precise_ref.plan_references(
            exposed, assembly, chars, tier="high", enabled=True
        )
        self.assertEqual(notes, [])
        self.assertFalse(reset)
        self.assertEqual(
            [(r["mode"], r["strength"], r["ref_image_id"]) for r in refs],
            [
                ("character", 1.0, "r_char"),
                ("costume", 1.5, "r_dress"),
                ("style", 2.0, "r_style"),
            ],
        )

    def test_oc_plus_ip_downgrades_oc_to_character_without_outfit_lock(self):
        exposed = [self._char("OC", "r_oc"), self._char("Asuka", None)]
        assembly = [
            {"key": "OC", "kind": "character", "used": True},
            {"key": "Asuka", "kind": "character", "used": True},
        ]
        chars = [
            {"key": "OC", "prompt": "1girl", "negative": ""},
            {"key": "Asuka", "prompt": "1girl, souryuu asuka langley", "negative": ""},
        ]
        refs, _, _ = precise_ref.plan_references(
            exposed, assembly, chars, tier="mid", enabled=True
        )
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs[0]["mode"], "character")
        self.assertEqual(refs[0]["strength"], 0.8)

    def test_two_ocs_auto_stitch_into_one_composite_ref_and_fill_coords(self):
        exposed = [self._char("OC1", "r1"), self._char("OC2", "r2")]
        assembly = [
            {"key": "OC1", "kind": "character", "used": True},
            {"key": "OC2", "kind": "character", "used": True},
        ]
        chars = [
            {"key": "OC1", "prompt": "1girl, silver hair", "negative": "", "center_x": None, "center_y": None},
            {"key": "OC2", "prompt": "1boy, black hair", "negative": "", "center_x": None, "center_y": None},
        ]
        refs, _, _ = precise_ref.plan_references(
            exposed, assembly, chars, tier="mid", enabled=True
        )
        self.assertEqual(len(refs), 1)
        self.assertTrue(refs[0]["composite"])
        self.assertEqual(refs[0]["ref_image_ids"], ["r1", "r2"])
        self.assertEqual(refs[0]["mode"], "character_mainoutfit")
        with_coords = precise_ref.ensure_multi_char_coords(chars, refs)
        self.assertEqual(with_coords[0]["center_x"], 0.28)
        self.assertEqual(with_coords[1]["center_x"], 0.72)

    def test_scene_setting_requests_fresh_seed(self):
        exposed = [
            self._char("Alice", "r1"),
            self._setting("雨夜书店", "场景", "r_scene"),
        ]
        assembly = [
            {"key": "Alice", "kind": "character", "used": True},
            {"key": "雨夜书店", "kind": "setting", "used": True},
        ]
        chars = [{"key": "Alice", "prompt": "1girl", "negative": ""}]
        refs, _, reset = precise_ref.plan_references(
            exposed, assembly, chars, tier="mid", enabled=True
        )
        self.assertTrue(reset)
        self.assertEqual([r["mode"] for r in refs], ["character_mainoutfit", "style"])
        self.assertEqual(refs[1]["strength"], 1.3)

    def test_prepare_and_stitch_produce_valid_v5_bucket_pngs(self):
        portrait = precise_ref.prepare_reference_png(_png_bytes((400, 600)))
        im = Image.open(io.BytesIO(portrait))
        self.assertEqual(im.size, (832, 1216))

        stitched = precise_ref.stitch_two_characters_png(
            _png_bytes((400, 600), (200, 50, 50)),
            _png_bytes((400, 600), (50, 50, 200)),
        )
        sim = Image.open(io.BytesIO(stitched))
        self.assertEqual(sim.size, (1216, 832))

    def test_novelai_payload_embeds_director_reference_fields(self):
        b64 = base64.b64encode(_png_bytes((64, 64))).decode("ascii")
        payload = novelai._build_payload(
            "1girl",
            [],
            "",
            "portrait",
            12345,
            tier="mid",
            precise_refs=[{"image_b64": b64, "mode": "character_mainoutfit", "strength": 1.0}],
        )
        params = payload["parameters"]
        self.assertEqual(params["director_reference_images"], [b64])
        self.assertEqual(
            params["director_reference_descriptions"],
            [{"caption": {"base_caption": "character_mainoutfit", "char_captions": []}, "legacy_uc": False}],
        )
        self.assertEqual(params["director_reference_information_extracted"], [1.0])
        self.assertEqual(params["director_reference_strength_values"], [1.0])
        self.assertEqual(params["director_reference_secondary_strength_values"], [0.0])

    def test_novelai_account_lock_serializes_concurrent_calls(self):
        active = 0
        peak = 0
        guard = threading.Lock()

        def fake_locked(_payload):
            nonlocal active, peak
            with guard:
                active += 1
                peak = max(peak, active)
            time.sleep(0.03)
            with guard:
                active -= 1
            return b"png"

        with mock.patch.object(novelai, "_generate_one_locked", side_effect=fake_locked):
            threads = [
                threading.Thread(target=novelai._generate_one, args=({"input": "x"},))
                for _ in range(3)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(peak, 1)


@override_settings(**TEST_CREDS, FAKE_NOVELAI=False)
class PreciseRefApiAndPipelineTests(TestCase):
    def setUp(self):
        self.client = Client()
        self.client.force_login(
            get_user_model().objects.create_user(username="p", password="x")
        )
        self.folder = Folder.objects.create(name="proj")
        self.char = Character.objects.create(folder=self.folder, name="艾莉丝", description="银发")
        self.variant = CharacterVariant.objects.create(character=self.char, title="常服", content="白裙")
        self.setting = Setting.objects.create(folder=self.folder, title="油画风", category="画风", content="油画")

    def test_precise_ref_defaults_to_false_on_new_conversation(self):
        self.assertFalse(gensettings.DEFAULTS["precise_ref"])
        r = self.client.post("/api/conversations", "{}", content_type="application/json")
        self.assertEqual(r.status_code, 201)
        self.assertFalse(r.json()["gen_settings"]["precise_ref"])

    def test_upload_serve_and_delete_entry_ref_images(self):
        img = SimpleUploadedFile("alice.png", _png_bytes((240, 360)), content_type="image/png")
        r = self.client.post(f"/api/characters/{self.char.id}/ref-image", {"image": img})
        self.assertEqual(r.status_code, 200)
        ref = r.json()["ref_image"]
        self.assertIsNotNone(ref)
        self.assertEqual((ref["width"], ref["height"]), (240, 360))

        # Both full image and thumbnail serve cleanly
        self.assertEqual(self.client.get(ref["url"]).status_code, 200)
        thumb = self.client.get(ref["thumb_url"])
        self.assertEqual(thumb.status_code, 200)
        self.assertEqual(thumb["Content-Type"], "image/jpeg")

        # Clearing removes the binding from the entry
        r_del = self.client.delete(f"/api/characters/{self.char.id}/ref-image")
        self.assertEqual(r_del.status_code, 200)
        self.assertIsNone(r_del.json()["ref_image"])

    def test_bind_from_chat_attachment_id_to_setting_and_variant(self):
        conv = Conversation.objects.create(title="c", folder=self.folder)
        msg = Message.objects.create(conversation=conv, seq=1, role="assistant", status="done", kind="image")
        att = Attachment(message=msg, kind="generated", mime="image/png", width=128, height=192)
        att.file.save("gen.png", ContentFile(_png_bytes((128, 192))), save=True)

        for url in (
            f"/api/variants/{self.variant.id}/ref-image",
            f"/api/settings/{self.setting.id}/ref-image",
        ):
            r = self.client.post(
                url,
                json.dumps({"attachment_id": str(att.id)}),
                content_type="application/json",
            )
            self.assertEqual(r.status_code, 200, r.content[:200])
            self.assertIsNotNone(r.json()["ref_image"])

    def test_pipeline_and_reflection_pass_precise_refs_to_novelai(self):
        ref = _make_ref((200, 300))
        self.char.ref_image = ref
        self.char.save(update_fields=["ref_image"])
        conv = Conversation.objects.create(
            title="c",
            folder=self.folder,
            gen_settings={**gensettings.DEFAULTS, "precise_ref": True, "reflection_rounds": 1},
        )
        conv.selected_variants.add(self.variant)
        Message.objects.create(conversation=conv, seq=1, role="user", status="done", content="画艾莉丝")
        asst = Message.objects.create(
            conversation=conv,
            seq=2,
            role="assistant",
            status="pending",
            force_n_images=1,
            force_reflection_rounds=1,
            precise_ref=True,
        )

        # Library prompt text mentions the bound reference image
        prompt_text = library.as_prompt_text(library.selection_for(conv))
        self.assertIn("含参考图", prompt_text)

        lead_answer = {
            "reply": "好的",
            "settings": [],
            "characters": [],
            "edits": None,
            "draw": {
                "description": "艾莉丝站在窗边",
                "expose": ["@艾莉丝/常服"],
                "inherits": "",
                "text": "",
                "size": "portrait",
            },
        }
        reflect_verdict = {
            "reply": "把光线调暖一点再画一次",
            "settings": [],
            "characters": [],
            "edits": None,
            "draw": {
                "description": "艾莉丝站在暖光窗边",
                "expose": ["@艾莉丝/常服"],
                "inherits": "",
                "text": "",
                "size": "portrait",
            },
        }
        draw_calls = {"n": 0}

        def fake_draw(*_a, **_k):
            draw_calls["n"] += 1
            return {
                "asked": {},
                "answer": {
                    "entries": {"艾莉丝": {"use": True}, "艾莉丝/常服": {"use": True}},
                    "positive": ["1girl", f"lighting_{draw_calls['n']}"],
                    "negative": [],
                    "prose": "",
                    "subjects": [{"key": "艾莉丝", "center_x": None, "center_y": None}],
                    "size": "portrait",
                },
                "assembly": [
                    {"key": "艾莉丝", "kind": "character", "used": True, "positive": ["silver hair"], "negative": [], "prose": ""},
                    {"key": "艾莉丝/常服", "kind": "variant", "used": True, "positive": ["white dress"], "negative": [], "prose": ""},
                ],
                "nai_prompts": {
                    "size": "portrait",
                    "base_prompt": f"1girl, lighting_{draw_calls['n']}",
                    "character_prompts": [{"key": "艾莉丝", "prompt": "silver hair, white dress", "negative": "", "center_x": None, "center_y": None}],
                    "negative_prompt": "lowres",
                },
            }

        seen_refs = []

        def fake_gen(*_a, **kw):
            seen_refs.append(kw.get("precise_refs"))
            return _png_bytes((832, 1216)), 100 + len(seen_refs)

        with (
            mock.patch.object(pipeline.llm, "lead_turn", return_value=lead_answer),
            mock.patch.object(pipeline.llm, "draw", side_effect=fake_draw),
            mock.patch.object(pipeline.reflection.llm, "reflect_turn", return_value=reflect_verdict),
            mock.patch.object(pipeline.novelai, "generate_one", side_effect=fake_gen),
        ):
            pipeline.run_generation(asst.id)

        asst.refresh_from_db()
        self.assertEqual(asst.status, "done")
        # Both the initial draw AND the reflection redraw received precise_refs!
        self.assertEqual(len(seen_refs), 2)
        for call_refs in seen_refs:
            self.assertIsNotNone(call_refs)
            self.assertEqual(len(call_refs), 1)
            self.assertEqual(call_refs[0]["mode"], "character_mainoutfit")
            self.assertEqual(call_refs[0]["strength"], 1.0)
        # And the stored nai_prompts retains precise_refs for redraw & inspector
        self.assertEqual(len(asst.nai_prompts["precise_refs"]), 1)
        self.assertEqual(asst.nai_prompts["precise_refs"][0]["ref_image_id"], str(ref.id))

    def test_branch_preserves_own_layer_ref_image_and_precise_ref_setting(self):
        ref = _make_ref()
        conv = Conversation.objects.create(
            title="orig",
            gen_settings={**gensettings.DEFAULTS, "precise_ref": True},
        )
        own_char = Character.objects.create(conversation=conv, name="临时角色", ref_image=ref)
        own_v = CharacterVariant.objects.create(character=own_char, title="默认")
        conv.selected_variants.add(own_v)
        msg = Message.objects.create(conversation=conv, seq=1, role="user", status="done", content="hi")

        r = self.client.post(f"/api/messages/{msg.id}/branch")
        self.assertEqual(r.status_code, 201)
        branch = Conversation.objects.get(id=r.json()["id"])
        self.assertTrue(gensettings.of(branch)["precise_ref"])
        copied = branch.own_characters.get(name="临时角色")
        self.assertEqual(copied.ref_image_id, ref.id)


@override_settings(**TEST_CREDS, MCP_TOKEN="mcp-secret", FAKE_NOVELAI=False)
class PreciseRefMcpTests(TestCase):
    def _headers(self) -> dict[str, str]:
        return {"Authorization": "Bearer mcp-secret"}

    def _wire_img(self, filename: str = "sheet.png", **extra) -> dict:
        return {
            "filename": filename,
            "content_type": "image/png",
            "data_base64": base64.b64encode(_png_bytes((200, 300))).decode("ascii"),
            **extra,
        }

    def test_mcp_generate_sends_precise_refs_with_mode_default_strengths(self):
        seen_calls = []

        def fake_gen(*args, **kw):
            seen_calls.append((args, kw))
            return _png_bytes((832, 1216)), 777

        with mock.patch.object(pipeline.novelai, "generate_one", side_effect=fake_gen):
            r = self.client.post(
                "/api/internal/generate",
                json.dumps({
                    "base_prompt": "1girl, cafe",
                    "character_prompts": [{"prompt": "silver hair", "negative": "red hair"}],
                    "size": "portrait",
                    "seed": 777,
                    "precise_refs": [
                        self._wire_img("alice.png", mode="character"),
                        self._wire_img("dress.png", mode="costume"),
                        self._wire_img("oil.png", mode="style"),
                    ],
                }),
                content_type="application/json",
                headers=self._headers(),
            )

        self.assertEqual(r.status_code, 200, r.content[:200])
        data = r.json()
        self.assertTrue(data["ok"])
        self.assertEqual(data["seeds"], [777])
        self.assertEqual(len(data["precise_refs"]), 3)
        self.assertEqual(len(seen_calls), 1)
        _, kw = seen_calls[0]
        self.assertEqual(kw["seed"], 777)
        refs = kw["precise_refs"]
        self.assertEqual(
            [(x["mode"], x["strength"]) for x in refs],
            [("character", 1.0), ("costume", 1.5), ("style", 2.0)],
        )

    def test_mcp_generate_rejects_more_than_three_precise_refs(self):
        r = self.client.post(
            "/api/internal/generate",
            json.dumps({
                "base_prompt": "1girl",
                "precise_refs": [self._wire_img(f"r{i}.png") for i in range(4)],
            }),
            content_type="application/json",
            headers=self._headers(),
        )
        self.assertEqual(r.status_code, 400)

    def test_mcp_chat_with_precise_ref_true_uses_direct_images_and_keeps_them_in_reflection(self):
        conv = Conversation.objects.create(
            title="mcp",
            source="mcp",
            gen_settings={**gensettings.DEFAULTS, "reflection_rounds": 1},
        )
        lead_answer = {
            "reply": "好的",
            "settings": [],
            "characters": [],
            "edits": None,
            "draw": {
                "description": "女孩在咖啡馆",
                "expose": [],
                "inherits": "",
                "text": "",
                "size": "portrait",
            },
        }
        reflect_verdict = {
            "reply": "加一点暖光再画一次",
            "settings": [],
            "characters": [],
            "edits": None,
            "draw": {
                "description": "女孩在暖光咖啡馆",
                "expose": [],
                "inherits": "",
                "text": "",
                "size": "portrait",
            },
        }
        draw_n = {"i": 0}

        def fake_draw(*_a, **_k):
            draw_n["i"] += 1
            return {
                "asked": {},
                "answer": {
                    "entries": {},
                    "positive": ["1girl", f"warm_{draw_n['i']}"],
                    "negative": [],
                    "prose": "",
                    "subjects": [],
                    "size": "portrait",
                },
                "assembly": [],
                "nai_prompts": {
                    "size": "portrait",
                    "base_prompt": f"1girl, cafe, warm_{draw_n['i']}",
                    "character_prompts": [],
                    "negative_prompt": "lowres",
                },
            }

        seen_refs = []

        def fake_gen(*_a, **kw):
            seen_refs.append(kw.get("precise_refs"))
            return _png_bytes((832, 1216)), 200 + len(seen_refs)

        with (
            mock.patch.object(pipeline.llm, "lead_turn", return_value=lead_answer),
            mock.patch.object(pipeline.llm, "draw", side_effect=fake_draw),
            mock.patch.object(pipeline.reflection.llm, "reflect_turn", return_value=reflect_verdict),
            mock.patch.object(pipeline.novelai, "generate_one", side_effect=fake_gen),
        ):
            r = self.client.post(
                "/api/internal/chat",
                json.dumps({
                    "conversation_id": str(conv.id),
                    "message": "按这张立绘画她在咖啡馆",
                    "precise_ref": True,
                    "images": [self._wire_img("oc.png", mode="character_mainoutfit", strength=1.1)],
                }),
                content_type="application/json",
                headers=self._headers(),
            )

        self.assertEqual(r.status_code, 200, r.content[:200])
        body = r.json()
        self.assertTrue(body["ok"])
        self.assertEqual(len(seen_refs), 2)
        for call_refs in seen_refs:
            self.assertEqual(len(call_refs), 1)
            self.assertEqual(call_refs[0]["mode"], "character_mainoutfit")
            self.assertEqual(call_refs[0]["strength"], 1.1)

    def test_mcp_tools_dispatch_forwards_precise_ref_arguments(self):
        import importlib.util
        from pathlib import Path

        tools_path = Path(__file__).resolve().parents[2] / "mcp" / "tools.py"
        spec = importlib.util.spec_from_file_location("vallotton_mcp_tools_test", tools_path)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)

        captured = []

        def fake_backend(method, path, payload=None):
            captured.append((method, path, payload))
            if path == "/api/internal/chat":
                return {"ok": True, "data": {"ok": True, "conversation_id": "c1", "reply": "ok", "images": []}}
            return {"ok": True, "data": {"ok": True, "images": [], "seeds": [1], "size": "portrait", "precise_refs": []}}

        with mock.patch.object(mod, "_backend", side_effect=fake_backend):
            r1 = mod.dispatch("chat", {
                "message": "画她",
                "precise_ref": True,
                "image1": self._wire_img("a.png"),
                "ref_mode1": "character",
                "ref_strength1": 0.9,
            })
            r2 = mod.dispatch("generate_image", {
                "base_prompt": "1girl",
                "ref_image1": self._wire_img("b.png"),
                "ref_mode1": "style",
                "ref_strength1": 2.0,
                "quality": "high",
                "seed": 42,
            })

        self.assertTrue(r1["ok"])
        self.assertTrue(r2["ok"])
        self.assertEqual(captured[0][1], "/api/internal/chat")
        self.assertTrue(captured[0][2]["precise_ref"])
        self.assertEqual(captured[0][2]["images"][0]["mode"], "character")
        self.assertEqual(captured[0][2]["images"][0]["strength"], 0.9)

        self.assertEqual(captured[1][1], "/api/internal/generate")
        self.assertEqual(captured[1][2]["quality"], "high")
        self.assertEqual(captured[1][2]["seed"], 42)
        self.assertEqual(captured[1][2]["precise_refs"][0]["mode"], "style")
        self.assertEqual(captured[1][2]["precise_refs"][0]["strength"], 2.0)

