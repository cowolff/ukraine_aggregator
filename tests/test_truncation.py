"""Completions cut off at LLM_MAX_TOKENS, and the attempt caps that keep a failing batch from
being re-sent forever."""
from __future__ import annotations

import pytest
from sqlalchemy import text

from app.extensions import db
from app.models import NewsItem, content_hash
from app.services import llm


def _completion(content: str, finish_reason: str = "stop") -> dict:
    return {"choices": [{"finish_reason": finish_reason, "message": {"content": content}}]}


class TestTruncationDetection:
    def test_cut_off_json_raises_truncated(self, monkeypatch):
        monkeypatch.setattr(llm, "_post", lambda _p: _completion('{"items": [{"idx": 0, "ti', "length"))
        with pytest.raises(llm.LLMTruncated):
            llm.chat_json([{"role": "user", "content": "x"}])

    def test_length_with_complete_json_is_still_accepted(self, monkeypatch):
        monkeypatch.setattr(llm, "_post", lambda _p: _completion('{"items": []}', "length"))
        assert llm.chat_json([{"role": "user", "content": "x"}]) == {"items": []}

    def test_truncation_is_not_retried_in_call(self, monkeypatch):
        calls = []

        def post(_payload):
            calls.append(1)
            return _completion('{"items": [', "length")

        monkeypatch.setattr(llm, "_post", post)
        with pytest.raises(llm.LLMTruncated):
            llm.chat_json([{"role": "user", "content": "x"}])
        assert len(calls) == 1, "resending the same batch truncates the same way"

    def test_truncated_is_not_transient(self):
        assert not llm.is_transient(llm.LLMTruncated("cut off"))


class TestBatchSplitting:
    def _fake_chat(self, monkeypatch, max_items: int):
        """A proxy whose output budget only covers `max_items` items per call."""
        sizes = []

        def chat_json(messages, **_kw):
            from app import jsonutil

            items = jsonutil.loads(messages[1]["content"])
            sizes.append(len(items))
            if len(items) > max_items:
                raise llm.LLMTruncated("cut off")
            return {"items": [{"idx": it["idx"], "title": f"t{it['idx']}"} for it in items]}

        monkeypatch.setattr(llm, "chat_json", chat_json)
        return sizes

    def test_truncated_batch_is_halved_and_merged(self, monkeypatch):
        sizes = self._fake_chat(monkeypatch, max_items=2)
        items = [{"idx": i, "title": "x", "body": "y"} for i in range(5)]
        results = llm.translate_batch(items)
        assert sorted(results) == [0, 1, 2, 3, 4]
        assert results[3]["title"] == "t3", "halves keep their echoed idx"
        assert sizes == [5, 2, 3, 1, 2]

    def test_single_item_that_still_truncates_propagates(self, monkeypatch):
        self._fake_chat(monkeypatch, max_items=0)
        with pytest.raises(llm.LLMTruncated):
            llm.summarize_batch([{"idx": 0, "title": "x", "body": "y", "locations": []}])

    def test_every_batch_kind_splits(self, monkeypatch):
        self._fake_chat(monkeypatch, max_items=1)
        items = [{"idx": i} for i in range(2)]
        for fn in (llm.extract_batch, llm.translate_batch, llm.summarize_batch,
                   llm.synthesize_batch):
            assert sorted(fn(items)) == [0, 1]


class TestTranslationAttempts:
    def _item(self, source, title="Удар по Харькову", attempts=0, status="pending"):
        item = NewsItem(
            source_id=source.id, content_hash=content_hash(title, "текст"), title=title,
            body="текст", llm_status="pending", translation_status=status,
            translation_attempts=attempts,
        )
        db.session.add(item)
        db.session.commit()
        return item

    def _row(self):
        return db.session.execute(
            text("SELECT translation_status, translation_attempts FROM news_items")
        ).first()

    def test_hard_failure_spends_an_attempt(self, make_source, monkeypatch):
        from celery_worker.tasks.translate import translate_batch

        self._item(make_source("russian", meta={"language": "Russian"}))
        monkeypatch.setattr(llm, "translate_batch",
                            lambda _i: (_ for _ in ()).throw(llm.LLMTruncated("cut off")))
        translate_batch()
        assert tuple(self._row()) == ("pending", 1)

    @pytest.mark.parametrize("exc", [llm.LLMTransient("proxy 503")])
    def test_transient_failure_spends_nothing(self, make_source, monkeypatch, exc):
        from celery_worker.tasks.translate import translate_batch

        self._item(make_source("russian", meta={"language": "Russian"}))
        monkeypatch.setattr(llm, "translate_batch", lambda _i: (_ for _ in ()).throw(exc))
        translate_batch()
        assert tuple(self._row()) == ("pending", 0)

    def test_retires_after_max_attempts_and_is_never_reclaimed(self, make_source, monkeypatch):
        from celery_worker.tasks.translate import MAX_ATTEMPTS, translate_batch

        self._item(make_source("russian", meta={"language": "Russian"}), attempts=MAX_ATTEMPTS - 1)
        monkeypatch.setattr(llm, "translate_batch",
                            lambda _i: (_ for _ in ()).throw(llm.LLMError("bad json")))
        translate_batch()
        assert tuple(self._row()) == ("failed", MAX_ATTEMPTS)

        def explode(_items):
            raise AssertionError("a retired item must not reach the proxy again")

        monkeypatch.setattr(llm, "translate_batch", explode)
        assert translate_batch() == {"batch": 0, "skipped": 0}

    def test_missing_result_spends_an_attempt(self, make_source, monkeypatch):
        from celery_worker.tasks.translate import translate_batch

        self._item(make_source("russian", meta={"language": "Russian"}))
        monkeypatch.setattr(llm, "translate_batch", lambda _i: {})
        translate_batch()
        assert tuple(self._row()) == ("pending", 1)

    def test_dispatcher_ignores_retired_items(self, make_source, monkeypatch):
        from celery_worker.tasks import dispatch

        source = make_source("russian", meta={"language": "Russian"})
        self._item(source, "раз", attempts=3, status="failed")
        monkeypatch.setattr(dispatch, "_queue_depth", lambda: 0)
        result = dispatch.dispatch_llm()
        assert result.get("reason") == "nothing pending" or result["translate_pending"] == 0


class TestSummaryAttempts:
    def test_retires_after_max_attempts(self, make_source, monkeypatch):
        from celery_worker.tasks.summarize import MAX_ATTEMPTS, summarize_batch

        source = make_source("western")
        item = NewsItem(
            source_id=source.id, content_hash=content_hash("Headline", "Body text"),
            title="Headline", body="Body text", llm_status="failed", translation_status="skipped",
            summary_status="pending", summary_attempts=MAX_ATTEMPTS - 1,
        )
        db.session.add(item)
        db.session.commit()
        monkeypatch.setattr(llm, "summarize_batch",
                            lambda _i: (_ for _ in ()).throw(llm.LLMTruncated("cut off")))
        summarize_batch()
        row = db.session.execute(
            text("SELECT summary_status, summary_attempts FROM news_items")
        ).first()
        assert tuple(row) == ("failed", MAX_ATTEMPTS)
        assert summarize_batch() == {"batch": 0, "skipped": 0}
