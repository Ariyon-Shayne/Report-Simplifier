import asyncio
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from app.utils.readability import analyze_readability


class PipelineService:
    """Orchestrates the full OCR -> NLP -> RAG -> LLM pipeline."""

    def __init__(self):
        self._ocr = None
        self._nlp = None
        self._rag = None
        self._llm = None
        self._prompt_builder = None

    @property
    def ocr(self):
        if self._ocr is None:
            from app.core.ocr_engine import OCREngine

            self._ocr = OCREngine()
        return self._ocr

    @property
    def nlp(self):
        if self._nlp is None:
            from app.core.nlp_engine import NLPEngine

            self._nlp = NLPEngine()
        return self._nlp

    @property
    def rag(self):
        if self._rag is None:
            from app.core.rag_engine import RAGEngine

            self._rag = RAGEngine()
        return self._rag

    @property
    def llm(self):
        if self._llm is None:
            from app.core.llm_engine import LLMEngine

            self._llm = LLMEngine()
        return self._llm

    @property
    def prompt_builder(self):
        if self._prompt_builder is None:
            from app.core.llm_engine import PromptBuilder

            self._prompt_builder = PromptBuilder()
        return self._prompt_builder

    async def process_report(
        self,
        file_path: str,
        progress_callback: Optional[Callable[[float, str], None]] = None,
    ) -> Dict[str, Any]:
        """Extract, ground and simplify a report."""
        stages = {}

        def start_stage(name, progress, message):
            stages[name] = {"status": "processing", "message": message}
            if progress_callback:
                progress_callback(progress, message)

        def complete_stage(name, message):
            stages[name] = {"status": "completed", "message": message}

        try:
            if not self.llm.has_credentials:
                raise RuntimeError("Set NVIDIA_API_KEY in the project root .env to process reports.")

            start_stage("ocr", 25, "Extracting report text")
            ocr_result = await self._extract_report_text(file_path)
            raw_text = ocr_result["text"]
            if not raw_text.replace("--- Page Break ---", "").strip():
                raise RuntimeError("No readable text was found in this report.")
            complete_stage("ocr", f"Report text extracted using {ocr_result['source']}")

            start_stage("nlp", 40, "Identifying report terms")
            nlp_result = await asyncio.to_thread(lambda: self.nlp.process_text(raw_text))
            entities = nlp_result["entities"]
            complete_stage("nlp", f"Identified {len(entities)} report entities")

            start_stage("rag", 55, "Retrieving reference material")
            retrieved = await asyncio.to_thread(self._retrieve_reference_material, nlp_result)
            context = self.rag.format_context(retrieved, limit=len(retrieved)) if retrieved else ""
            complete_stage("rag", f"Retrieved {len(retrieved)} reference passages")

            start_stage("llm", 70, "Generating the simplified report")
            native_result = await self.llm.generate_native_report(raw_text, context)
            complete_stage("llm", "Simplified report generated")

            tests = native_result["tests"]
            for test in tests:
                test["llm_model"] = native_result["model"]
            abnormal_tests = [test for test in tests if test["status"] in {"HIGH", "LOW"}]
            normal_tests = [test for test in tests if test["status"] == "NORMAL"]
            summary = native_result["summary"]
            simplified_output = {
                "summary": summary,
                "tests": tests,
                "normal_tests": normal_tests,
                "abnormal_tests": abnormal_tests,
                "abnormal_count": len(abnormal_tests),
                "total_tests": len(tests),
                "normal_count": len(normal_tests),
                "reassuring_summary": self._build_reassuring_summary(normal_tests, tests),
                "concerns_summary": self._build_concerns_summary(abnormal_tests),
                "report_explanation": summary,
                "follow_up_questions": native_result["follow_up_questions"],
                "glossary": {test["test_name"]: test["explanation"] for test in tests},
            }

            return {
                "status": "completed",
                "document_type": native_result["document_type"],
                "raw_text": raw_text,
                "stages": stages,
                "structured_data": {
                    **nlp_result,
                    "tests": tests,
                    "structured_tests": tests,
                    "abnormal_count": len(abnormal_tests),
                    "visual_overlays": self._build_visual_overlays(
                        layout_pages=ocr_result.get("layout_pages", []),
                        entities=entities,
                        abnormal_tests=abnormal_tests,
                    ),
                },
                "simplified_output": simplified_output,
                "evaluation": {
                    "readability": analyze_readability(
                        "\n".join([summary, *(test["explanation"] for test in tests)])
                    ),
                    "extraction": {
                        "entities_found": len(entities),
                        "tests_found": len(tests),
                        "abnormal_tests": len(abnormal_tests),
                    },
                },
                "errors": [],
                "metadata": {"retrieved_sources": list(dict.fromkeys(
                    passage["title"] for passage in retrieved if passage.get("title")
                ))},
            }
        except Exception as exc:
            for stage in stages.values():
                if stage["status"] == "processing":
                    stage.update(status="failed", message=str(exc))
            return {"status": "failed", "stages": stages, "errors": [str(exc)], "raw_text": ""}

    async def _extract_report_text(self, file_path: str) -> Dict[str, Any]:
        is_image = Path(file_path).suffix.lower() in {".png", ".jpg", ".jpeg"}
        try:
            result = await asyncio.to_thread(lambda: self.ocr.process_file(file_path))
        except Exception:
            if not is_image:
                raise
        else:
            if result["text"].strip() or not is_image:
                return result
        text = await self.llm.generate_ocr_from_vision(file_path)
        return {"text": text, "source": "NVIDIA Vision"}

    def _retrieve_reference_material(self, nlp_result: Dict[str, Any]) -> List[Dict[str, Any]]:
        terms = [test["test_name"] for test in nlp_result["structured_tests"]]
        terms.extend(self._select_glossary_terms(nlp_result))
        passages = {}
        for term in list(dict.fromkeys(terms))[:10]:
            for passage in self.rag.search(term):
                passages[(passage.get("title"), passage.get("text"))] = passage
        return list(passages.values())[:10]

    def process_report_sync(
        self,
        file_path: str,
        progress_callback: Optional[Callable[[float, str], None]] = None,
    ) -> Dict[str, Any]:
        """Synchronous wrapper for process_report."""
        async def run():
            try:
                return await self.process_report(file_path, progress_callback=progress_callback)
            finally:
                await self.aclose()

        return asyncio.run(run())

    async def aclose(self) -> None:
        if self._llm is not None:
            await self._llm.aclose()

    async def _process_structured_tests(self, structured_tests: List[Dict[str, Any]]) -> Dict[str, Any]:
        simplified_tests: List[Dict[str, Any]] = []
        abnormal_tests: List[Dict[str, Any]] = []

        for test in structured_tests:
            try:
                retrieved = self.rag.retrieve_for_test(
                    test["test_name"],
                    test.get("value", ""),
                    test.get("status", ""),
                )
                context = self.rag.format_context(retrieved)
                prompt = self.prompt_builder.build_test_prompt(test, context)
                llm_response = await self.llm.generate(
                    prompt,
                    max_tokens=180,
                )
                explanation = llm_response.get("text", "")

                simplified_test = {
                    **test,
                    "explanation": explanation,
                    "retrieved_sources": [item.get("title", "") for item in retrieved],
                    "llm_model": llm_response.get("model", "unknown"),
                }
                simplified_tests.append(simplified_test)

                if test.get("status") not in ["NORMAL", "UNKNOWN"]:
                    abnormal_tests.append(simplified_test)
            except Exception as exc:
                simplified_test = {
                    **test,
                    "explanation": (
                        f"Could not generate a detailed explanation for {test['test_name']}. "
                        "Please discuss this result with your doctor."
                    ),
                    "retrieved_sources": [],
                    "llm_model": "error",
                    "error": str(exc),
                }
                simplified_tests.append(simplified_test)

        normal_tests = [
            test for test in simplified_tests if str(test.get("status", "")).upper() == "NORMAL"
        ]
        reassuring_summary = self._build_reassuring_summary(normal_tests, simplified_tests)
        concerns_summary = self._build_concerns_summary(abnormal_tests)

        try:
            summary_prompt = self.prompt_builder.build_summary_prompt(
                simplified_tests,
                abnormal_tests,
            )
            summary_response = await self.llm.generate(summary_prompt, max_tokens=180)
            summary = summary_response.get("text", "")
        except Exception:
            summary = (
                "Your medical report has been processed. Please review the simplified "
                "explanations and discuss them with your doctor."
            )

        glossary = await self._build_glossary(simplified_tests, fallback_terms=[])

        return {
            "summary": summary,
            "tests": simplified_tests,
            "normal_tests": normal_tests,
            "abnormal_tests": abnormal_tests,
            "abnormal_count": len(abnormal_tests),
            "total_tests": len(simplified_tests),
            "normal_count": len(normal_tests),
            "reassuring_summary": reassuring_summary,
            "concerns_summary": concerns_summary,
            "glossary": glossary,
            "report_explanation": "",
            "follow_up_questions": self._build_follow_up_questions(
                document_type="lab_report",
                abnormal_tests=abnormal_tests,
            ),
        }

    async def _process_narrative_report(
        self,
        *,
        raw_text: str,
        nlp_result: Dict[str, Any],
        document_type: str,
    ) -> Dict[str, Any]:
        report_prompt = self.prompt_builder.build_report_prompt(
            raw_text=raw_text,
            document_type=document_type,
            entity_names=self._extract_entity_names(nlp_result),
        )

        try:
            report_response = await self.llm.generate(report_prompt, max_tokens=900)
            report_explanation = report_response.get("text", "")
        except Exception:
            report_explanation = (
                "This report appears to be more narrative than tabular. Please review the "
                "key findings with your doctor to understand the clinical context."
            )

        glossary_terms = self._select_glossary_terms(nlp_result)
        glossary = await self._build_glossary([], fallback_terms=glossary_terms)

        summary = self._build_narrative_summary(report_explanation)

        return {
            "summary": summary,
            "tests": [],
            "normal_tests": [],
            "abnormal_tests": [],
            "abnormal_count": 0,
            "total_tests": 0,
            "normal_count": 0,
            "reassuring_summary": "No structured lab values were extracted from this report.",
            "concerns_summary": "Review the narrative explanation below for the main findings and follow-up advice.",
            "glossary": glossary,
            "report_explanation": report_explanation,
            "follow_up_questions": self._build_follow_up_questions(
                document_type=document_type,
                abnormal_tests=[],
            ),
        }

    async def _build_glossary(
        self,
        tests: List[Dict[str, Any]],
        *,
        fallback_terms: List[str],
    ) -> Dict[str, str]:
        glossary: Dict[str, str] = {}
        terms = [test["test_name"] for test in tests if test["test_name"] != "Unknown Test"]
        terms.extend(term for term in fallback_terms if term not in terms)

        for term in terms[:10]:
            try:
                prompt = self.prompt_builder.build_glossary_prompt(term)
                glossary_response = await self.llm.generate(prompt, max_tokens=100)
                glossary[term] = glossary_response.get("text", "").strip()
            except Exception:
                glossary[term] = f"{term} is a medical term used in your report."

        return glossary

    def _detect_document_type(self, raw_text: str, structured_tests: List[Dict[str, Any]]) -> str:
        lowered = raw_text.lower()

        if any(keyword in lowered for keyword in ["x-ray", "mri", "ct", "ultrasound", "impression", "findings"]):
            return "radiology_report"
        if any(keyword in lowered for keyword in ["discharge summary", "chief complaint", "hospital course", "discharge diagnosis"]):
            return "discharge_summary"
        if any(keyword in lowered for keyword in ["prescription", "tablet", "capsule", "dosage", "take one", "rx"]):
            return "prescription_document"
        if structured_tests:
            return "lab_report"
        return "general_medical_report"

    def _extract_entity_names(self, nlp_result: Dict[str, Any]) -> List[str]:
        entity_names: List[str] = []
        for entity in nlp_result.get("entities", []):
            text = entity.get("text", "").strip()
            if text and text not in entity_names:
                entity_names.append(text)
        return entity_names[:20]

    def _select_glossary_terms(self, nlp_result: Dict[str, Any]) -> List[str]:
        preferred_labels = {"CHEMICAL", "DISEASE", "TEST_NAME", "MEDICATION", "CONDITION", "ANATOMY"}
        terms: List[str] = []
        for entity in nlp_result.get("entities", []):
            if entity.get("label") not in preferred_labels:
                continue
            text = entity.get("text", "").strip()
            if len(text) < 3 or text.lower() in {"normal", "high", "low"}:
                continue
            if text not in terms:
                terms.append(text)
        return terms[:10]

    def _build_narrative_summary(self, explanation: str) -> str:
        sentences = re.split(r"(?<=[.!?])\s+", explanation.strip())
        return " ".join(sentences[:3]).strip() if explanation.strip() else ""

    def _build_reassuring_summary(
        self,
        normal_tests: List[Dict[str, Any]],
        all_tests: List[Dict[str, Any]],
    ) -> str:
        if normal_tests:
            names = ", ".join(test["test_name"] for test in normal_tests[:4])
            extra = "" if len(normal_tests) <= 4 else f", plus {len(normal_tests) - 4} more"
            return f"Reassuring findings include {names}{extra}. These values appear to be within the expected range."
        if all_tests:
            return "Some extracted values may still be reassuring, but the report does not clearly label enough normal findings to summarize confidently."
        return "No structured test values were available to summarize reassuring findings."

    def _build_concerns_summary(self, abnormal_tests: List[Dict[str, Any]]) -> str:
        if abnormal_tests:
            names = ", ".join(test["test_name"] for test in abnormal_tests[:4])
            extra = "" if len(abnormal_tests) <= 4 else f", plus {len(abnormal_tests) - 4} more"
            return f"Findings that need doctor review include {names}{extra}. These are worth discussing, but they do not confirm a diagnosis by themselves."
        return "No clearly abnormal structured values were identified in the extracted report."

    def _flatten_simplified_text(self, simplified_output: Dict[str, Any]) -> str:
        parts = [simplified_output.get("summary", ""), simplified_output.get("report_explanation", "")]
        for test in simplified_output.get("tests", []):
            parts.append(test.get("explanation", ""))
        parts.extend(simplified_output.get("glossary", {}).values())
        return "\n".join(part for part in parts if part).strip()

    def _build_follow_up_questions(
        self,
        *,
        document_type: str,
        abnormal_tests: List[Dict[str, Any]],
    ) -> List[str]:
        if abnormal_tests:
            top_abnormal = abnormal_tests[0]["test_name"]
            return [
                f"What could be causing my {top_abnormal} result to be outside the normal range?",
                "Do I need repeat testing or any additional investigations?",
                "Are there lifestyle changes or medicines I should discuss with you?",
            ]

        prompts_by_type = {
            "radiology_report": [
                "What do the findings and impression mean in plain language?",
                "Is any follow-up imaging or specialist consultation needed?",
                "Which symptoms should make me seek care sooner?",
            ],
            "discharge_summary": [
                "Which diagnoses or hospital findings matter most for me now?",
                "What medicines, restrictions, or follow-up visits should I prioritize?",
                "What warning signs should bring me back to the hospital?",
            ],
            "prescription_document": [
                "What is each medicine for, and how should I take it safely?",
                "Are there important side effects or interactions I should watch for?",
                "When should I follow up if my symptoms do not improve?",
            ],
        }
        return prompts_by_type.get(
            document_type,
            [
                "What are the most important things I should understand from this report?",
                "Do I need any follow-up tests or appointments?",
                "What symptoms or changes should I monitor after this report?",
            ],
        )

    def _build_visual_overlays(
        self,
        *,
        layout_pages: List[Dict[str, Any]],
        entities: List[Dict[str, Any]],
        abnormal_tests: List[Dict[str, Any]],
    ) -> List[Dict[str, Any]]:
        abnormal_names = {
            test.get("test_name", "").strip().lower()
            for test in abnormal_tests
            if test.get("test_name")
        }
        overlays: List[Dict[str, Any]] = []

        for page in layout_pages:
            highlights = []
            words = page.get("words", [])
            if words:
                for entity in entities:
                    matching_words = [
                        word
                        for word in words
                        if word.get("start", -1) < entity.get("end", -1)
                        and word.get("end", -1) > entity.get("start", -1)
                    ]
                    if not matching_words:
                        continue

                    x = min(word["x"] for word in matching_words)
                    y = min(word["y"] for word in matching_words)
                    max_x = max(word["x"] + word["width"] for word in matching_words)
                    max_y = max(word["y"] + word["height"] for word in matching_words)
                    label = entity.get("label", "ENTITY")
                    is_abnormal = entity.get("text", "").strip().lower() in abnormal_names
                    highlights.append(
                        {
                            "text": entity.get("text", ""),
                            "label": label,
                            "x": x,
                            "y": y,
                            "width": max_x - x,
                            "height": max_y - y,
                            "style": "abnormal" if is_abnormal else "entity",
                        }
                    )

            overlays.append(
                {
                    "page_number": page.get("page_number"),
                    "width": page.get("width"),
                    "height": page.get("height"),
                    "preview_available": page.get("preview_available", False),
                    "highlight_count": len(highlights),
                    "highlights": highlights,
                }
            )

        return overlays
