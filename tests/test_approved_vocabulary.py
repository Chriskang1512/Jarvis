import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jarvis.voice import user_vocabulary as vocab


class ApprovedVocabularyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "approved_vocabulary.json"
        self.enterContext(patch.object(vocab, "DEFAULT_USER_VOCABULARY_PATH",
                                       self.path.with_name("user_vocabulary.json")))

    def save(self, *entries):
        self.path.write_text(json.dumps(entries), encoding="utf-8")

    def entry(self, target="서울역", alias="별마루", approved=True):
        return dict(alias=alias, target=target, approved=approved)

    def normalize(self, text):
        return vocab.normalize_stt_text(text).normalized_text

    def test_explicit_registration_and_fresh_read(self):
        self.assertEqual(self.normalize("별마루 근처"), "별마루 근처")
        self.save(self.entry(approved="true"))
        self.assertEqual(self.normalize("별마루 근처"), "별마루 근처")
        self.save(self.entry())
        original = self.path.read_bytes()
        self.assertEqual(self.normalize("별마루 근처"), "서울역 근처")
        self.assertEqual(self.normalize("별마루길"), "별마루길")
        self.assertEqual(self.path.read_bytes(), original)

    def test_conflicts_and_unknown_targets(self):
        self.save(self.entry(), self.entry("유이"), self.entry(alias="설립"), self.entry("승인", "별이름"))
        self.assertEqual(self.normalize("별마루 설립 별이름"), "별마루 서울역 별이름")

    def test_disable_and_remove_individually(self):
        for entries in ([self.entry(approved=False), self.entry("아야", "별이름")],
                        [self.entry("아야", "별이름")]):
            self.save(*entries)
            self.assertEqual(self.normalize("별마루 별이름"), "별마루 아야")

    def test_cannot_map_to_confirmation_or_action(self):
        self.save(self.entry("확인"), self.entry("system.echo", "별이름"))
        self.assertEqual(self.normalize("별마루 별이름"), "별마루 별이름")

    def test_control_sources_are_reserved(self):
        for word in ("취소", "승인", "보류", "하지마", "실행", "삭제해", "안해"):
            with self.subTest(word=word):
                self.save(self.entry(alias=word))
                self.assertEqual(self.normalize(word), word)

    def test_pending_follow_up_uses_spoken_decision(self):
        from unittest.mock import Mock
        from jarvis.voice import create_conversation_session
        from jarvis.voice.pipeline import VoicePipeline

        for mapping in ({}, {"취소": "서울역", "보류": "유이"}):
            for phrase in ("그래 취소", "그래 보류"):
                with self.subTest(mapping=mapping, phrase=phrase):
                    session = create_conversation_session(follow_up_timeout=30)
                    session.set_pending_action({"ability": "calendar", "action": "create", "input_data": {}})
                    stt = Mock()
                    stt.listen.return_value = phrase
                    pipe = VoicePipeline(None, stt, None, None, conversation_session=session)
                    with patch.object(vocab, "load_approved_aliases", return_value=mapping) as aliases, \
                         patch.object(pipe, "execute_pending_action") as execute:
                        spoken = pipe.listen_and_normalize_stt()
                        self.assertEqual(spoken, phrase)
                        response = pipe.process_follow_up_text(spoken, speak=False)
                        self.assertIn("취소", response)
                        aliases.assert_not_called()
                        execute.assert_not_called()
                        self.assertIsNone(session.get_pending_action())
