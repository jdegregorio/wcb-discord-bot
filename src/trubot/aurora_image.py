"""Fixed public-scene image generation on Trubot's existing spending ledger."""

from __future__ import annotations

import asyncio
import base64
import binascii
import io
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from openai import AsyncOpenAI
from PIL import Image

from trubot.aurora import REGIONS, Opportunity
from trubot.budget import IMAGE_MODEL, BudgetUnavailable, UsageLedger
from trubot.requested_scenes import SceneDraft, SceneStore


@dataclass(frozen=True, slots=True)
class AuroraImage:
    data: bytes
    caption: str
    description: str


def image_prompt(opportunity: Opportunity) -> str:
    return scene_prompt(opportunity.region)


def scene_prompt(region: str) -> str:
    if region not in {item.name for item in REGIONS}:
        raise ValueError("Unapproved public scene region")
    # Only closed public region names enter the prompt. No human corpus or source photos.
    return (
        "Create an original photorealistic landscape illustration of northern lights over "
        f"Michigan's Upper Peninsula near {region}, looking north over Lake Superior. "
        "A quiet rocky shoreline, dark conifers at the edge, realistic modest green aurora "
        "curtains near the northern horizon, clear stars and cold lake water. Natural long "
        "exposure appearance, restrained saturation, plausible geography and scale. No people, "
        "buildings, animals, text, watermark, camera interface, snow assumption or tropical "
        "mountains. This is an imagined scene, not documentation of an actual sighting."
    )


_SUBJECTS = {
    "lake_view": "A quiet inland lake shoreline in ordinary daylight.",
    "trail_camera": (
        "A candid trail-camera view of Upper Peninsula wildlife in native mixed woodland, "
        "with natural animal behavior. Avoid a deer close to the left edge looking into the "
        "camera. Use natural framing without a camera timestamp."
    ),
    "woodpile": (
        "A modest split-hardwood woodpile near a simple woodshed in autumn. "
        "Avoid people, running tools, dangerous action and luxury cabins."
    ),
    "lake_freeze": (
        "A SMALL inland lake with new shore ice and open water farther out. "
        "Not Lake Superior frozen solid. No people on ice or implication it is safe to walk on."
    ),
    "lake_thaw": (
        "Early spring breakup on a SMALL inland lake, with broken shore ice and open water. "
        "Avoid people on ice, summer flowers and implausible icebergs."
    ),
}


class AuroraImageGenerator:
    def __init__(
        self,
        client: AsyncOpenAI,
        ledger: UsageLedger,
        *,
        store: SceneStore,
        draft: Callable[[str, list[SceneDraft], str], Awaitable[SceneDraft]],
    ) -> None:
        self.client = client.with_options(max_retries=0, timeout=120.0)
        self.ledger = ledger
        self.store = store
        self.draft = draft

    async def generate(self, opportunity: Opportunity, *, purpose: str = "runtime") -> AuroraImage:
        return await self._fresh_scene(
            image_prompt(opportunity),
            disclosure=(
                "AI-generated U.P. scene inspired by favorable conditions near "
                f"{opportunity.region} last night. A viewing opportunity, not a confirmed sighting."
            ),
            description=(
                f"AI-generated imagined northern lights near {opportunity.region}. "
                "Not a photograph of last night."
            ),
            purpose=purpose,
        )

    async def generate_requested(self, region: str, *, purpose: str = "runtime") -> AuroraImage:
        if region in _SUBJECTS:
            return await self.generate_life(region, purpose=purpose)
        return await self._fresh_scene(
            scene_prompt(region),
            disclosure=f"AI-generated scene near {region}.",
            description=(
                f"AI-generated illustration of imagined northern lights over Lake Superior near "
                f"{region}. Not a real photograph."
            ),
            purpose=purpose,
        )

    async def generate_life(self, scene: str, *, purpose: str = "runtime") -> AuroraImage:
        if scene not in _SUBJECTS:
            raise ValueError("Unapproved outdoor scene")
        subject = (
            "Create an original photo-style illustration of an imagined everyday scene "
            f"in Michigan's Upper Peninsula. {_SUBJECTS[scene]} Natural colors, plausible ecology "
            "and scale, with no text, watermark, real person's likeness or evidence of an event."
        )
        return await self._fresh_scene(
            subject,
            disclosure="AI-generated U.P. scene.",
            description=f"AI-generated imagined {scene.replace('_', ' ')} scene. Not a real photo.",
            purpose=purpose,
        )

    async def _fresh_scene(
        self, subject: str, *, disclosure: str, description: str, purpose: str
    ) -> AuroraImage:
        recent = await asyncio.to_thread(self.store.recent_artwork)
        draft = await self.draft(subject, recent, purpose)
        await asyncio.to_thread(self.store.check_draft, draft)
        data = await self._generate(
            f"{subject} Use this new composition within the scene requirements: {draft.direction}",
            purpose=purpose,
        )
        await asyncio.to_thread(self.store.reserve_artwork, draft, data)
        return AuroraImage(data, f"{draft.caption}\n-# {disclosure}", description)

    async def _generate(self, prompt: str, *, purpose: str) -> bytes:
        reservation = await asyncio.to_thread(
            self.ledger.reserve_image,
            prompt_bytes=len(prompt.encode()),
            purpose=purpose,
        )
        try:
            response = await self.client.images.generate(
                model=IMAGE_MODEL,
                prompt=prompt,
                n=1,
                size="1536x1024",
                quality="medium",
                output_format="png",
                background="opaque",
            )
            usage = response.usage
            if (
                usage is None
                or usage.input_tokens_details.image_tokens != 0
                or usage.input_tokens_details.text_tokens + usage.input_tokens_details.image_tokens
                != usage.input_tokens
                or usage.total_tokens != usage.input_tokens + usage.output_tokens
            ):
                raise BudgetUnavailable("Image usage metadata unavailable or unsupported")
            await asyncio.to_thread(
                self.ledger.settle_image,
                reservation,
                input_tokens=usage.input_tokens_details.text_tokens,
                image_tokens=usage.input_tokens_details.image_tokens,
                output_tokens=usage.output_tokens,
            )
        except BaseException:
            # Includes cancellation. Never retry an ambiguous paid image attempt.
            await asyncio.to_thread(self.ledger.uncertain, reservation)
            raise
        if not response.data or len(response.data) != 1 or not response.data[0].b64_json:
            raise ValueError("Single generated image required")
        encoded = response.data[0].b64_json
        if len(encoded) > 11_000_000:
            raise ValueError("Generated image exceeds Discord attachment bound")
        try:
            data = base64.b64decode(encoded, validate=True)
        except binascii.Error as error:
            raise ValueError("Invalid generated image encoding") from error
        if len(data) > 8_000_000:
            raise ValueError("Generated image exceeds Discord attachment bound")
        with Image.open(io.BytesIO(data)) as image:
            if image.format != "PNG" or image.size != (1536, 1024):
                raise ValueError("Unexpected generated image format")
            image.verify()
        return data
