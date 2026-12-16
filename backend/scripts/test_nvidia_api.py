"""Check the configured NVIDIA endpoints using synthetic input."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image, ImageDraw

from app.config import get_settings
from app.core.llm_engine import LLMEngine


async def main() -> None:
    settings = get_settings()
    engine = LLMEngine()
    try:
        with TemporaryDirectory() as temp_dir:
            image_path = Path(temp_dir) / "test.png"
            image = Image.new("RGB", (320, 100), "white")
            ImageDraw.Draw(image).text((24, 32), "NVIDIA OCR TEST", fill="black")
            image.save(image_path)
            text = await engine.generate_ocr_from_vision(str(image_path))
            if "NVIDIA OCR TEST" not in " ".join(text.upper().split()):
                raise RuntimeError("Vision endpoint did not transcribe the synthetic image.")
            print(f"Vision endpoint passed: {settings.NVIDIA_VISION_MODEL}")

        for model in dict.fromkeys((settings.NVIDIA_MODEL, settings.NVIDIA_FALLBACK_MODEL)):
            response = await engine.generate(
                "Reply with the word OK.", model=model, fallback_model=model, max_tokens=1024
            )
            if "OK" not in response["text"].upper():
                raise RuntimeError(f"{model} did not return the expected text.")
            print(f"Text endpoint passed: {model}")
    finally:
        await engine.aclose()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except RuntimeError as exc:
        raise SystemExit(str(exc)) from None
