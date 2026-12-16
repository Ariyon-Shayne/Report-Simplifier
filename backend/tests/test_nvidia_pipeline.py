from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.core.llm_engine import LLMEngine, settings
from app.services.pipeline import PipelineService
from app.utils.readability import analyze_readability

SUMMARY = "This example report contains a glucose result."
VALID_REPORT = f'{{"summary":"{SUMMARY}","tests":[]}}'


@pytest.mark.asyncio
async def test_pdf_report_uses_local_extraction_and_real_evaluation(monkeypatch):
    monkeypatch.setattr(settings, "NVIDIA_API_KEY", "test-key")
    service = PipelineService()
    service._ocr = Mock()
    service._ocr.process_file.return_value = {
        "source": "pdfplumber",
        "text": "Glucose 100 mg/dL",
    }
    service._nlp = Mock()
    service._nlp.process_text.return_value = {
        "entities": [],
        "structured_tests": [{"test_name": "Glucose"}],
    }
    service._rag = Mock()
    service._rag.search.return_value = [{"title": "Glucose Testing", "text": "Measures glucose."}]
    service._rag.format_context.return_value = "Glucose Testing: Measures glucose."
    service._llm = LLMEngine()
    service._llm.generate = AsyncMock(return_value={"text": VALID_REPORT, "model": "test-model"})
    service._llm.generate_ocr_from_vision = AsyncMock()

    result = await service.process_report("report.pdf")

    assert result["status"] == "completed"
    service._llm.generate_ocr_from_vision.assert_not_awaited()
    assert "Glucose Testing: Measures glucose." in service._llm.generate.await_args.args[0]
    assert result["metadata"]["retrieved_sources"] == ["Glucose Testing"]
    assert result["evaluation"]["readability"] == analyze_readability(SUMMARY)

    service._llm.generate.return_value = {"text": '{"error":"invalid"}', "model": "test-model"}
    result = await service.process_report("report.pdf")

    assert result["status"] == "failed"
    assert result["stages"]["llm"]["status"] == "failed"
    assert "invalid report" in result["errors"][0]


@pytest.mark.asyncio
async def test_missing_nvidia_key_fails_before_ocr(monkeypatch):
    monkeypatch.setattr(settings, "NVIDIA_API_KEY", None)
    service = PipelineService()
    service._ocr = Mock()

    result = await service.process_report("report.png")

    assert result["status"] == "failed"
    assert "NVIDIA_API_KEY" in result["errors"][0]
    service._ocr.process_file.assert_not_called()


@pytest.mark.asyncio
async def test_text_request_retries_with_configured_fallback(monkeypatch):
    monkeypatch.setattr(settings, "NVIDIA_API_KEY", "test-key")
    monkeypatch.setattr(settings, "NVIDIA_MODEL", "test-primary")
    monkeypatch.setattr(settings, "NVIDIA_FALLBACK_MODEL", "test-fallback")
    engine = LLMEngine()
    engine.client = Mock()
    response = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=VALID_REPORT))],
        model=engine.fallback_model,
        usage=None,
    )
    complete = AsyncMock(side_effect=[RuntimeError("Primary unavailable"), response])
    monkeypatch.setattr(engine, "_complete", complete)

    report = await engine.generate_native_report("Glucose 100 mg/dL")

    assert [call.args[0] for call in complete.await_args_list] == [engine.model, engine.fallback_model]
    assert report["model"] == engine.fallback_model
